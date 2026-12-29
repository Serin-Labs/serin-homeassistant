"""Tests of the controller's health: its Wi-Fi signal, when it last started
and why (contract 6.1)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from aioserin import Event, EventType, ResetReason, SerinClient, SerinConnectionError
from custom_components.serin.const import DOMAIN, HEALTH_INTERVAL
from custom_components.serin.sensor import HEALTH_SENSORS
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.dt import utcnow
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from serin_mock import RunningMock

from .conftest import HUB_ID, drop_stream, mock_hook, pass_grace, setup_entry, wait_for

WIFI = "sensor.example_house_wi_fi_signal"
RESTART = "sensor.example_house_last_restart"
REASON = "sensor.example_house_restart_reason"
HEALTH = (WIFI, RESTART, REASON)
UTCNOW = "custom_components.serin.health.utcnow"
NOON = datetime(2026, 12, 28, 12, 0, 0, 250000, tzinfo=UTC)
enabled = pytest.mark.usefixtures("entity_registry_enabled_by_default")


def reads(mock: RunningMock) -> int:
    """How often the mock was asked for its health."""
    return mock.server.stats.log.count("GET /api/v1/device")


def state_of(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


async def read_at(hass: HomeAssistant, entry: MockConfigEntry, when: datetime) -> None:
    """One read of the health whose answer arrives at ``when``."""
    with patch(UTCNOW, return_value=when):
        await entry.runtime_data.health.async_refresh()
    await hass.async_block_till_done()


async def later(hass: HomeAssistant, intervals: float) -> None:
    async_fire_time_changed(hass, utcnow() + intervals * HEALTH_INTERVAL + timedelta(seconds=1))
    await hass.async_block_till_done()


# ----- which sensors, and what they cost ----------------------------------------


async def test_disabled_until_asked_for_and_then_nothing_is_read(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three diagnostic sensors on the controller's device, disabled. Setup
    reads the health once; after it, with no sensor enabled, never: not at
    the minute and not when the stream comes back. Each later setup, here a
    reload, reads it once more."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    controller = device_registry.async_get_device_by_identifier(
        (DOMAIN, HUB_ID), hub_entry.entry_id
    )
    assert controller is not None
    for entity_id, key in zip(
        HEALTH, ("wifi_signal", "last_restart", "restart_reason"), strict=True
    ):
        entry = entity_registry.async_get(entity_id)
        assert entry is not None, entity_id
        assert entry.unique_id == f"{HUB_ID}_{key}"
        assert entry.device_id == controller.id
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert entry.entity_category is EntityCategory.DIAGNOSTIC
        assert hass.states.get(entity_id) is None
    assert reads(hub) == 1

    await later(hass, 3)
    coordinator = hub_entry.runtime_data
    await drop_stream(hub, hub_entry)
    await wait_for(lambda: coordinator.controller.available)
    await hass.async_block_till_done()
    assert reads(hub) == 1

    assert await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert reads(hub) == 2
    await later(hass, 3)
    assert reads(hub) == 2


async def test_no_sensors_for_a_controller_without_the_route(
    hass: HomeAssistant,
    single: RunningMock,
    single_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """404: the controller has no health to show, and is not asked again."""
    await setup_entry(hass, single_entry, [Platform.SENSOR])
    assert single_entry.state is ConfigEntryState.LOADED
    unique_ids = {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(entity_registry, single_entry.entry_id)
    }
    assert not {u for u in unique_ids if u.endswith(("wifi_signal", "last_restart", "_reason"))}
    assert reads(single) == 1
    await later(hass, 3)
    assert reads(single) == 1


@pytest.mark.parametrize(
    ("health", "expected"),
    [
        ({"reset_reason": "panic"}, {REASON}),
        ({"uptime_s": 5}, {RESTART}),
        ({"wifi": {"rssi_dbm": None}}, {WIFI}),
        ({"wifi": {"connected": True}, "uptime_s": "5", "reset_reason": 3}, set()),
        ({}, set()),
    ],
)
async def test_a_sensor_only_for_a_member_the_controller_sends(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    health: dict[str, Any],
    expected: set[str],
) -> None:
    hub.controller.set_health(health)
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert {e for e in HEALTH if entity_registry.async_get(e) is not None} == expected


# ----- the values ---------------------------------------------------------------


@enabled
async def test_values(hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry) -> None:
    with patch(UTCNOW, return_value=NOON):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    wifi = hass.states.get(WIFI)
    assert wifi is not None
    assert wifi.state == "-58"
    assert wifi.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.SIGNAL_STRENGTH
    assert wifi.attributes[ATTR_UNIT_OF_MEASUREMENT] == "dBm"
    assert wifi.attributes["state_class"] == SensorStateClass.MEASUREMENT
    reason = hass.states.get(REASON)
    assert reason is not None
    assert reason.state == "poweron"
    assert reason.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.ENUM
    assert "unknown" not in reason.attributes["options"]
    restart = hass.states.get(RESTART)
    assert restart is not None
    # The answer's arrival, to the second, minus the fixture's day of uptime.
    assert restart.state == "2026-12-27T12:00:00+00:00"
    assert restart.attributes[ATTR_DEVICE_CLASS] == SensorDeviceClass.TIMESTAMP


@enabled
async def test_read_once_a_minute_while_a_sensor_is_enabled(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert reads(hub) == 1
    assert hub.controller.health is not None
    hub.controller.health["wifi"]["rssi_dbm"] = -70
    await later(hass, 1)
    await wait_for(lambda: state_of(hass, WIFI) == "-70")
    assert reads(hub) == 2
    hub.controller.health["wifi"]["rssi_dbm"] = None
    await later(hass, 1)
    await wait_for(lambda: state_of(hass, WIFI) == STATE_UNKNOWN)
    assert reads(hub) == 3


@enabled
async def test_last_restart_does_not_move_from_read_to_read(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Each minute the answer arrives a second early or late against the
    controller's uptime. The state written first stays, unchanged."""
    with patch(UTCNOW, return_value=NOON):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    first = hass.states.get(RESTART)
    assert first is not None
    for minute, jitter in enumerate((1.4, -1.2, 2.0, -0.6), start=1):
        hub.controller.health_since -= 60
        await read_at(hass, hub_entry, NOON + timedelta(minutes=minute, seconds=jitter))
        now = hass.states.get(RESTART)
        assert now is not None
        assert now.state == first.state == "2026-12-27T12:00:00+00:00"
        assert now.last_changed == first.last_changed
    assert reads(hub) == 5


@enabled
async def test_a_restart_moves_last_restart_and_its_reason(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    with patch(UTCNOW, return_value=NOON):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    hub.controller.set_health({"uptime_s": 20, "reset_reason": "panic", "wifi": {"rssi_dbm": -61}})
    await read_at(hass, hub_entry, NOON + timedelta(minutes=1))
    assert state_of(hass, RESTART) == "2026-12-28T12:00:40+00:00"
    assert state_of(hass, REASON) == "panic"
    # A second start 25 s after the first: inside the allowance, and told
    # apart by the uptime, which is lower than in the read before.
    hub.controller.set_health({"uptime_s": 5, "reset_reason": "task_wdt"})
    await read_at(hass, hub_entry, NOON + timedelta(minutes=1, seconds=30))
    assert state_of(hass, RESTART) == "2026-12-28T12:01:25+00:00"
    assert state_of(hass, REASON) == "task_wdt"
    # This answer has no Wi-Fi member: the value is unknown, not the old one.
    assert state_of(hass, WIFI) == STATE_UNKNOWN


@enabled
@pytest.mark.parametrize("gain_s", [4, -4])
async def test_last_restart_does_not_move_as_the_clocks_drift_apart(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry, gain_s: int
) -> None:
    """The controller's uptime counter gains or loses four seconds a day
    against Home Assistant's clock. After forty days the two are 160 s
    apart, and the state is the one written first, unchanged. A start after
    that is a new state."""
    with patch(UTCNOW, return_value=NOON):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    first = hass.states.get(RESTART)
    assert first is not None
    for day in range(1, 41):
        hub.controller.health_since -= 86400 + gain_s
        await read_at(hass, hub_entry, NOON + timedelta(days=day))
        now = hass.states.get(RESTART)
        assert now is not None
        assert now.state == first.state == "2026-12-27T12:00:00+00:00", f"day {day}"
        assert now.last_changed == first.last_changed
    answer = hub_entry.runtime_data.health.data
    assert answer is not None
    assert answer.uptime_s == 41 * 86400 + 40 * gain_s
    hub.controller.set_health({"uptime_s": 20, "reset_reason": "sw"})
    await read_at(hass, hub_entry, NOON + timedelta(days=40, minutes=1))
    assert state_of(hass, RESTART) == "2027-02-06T12:00:40+00:00"


@enabled
async def test_every_reason_word(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Each word of the contract is a state; ``unknown`` and a word this
    integration does not know are unknown, never an error."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert hub.controller.health is not None
    words = [reason.value for reason in ResetReason if reason is not ResetReason.UNKNOWN]
    assert len(words) == 15
    for word in words:
        hub.controller.health["reset_reason"] = word
        await read_at(hass, hub_entry, utcnow())
        assert state_of(hass, REASON) == word
    for word in ("unknown", "cosmic_ray"):
        hub.controller.health["reset_reason"] = word
        await read_at(hass, hub_entry, utcnow())
        assert state_of(hass, REASON) == STATE_UNKNOWN
    description = next(d for d in HEALTH_SENSORS if d.key == "restart_reason")
    assert description.options == words


# ----- with the stream ----------------------------------------------------------


@enabled
async def test_follows_the_stream_at_once(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A stream lost for longer than its grace makes the health sensors
    unavailable with the others, and no health is read while it is lost. A
    stream that is back is read at once, with no wait for the minute."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    coordinator = hub_entry.runtime_data
    coordinator._on_event(Event(EventType.DISCONNECTED, error=SerinConnectionError("gone")))
    await pass_grace(hass)
    assert {state_of(hass, e) for e in HEALTH} == {STATE_UNAVAILABLE}
    asked = reads(hub)
    with patch.object(type(coordinator.controller), "available", False):
        await coordinator.health.async_refresh()
    assert reads(hub) == asked
    assert not coordinator.health.last_update_success

    hub.controller.set_health({"uptime_s": 2, "reset_reason": "sw", "wifi": {"rssi_dbm": -60}})
    coordinator._on_event(Event(EventType.SYNCED))
    await wait_for(lambda: state_of(hass, REASON) == "sw")
    assert state_of(hass, WIFI) == "-60"
    assert reads(hub) == asked + 1


@enabled
async def test_keeps_the_last_answer_inside_the_grace(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Inside a lost stream's grace the health sensors keep their state and
    no health is read, also when the minute's read falls due. A stream that
    is back inside the grace is read at once."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    coordinator = hub_entry.runtime_data
    before = {e: state_of(hass, e) for e in HEALTH}
    assert STATE_UNAVAILABLE not in before.values()
    asked = reads(hub)
    coordinator._on_event(Event(EventType.DISCONNECTED, error=SerinConnectionError("gone")))
    with patch.object(type(coordinator.controller), "available", False):
        await coordinator.health.async_refresh()
    await hass.async_block_till_done()
    assert reads(hub) == asked
    assert coordinator.health.last_update_success
    assert {e: state_of(hass, e) for e in HEALTH} == before

    hub.controller.set_health({"uptime_s": 2, "reset_reason": "sw", "wifi": {"rssi_dbm": -60}})
    coordinator._on_event(Event(EventType.SYNCED))
    await wait_for(lambda: state_of(hass, REASON) == "sw")
    assert reads(hub) == asked + 1


@enabled
async def test_a_controller_that_restarted_says_so_when_its_stream_is_back(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    before = state_of(hass, RESTART)
    hub.controller.set_health({"uptime_s": 1, "reset_reason": "brownout"})
    await mock_hook(hub, "stream/drop")
    await wait_for(lambda: state_of(hass, REASON) == "brownout")
    assert state_of(hass, RESTART) not in (before, STATE_UNAVAILABLE)


# ----- reads that fail ----------------------------------------------------------


@enabled
async def test_a_read_that_fails(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """503, no answer, or a route that is gone: unavailable, logged once,
    and back with the next answer."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    restart = state_of(hass, RESTART)
    health = hub_entry.runtime_data.health
    hub.controller.health_unavailable = True
    await health.async_refresh()
    await health.async_refresh()
    assert {state_of(hass, e) for e in HEALTH} == {STATE_UNAVAILABLE}
    assert caplog.text.count("Error fetching Example House health data") == 1
    assert "could not report its Wi-Fi signal" in caplog.text
    # The stream is lost while the health already failed: nothing to change.
    hub_entry.runtime_data.health.async_stream_changed(False)

    hub.controller.health_unavailable = False
    await health.async_refresh()
    assert state_of(hass, WIFI) == "-58"
    assert state_of(hass, RESTART) == restart
    assert "Fetching Example House health data recovered" in caplog.text

    with patch.object(SerinClient, "get_health", side_effect=SerinConnectionError("gone")):
        await health.async_refresh()
    assert {state_of(hass, e) for e in HEALTH} == {STATE_UNAVAILABLE}
    assert "Example House health is unavailable" in caplog.text

    hub.controller.set_health(None)  # a firmware that no longer serves the route
    await health.async_refresh()
    assert health.last_update_success
    assert {state_of(hass, e) for e in HEALTH} == {STATE_UNAVAILABLE}


async def test_a_failed_read_at_setup_waits_for_the_first_answer(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The entry sets up without the health. The sensors come with the first
    answer, and after it the health is read for nobody."""
    hub.controller.health_unavailable = True
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert hub_entry.state is ConfigEntryState.LOADED
    assert not [e for e in HEALTH if entity_registry.async_get(e) is not None]
    await later(hass, 1)
    await wait_for(lambda: reads(hub) == 2)
    assert not [e for e in HEALTH if entity_registry.async_get(e) is not None]

    hub.controller.health_unavailable = False
    await later(hass, 1)
    await wait_for(lambda: entity_registry.async_get(WIFI) is not None)
    assert all(entity_registry.async_get(e) is not None for e in HEALTH)
    assert reads(hub) == 3
    await later(hass, 3)
    assert reads(hub) == 3
    assert await hass.config_entries.async_unload(hub_entry.entry_id)


async def test_unload_while_waiting_for_the_first_answer(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    hub.controller.health_unavailable = True
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    asked = reads(hub)
    await later(hass, 3)
    assert reads(hub) == asked


# ----- over a restart of Home Assistant -----------------------------------------


def stored(native_value: datetime | None) -> tuple[State, dict[str, Any]]:
    """The sensor's state as Home Assistant keeps it over a restart."""
    value: Any = None
    if native_value is not None:
        value = {"__type": "<class 'datetime.datetime'>", "isoformat": native_value.isoformat()}
    text = native_value.isoformat() if native_value is not None else STATE_UNKNOWN
    return State(RESTART, text), {"native_value": value, "native_unit_of_measurement": None}


@enabled
@pytest.mark.parametrize(
    ("kept", "expected"),
    [
        # Within the allowance of the value worked out anew: the kept one stays.
        (datetime(2026, 12, 27, 11, 59, 42, tzinfo=UTC), "2026-12-27T11:59:42+00:00"),
        # The controller started again while Home Assistant was not running.
        (datetime(2026, 12, 20, 8, 0, 0, tzinfo=UTC), "2026-12-27T12:00:00+00:00"),
        # Nothing usable was kept.
        (None, "2026-12-27T12:00:00+00:00"),
    ],
)
async def test_last_restart_is_kept_over_a_restart_of_home_assistant(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    kept: datetime | None,
    expected: str,
) -> None:
    mock_restore_cache_with_extra_data(hass, [stored(kept)])
    with patch(UTCNOW, return_value=NOON):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    assert state_of(hass, RESTART) == expected


@enabled
async def test_a_clock_that_was_behind_is_not_a_restart(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Home Assistant starts before its clock is set, six hours behind, and
    the clock is right a minute later. The time kept from before the restart
    stays through both reads: only a start makes it later."""
    kept = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    mock_restore_cache_with_extra_data(hass, [stored(kept)])
    with patch(UTCNOW, return_value=NOON - timedelta(hours=6)):
        await setup_entry(hass, hub_entry, [Platform.SENSOR])
    first = hass.states.get(RESTART)
    assert first is not None
    assert first.state == kept.isoformat()
    hub.controller.health_since -= 60
    await read_at(hass, hub_entry, NOON + timedelta(minutes=1))
    now = hass.states.get(RESTART)
    assert now is not None
    assert now.state == first.state
    assert now.last_changed == first.last_changed
