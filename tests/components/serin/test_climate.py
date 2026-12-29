"""Tests of the zone climate entities, against the mock controller."""

from typing import Any
from unittest.mock import patch

import pytest
from aioserin import (
    SerinAuthenticationError,
    SerinCommandBusyError,
    SerinCommandNotSentError,
    SerinCommandTimeoutError,
    SerinCommandUnconfirmedError,
    SerinConnectionError,
    SerinControllerRestartingError,
    SerinError,
    SerinNotReadyError,
    SerinStaleRequestIdError,
    SerinValidationError,
)
from custom_components.serin.climate import SerinClimate, _on_grid
from custom_components.serin.const import DOMAIN
from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_SWING_HORIZONTAL_MODE,
    ATTR_SWING_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    SERVICE_SET_FAN_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_SWING_HORIZONTAL_MODE,
    SERVICE_SET_SWING_MODE,
    SERVICE_SET_TEMPERATURE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES, ATTR_TEMPERATURE, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from serin_mock import RunningMock

from .conftest import report, setup_entry, wait_for

KITCHEN = "climate.kitchen"
DEN = "climate.den_heat_pump"


def reading(mock: RunningMock, addr: int, key: str) -> str:
    return mock.controller.units[addr].obs[key].value


async def call(hass: HomeAssistant, service: str, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        CLIMATE_DOMAIN, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
    )


async def test_snapshot(
    hass: HomeAssistant,
    single_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    await setup_entry(hass, single_entry, [Platform.CLIMATE])
    await snapshot_platform(hass, entity_registry, snapshot, single_entry.entry_id)


async def test_hub_zones(hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry) -> None:
    """Modes, ranges and options follow each zone's constraints."""
    for key in ("mode", "fan", "vane", "target_temp"):
        del hub.controller.units[2].obs[key]
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    server_room = hass.states.get("climate.server_room")
    assert server_room is not None
    # A cooling-only zone has no heat or auto, and a whole-degree step.
    assert server_room.attributes["hvac_modes"] == [
        HVACMode.OFF,
        HVACMode.COOL,
        HVACMode.DRY,
        HVACMode.FAN_ONLY,
    ]
    assert server_room.attributes["target_temp_step"] == 1.0
    guest = hass.states.get("climate.guest_room")
    assert guest is not None
    assert guest.attributes["fan_modes"] == ["low", "mid_high", "high"]
    # A zone with no reachable member is unavailable.
    office = hass.states.get("climate.office")
    assert office is not None
    assert office.state == "unavailable"
    # A fan-only zone offers no setpoint (R6).
    bedroom_3 = hass.states.get("climate.bedroom_3")
    assert bedroom_3 is not None
    assert bedroom_3.state == HVACMode.FAN_ONLY
    assert (
        not bedroom_3.attributes[ATTR_SUPPORTED_FEATURES] & ClimateEntityFeature.TARGET_TEMPERATURE
    )

    # The new shown member has not reported settings. Never borrow the lead's.
    hub.controller.set_reach(1, "unreachable")
    await wait_for(lambda: hub_entry.runtime_data.data.state.zone_shown("z1") == 2)
    living = hass.states.get("climate.living_room")
    assert living
    assert living.state == "unknown"
    assert not living.attributes[ATTR_SUPPORTED_FEATURES] & ClimateEntityFeature.TARGET_TEMPERATURE
    for key in (ATTR_FAN_MODE, ATTR_SWING_MODE, ATTR_SWING_HORIZONTAL_MODE, ATTR_TEMPERATURE):
        assert living.attributes.get(key) is None


async def test_current_climate_evidence(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    for key in ("mode", "intake_temp", "fan", "target_temp", "vane"):
        await report(hub, hub_entry, 4, key, freshness="stale")
    state = hass.states.get(KITCHEN)
    assert state
    assert state.state == "unknown"
    for key in ("current_temperature", ATTR_TEMPERATURE, ATTR_FAN_MODE, ATTR_SWING_MODE):
        assert state.attributes.get(key) is None
    assert not state.attributes[ATTR_SUPPORTED_FEATURES] & ClimateEntityFeature.TARGET_TEMPERATURE


async def test_recovery_waits_for_power(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    """An unmarked operation_on is thermostat activity, never power."""
    unit = single.controller.units[1]
    del unit.obs["power"]
    single.controller.set_reading(1, "mode", "heat")
    await setup_entry(hass, single_entry, [Platform.CLIMATE])
    state = hass.states.get(DEN)
    assert state
    assert state.state == "unknown"
    single.controller.set_reading(1, "power", "off")
    await wait_for(lambda: hass.states.get(DEN).state == "off")  # type: ignore[union-attr]
    await report(single, single_entry, 1, "operation_on", value="on")
    state = hass.states.get(DEN)
    assert state
    assert state.state == "off"
    single.controller.set_reading(1, "power", "on")
    single.controller.publish(single.controller.msg_unit(unit))
    await wait_for(lambda: hass.states.get(DEN).state == "heat")  # type: ignore[union-attr]
    state = hass.states.get(DEN)
    assert state
    assert state.attributes["hvac_action"] == "heating"
    # A reach change may precede asynchronous observations from the unit.
    single.controller.publish({**single.controller.msg_unit(unit), "reach": "unreachable"})
    await wait_for(lambda: hass.states.get(DEN).state == "unavailable")  # type: ignore[union-attr]
    single.controller.publish({**single.controller.msg_unit(unit), "climate_action": "off"})
    await report(single, single_entry, 1, "mode", value="heat")
    state = hass.states.get(DEN)
    assert state
    assert state.state == "unknown"
    await report(single, single_entry, 1, "power", value="off")
    state = hass.states.get(DEN)
    assert state
    assert state.state == "off"
    await report(single, single_entry, 1, "power", freshness="stale")
    state = hass.states.get(DEN)
    assert state
    assert state.state == "unknown"


async def test_power_reports_follow_observation_order(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Choose the newer source before checking its validity, regardless of replay order."""
    unit = hub.controller.units[4]
    assert unit.readings
    assert hub.controller.descriptions
    hub.controller.descriptions.append(
        {
            "key": "operation_on",
            "name": "Power (status report)",
            "kind": "onoff",
            "unit": "",
            "quantity": "boolean",
        }
    )
    unit.readings.append({"key": "operation_on", "polled": True, "role": "power_report"})
    hub.controller.set_reading(4, "operation_on", "off")
    # The status report can arrive before the register.
    register = unit.obs.pop("power")
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])

    def mode() -> str:
        state = hass.states.get(KITCHEN)
        assert state
        return state.state

    assert mode() == "off"
    unit.obs["power"] = register
    latest = (hub.controller.epoch << 32) | hub.controller.seq
    await report(hub, hub_entry, 4, "power", value="on", seq=latest - 1)
    assert mode() == "off"
    await report(hub, hub_entry, 4, "power", value="on", seq=latest + 1)
    assert mode() == "cool"
    await report(hub, hub_entry, 4, "power", value="on", seq=latest + 1, freshness="stale")
    assert mode() == "unknown"
    await report(hub, hub_entry, 4, "operation_on", value="off", seq=latest + 2)
    assert mode() == "off"
    await report(hub, hub_entry, 4, "power", value="on", seq=latest + 2)
    assert mode() == "unknown"
    await report(hub, hub_entry, 4, "power", value="on", seq=None)
    assert mode() == "unknown"
    await report(hub, hub_entry, 4, "power", value="off", seq=None)
    assert mode() == "off"


async def test_commands(hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry) -> None:
    """Each command reaches the zone's unit, and the stream brings the result."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])

    await call(hass, SERVICE_SET_TEMPERATURE, KITCHEN, **{ATTR_TEMPERATURE: 22.5})
    assert reading(hub, 4, "target_temp") == "22.5"

    await call(hass, SERVICE_SET_HVAC_MODE, KITCHEN, **{ATTR_HVAC_MODE: HVACMode.HEAT})
    assert reading(hub, 4, "mode") == "heat"

    # A mode and a setpoint at once: the setpoint follows in the new mode.
    await call(
        hass,
        SERVICE_SET_TEMPERATURE,
        KITCHEN,
        **{ATTR_TEMPERATURE: 21, ATTR_HVAC_MODE: HVACMode.COOL},
    )
    assert reading(hub, 4, "mode") == "cool"
    assert reading(hub, 4, "target_temp") in ("21", "21.0")

    await call(hass, SERVICE_SET_FAN_MODE, KITCHEN, **{ATTR_FAN_MODE: "high"})
    assert reading(hub, 4, "fan") == "high"
    await call(hass, SERVICE_SET_SWING_MODE, KITCHEN, **{ATTR_SWING_MODE: "pos1"})
    assert reading(hub, 4, "vane") == "pos1"

    await call(hass, SERVICE_TURN_OFF, KITCHEN)
    assert reading(hub, 4, "power").lower() == "off"
    await wait_for(lambda: hass.states.get(KITCHEN).state == HVACMode.OFF)  # type: ignore[union-attr]
    await call(hass, SERVICE_TURN_ON, KITCHEN)
    assert reading(hub, 4, "power").lower() == "on"
    await call(
        hass, SERVICE_SET_TEMPERATURE, KITCHEN, **{ATTR_TEMPERATURE: 20, ATTR_HVAC_MODE: "off"}
    )
    assert reading(hub, 4, "power").lower() == "off"
    await call(hass, SERVICE_SET_HVAC_MODE, KITCHEN, **{ATTR_HVAC_MODE: HVACMode.OFF})
    assert reading(hub, 4, "power").lower() == "off"


async def test_preflight_while_off(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """18 °C fits Heat (17 to 28), but Cool (19 to 30) must not power on first (S25)."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    guest = "climate.guest_room"
    with pytest.raises(ServiceValidationError):
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            guest,
            **{ATTR_HVAC_MODE: HVACMode.COOL, ATTR_TEMPERATURE: 18},
        )
    assert [(r.kind, r.value) for r in hub.controller.records.values()] == []
    assert reading(hub, 7, "power") == "off"

    await call(
        hass,
        SERVICE_SET_TEMPERATURE,
        guest,
        **{ATTR_HVAC_MODE: HVACMode.COOL, ATTR_TEMPERATURE: 19},
    )
    assert [(r.kind, r.value) for r in hub.controller.records.values()] == [
        ("mode", "cool"),
        ("setpoint", "19.0"),
    ]


@pytest.mark.parametrize("invalid", ["unknown_range", "missing_grid", "unsupported", "fan"])
async def test_preflight_unavailable_target(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry, invalid: str
) -> None:
    unit = hub.controller.units[7]
    setpoint = unit.constraint("setpoint")
    modes = unit.constraint("mode")
    assert setpoint
    assert modes
    if invalid == "unknown_range":
        setpoint["ranges"]["cool"] = None
    elif invalid == "missing_grid":
        setpoint["step"] = 0
    elif invalid == "unsupported":
        modes["enum"].remove("cool")
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    coordinator = hub_entry.runtime_data
    entity = SerinClimate(coordinator, coordinator.data.common.zones["z7"])
    destination = HVACMode.FAN_ONLY if invalid == "fan" else HVACMode.COOL
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(hvac_mode=destination, temperature=21)
    assert not hub.controller.records


@pytest.mark.parametrize(
    "target",
    [
        {"target_temp_low": 19},
        {"target_temp_high": 26},
        {"target_temp_low": 25, "target_temp_high": 20},
        {"target_temp_low": 19, "target_temp_high": 26, "temperature": 21},
        {"temperature": 21},
    ],
)
async def test_preflight_band(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry, target: dict[str, int]
) -> None:
    """Exercise the entity directly for shapes Home Assistant can also reject upstream."""
    single.controller.set_reading(1, "mode", "heat")
    single.controller.set_reading(1, "power", "off")
    await setup_entry(hass, single_entry, [Platform.CLIMATE])
    coordinator = single_entry.runtime_data
    entity = SerinClimate(coordinator, coordinator.data.common.zones["z1"])
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(hvac_mode=HVACMode.HEAT_COOL, **target)
    assert not single.controller.records


async def test_mode_only_and_unsupported_shapes(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    coordinator = hub_entry.runtime_data
    entity = SerinClimate(coordinator, coordinator.data.common.zones["z7"])
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature()
    with pytest.raises(ServiceValidationError):
        await entity.async_set_hvac_mode(HVACMode.AUTO)
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(hvac_mode=HVACMode.AUTO, temperature=21)
    await entity.async_set_temperature(hvac_mode=HVACMode.COOL)
    assert [(r.kind, r.value) for r in hub.controller.records.values()] == [("mode", "cool")]


async def test_mode_down_does_not_confirm(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A recovery unit message can precede the mode's change from down to ok."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    controller = hub_entry.runtime_data.controller
    set_mode = controller.set_mode

    async def during_recovery(zone: str, mode: str) -> None:
        await set_mode(zone, mode)
        await report(hub, hub_entry, 4, "mode", value="heat", status="down")

    with (
        patch.object(hub.controller, "effects", return_value=[]),
        patch.object(controller, "set_mode", during_recovery),
        patch("custom_components.serin.climate.MODE_FOLLOW_TIMEOUT", 0.05),
        pytest.raises(HomeAssistantError) as caught,
    ):
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            KITCHEN,
            **{ATTR_HVAC_MODE: HVACMode.HEAT, ATTR_TEMPERATURE: 21},
        )
    assert caught.value.translation_key == "mode_not_observed"
    assert [r.kind for r in hub.controller.records.values()] == ["mode"]


async def test_missing_mode_report(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A mode command may confirm without the stream reporting the new mode."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    with (
        patch.object(hub.controller, "effects", return_value=[]),
        patch("custom_components.serin.climate.MODE_FOLLOW_TIMEOUT", 0.05),
        pytest.raises(HomeAssistantError) as caught,
    ):
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            KITCHEN,
            **{ATTR_HVAC_MODE: HVACMode.HEAT, ATTR_TEMPERATURE: 21},
        )
    assert caught.value.translation_key == "mode_not_observed"
    assert [r.kind for r in hub.controller.records.values()] == ["mode"]


async def test_unconfirmed_mode(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    hub.controller.unconfirm_next = True
    with pytest.raises(HomeAssistantError) as caught:
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            KITCHEN,
            **{ATTR_HVAC_MODE: HVACMode.HEAT, ATTR_TEMPERATURE: 21},
        )
    assert caught.value.translation_key == "command_unconfirmed"
    assert [r.kind for r in hub.controller.records.values()] == ["mode"]


@pytest.mark.parametrize("changed_limits", [True, False])
async def test_mode_changed_target_failed(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry, changed_limits: bool
) -> None:
    """Recheck a changed limit and report partial completion even for a failed write."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    coordinator = hub_entry.runtime_data
    wait_mode = coordinator.async_wait_zone_mode

    async def after_mode(zone_id: str, mode: str, timeout: float) -> None:
        await wait_mode(zone_id, mode, timeout)
        if changed_limits:
            setpoint = hub.controller.units[4].constraint("setpoint")
            assert setpoint
            setpoint["ranges"]["heat"]["max"] = 20.0
            await coordinator.controller.refresh_common()
        else:
            hub.controller.unconfirm_next = True

    with (
        patch.object(coordinator, "async_wait_zone_mode", after_mode),
        pytest.raises(HomeAssistantError) as caught,
    ):
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            KITCHEN,
            **{ATTR_HVAC_MODE: HVACMode.HEAT, ATTR_TEMPERATURE: 21},
        )
    assert caught.value.translation_key == "mode_changed_target_failed"
    assert [r.kind for r in hub.controller.records.values()] == (
        ["mode"] if changed_limits else ["mode", "setpoint"]
    )
    assert reading(hub, 4, "mode") == "heat"


async def test_band_and_hvane(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    """In auto with two setpoints the target is the band (7.5.2)."""
    await setup_entry(hass, single_entry, [Platform.CLIMATE])
    await call(
        hass,
        SERVICE_SET_TEMPERATURE,
        DEN,
        **{ATTR_TARGET_TEMP_LOW: 19, ATTR_TARGET_TEMP_HIGH: 25.5},
    )
    assert reading(single, 1, "target_temp_heat") in ("19", "19.0")
    assert reading(single, 1, "target_temp_cool") == "25.5"
    await call(hass, SERVICE_SET_SWING_HORIZONTAL_MODE, DEN, **{ATTR_SWING_HORIZONTAL_MODE: "left"})
    assert reading(single, 1, "hvane") == "left"
    await wait_for(
        lambda: hass.states.get(DEN).attributes[ATTR_SWING_HORIZONTAL_MODE] == "left"  # type: ignore[union-attr]
    )


@pytest.mark.parametrize(
    ("entity_id", "addr", "step", "low_f", "low_c", "half", "up", "down"),
    [
        (KITCHEN, 4, 1, 66.2, 19, 22.5, 23, 21.5),
        ("climate.server_room", 6, 2, 64.4, 18, 23, 23, 21),
    ],
)
async def test_fahrenheit_on_grid(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_id: str,
    addr: int,
    step: int,
    low_f: float,
    low_c: int,
    half: float,
    up: float,
    down: float,
) -> None:
    """Use HA's service conversions and its displayed step on both Celsius grids."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    state = hass.states.get(entity_id)
    assert state
    increment = state.attributes["target_temp_step"]
    assert increment == step
    for fahrenheit, celsius in (
        (71.5, 22),
        (72.5, half),
        (72, 22),
        (72 + increment, up),
        (72, 22),
        (72 - increment, down),
        (low_f, low_c),
        (86, 30),
    ):
        await call(hass, SERVICE_SET_TEMPERATURE, entity_id, temperature=fahrenheit)
        assert float(reading(hub, addr, "target_temp")) == celsius
    await call(hass, SERVICE_SET_TEMPERATURE, entity_id, hvac_mode=HVACMode.DRY, temperature=72)
    assert reading(hub, addr, "mode") == "dry"
    assert float(reading(hub, addr, "target_temp")) == 22
    with pytest.raises(ServiceValidationError):
        await call(hass, SERVICE_SET_TEMPERATURE, entity_id, temperature=87)
    assert len(hub.controller.records) == 10


@pytest.mark.parametrize("fahrenheit", [False, True])
async def test_target_limits_before_rounding(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry, fahrenheit: bool
) -> None:
    """A target below Cool's limit cannot round itself into range and power on."""
    if fahrenheit:
        hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    with pytest.raises(ServiceValidationError):
        await call(
            hass,
            SERVICE_SET_TEMPERATURE,
            "climate.guest_room",
            hvac_mode=HVACMode.COOL,
            temperature=65.9 if fahrenheit else 18.9,
        )
    assert not hub.controller.records


async def test_celsius_off_grid(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """An explicit Celsius request is already in the controller's units."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    with pytest.raises(ServiceValidationError):
        await call(hass, SERVICE_SET_TEMPERATURE, KITCHEN, temperature=22.222222)
    assert not hub.controller.records


async def test_fahrenheit_fractional_limit(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A half-degree owner limit can fall between two whole-degree setpoints."""
    setpoint = hub.controller.units[6].constraint("setpoint")
    assert setpoint
    setpoint["ranges"]["cool"]["max"] = 25.5
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    await call(hass, SERVICE_SET_TEMPERATURE, "climate.server_room", temperature=77.9)
    assert float(reading(hub, 6, "target_temp")) == 25


@pytest.mark.parametrize(
    ("value", "step", "expected"),
    [(22.22, 0.5, "22"), (22.26, 0.5, "22.5"), (22.75, 0.5, "23"), (22.4, 1.0, "22")],
)
def test_on_grid(value: float, step: float, expected: str) -> None:
    assert _on_grid(value, step) == expected


async def test_unknown_words(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A word outside the constraint's list reads as unknown."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    hub.controller.set_reading(4, "fan", "turbo")
    hub.controller.set_reading(4, "mode", "vent")
    await wait_for(lambda: hass.states.get(KITCHEN).attributes[ATTR_FAN_MODE] is None)  # type: ignore[union-attr]
    state = hass.states.get(KITCHEN)
    assert state is not None
    assert state.state == "unknown"


@pytest.mark.parametrize(
    ("error", "raised", "key"),
    [
        (SerinValidationError("no"), ServiceValidationError, "invalid_value"),
        (
            SerinCommandNotSentError("ns", reason="outside_limit", category="invalid"),
            ServiceValidationError,
            "not_sent_outside_limit",
        ),
        (
            SerinCommandNotSentError("ns", reason="listen_only", category="controller"),
            HomeAssistantError,
            "not_sent_listen_only",
        ),
        (
            SerinCommandNotSentError("ns", reason="queue_full", category="retry"),
            HomeAssistantError,
            "not_sent_retry",
        ),
        (SerinCommandUnconfirmedError("u"), HomeAssistantError, "command_unconfirmed"),
        (SerinCommandBusyError("b"), HomeAssistantError, "command_busy"),
        (SerinStaleRequestIdError("s"), HomeAssistantError, "command_busy"),
        (SerinCommandTimeoutError("t"), HomeAssistantError, "command_timeout"),
        (SerinControllerRestartingError("r"), HomeAssistantError, "controller_restarting"),
        (SerinNotReadyError("n"), HomeAssistantError, "not_ready"),
        (SerinConnectionError("c"), HomeAssistantError, "cannot_connect"),
        (SerinError("e"), HomeAssistantError, "command_failed"),
    ],
)
async def test_command_errors(
    hass: HomeAssistant,
    hub_entry: MockConfigEntry,
    error: Exception,
    raised: type[HomeAssistantError],
    key: str,
) -> None:
    """Each library error becomes a translated Home Assistant error (10.6)."""
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    with (
        patch("aioserin.SerinController.set_fan", side_effect=error),
        pytest.raises(raised) as caught,
    ):
        await call(hass, SERVICE_SET_FAN_MODE, KITCHEN, **{ATTR_FAN_MODE: "high"})
    assert caught.value.translation_domain == DOMAIN
    assert caught.value.translation_key == key


async def test_command_auth_error_starts_reauth(
    hass: HomeAssistant, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    with (
        patch("aioserin.SerinController.set_fan", side_effect=SerinAuthenticationError("401")),
        pytest.raises(HomeAssistantError) as caught,
    ):
        await call(hass, SERVICE_SET_FAN_MODE, KITCHEN, **{ATTR_FAN_MODE: "high"})
    assert caught.value.translation_key == "auth_failed"
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_fan_stage_translations_change_in_place(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Late stage evidence changes only the captions, including on a renamed climate."""
    fan = hub.controller.units[4].constraint("fan")
    assert fan is not None
    fan["stage_count"] = 4
    await setup_entry(hass, hub_entry, [Platform.CLIMATE])
    initial = entity_registry.async_get(KITCHEN)
    assert initial is not None
    assert initial.translation_key == "zone_four_speed"
    entity_registry.async_update_entity(KITCHEN, name="My zone")
    coordinator = hub_entry.runtime_data
    for count, words, translation_key in (
        (3, ["low", "mid_high", "high"], "zone_three_speed"),
        (None, ["low", "mid_low", "mid_high", "high"], "zone"),
    ):
        fan.update(stage_count=count, enum=words)
        hub.controller.bump_crev()
        hub.controller.publish_boundary("heartbeat")
        await wait_for(lambda: coordinator.data.common.crev == hub.controller.crev)
        await hass.async_block_till_done()
        current = entity_registry.async_get(KITCHEN)
        assert current is not None
        assert (current.id, current.name, current.translation_key) == (
            initial.id,
            "My zone",
            translation_key,
        )
        assert hub_entry.runtime_data is coordinator
        state = hass.states.get(KITCHEN)
        assert state is not None
        assert state.attributes["fan_modes"] == words
        await call(hass, SERVICE_SET_FAN_MODE, KITCHEN, **{ATTR_FAN_MODE: "mid_high"})
        assert reading(hub, 4, "fan") == "mid_high"
