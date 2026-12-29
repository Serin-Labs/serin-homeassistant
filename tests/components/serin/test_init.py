"""Tests of setup, unload, removal and the stream's life."""

import asyncio
from unittest.mock import patch

import pytest
from aioserin import (
    Event,
    EventType,
    SerinAuthenticationError,
    SerinConnectionError,
    SerinError,
    SerinIdentityMismatchError,
    SerinVersionError,
)
from custom_components.serin import async_remove_config_entry_device
from custom_components.serin.const import DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from serin_mock import RunningMock
from serin_mock.fixtures import load_fixture
from serin_mock.state import Unit, Zone

from .conftest import HUB_ID, MockFactory, mock_hook, setup_entry, wait_for

CLIENT = "custom_components.serin.coordinator.SerinClient"


async def test_setup_and_unload(hass: HomeAssistant, hub_entry: MockConfigEntry) -> None:
    await setup_entry(hass, hub_entry)
    assert hub_entry.state is ConfigEntryState.LOADED
    controller = hub_entry.runtime_data.controller
    assert controller.available

    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert hub_entry.state is ConfigEntryState.NOT_LOADED  # type: ignore[comparison-overlap]
    assert not controller.available


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (SerinAuthenticationError("401"), ConfigEntryState.SETUP_ERROR),
        (SerinIdentityMismatchError(HUB_ID, "02c0ffee00ff"), ConfigEntryState.SETUP_ERROR),
        (SerinConnectionError("down"), ConfigEntryState.SETUP_RETRY),
        (SerinError("odd"), ConfigEntryState.SETUP_RETRY),
    ],
)
async def test_setup_errors(
    hass: HomeAssistant,
    hub_entry: MockConfigEntry,
    error: Exception,
    state: ConfigEntryState,
) -> None:
    """The first static read fails fast and plainly."""
    with patch(f"{CLIENT}.get_common", side_effect=error):
        await hass.config_entries.async_setup(hub_entry.entry_id)
        await hass.async_block_till_done()
    assert hub_entry.state is state


async def test_setup_auth_error_starts_reauth(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await mock_hook(hub, "tokens/revoke")
    await hass.config_entries.async_setup(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert hub_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_unsupported_version_repair(
    hass: HomeAssistant, hub_entry: MockConfigEntry, issue_registry: ir.IssueRegistry
) -> None:
    """Firmware too old for the integration raises a repair issue, which goes
    away once the controller is usable."""
    with patch(f"{CLIENT}.get_common", side_effect=SerinVersionError(0, 1)):
        await hass.config_entries.async_setup(hub_entry.entry_id)
        await hass.async_block_till_done()
    assert hub_entry.state is ConfigEntryState.SETUP_RETRY
    issue_id = f"unsupported_version_{hub_entry.entry_id}"
    issue = issue_registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"name": "Example House"}

    await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert hub_entry.state is ConfigEntryState.LOADED  # type: ignore[comparison-overlap]
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (TimeoutError(), ConfigEntryState.SETUP_RETRY),
        (SerinConnectionError("down"), ConfigEntryState.SETUP_RETRY),
        (SerinAuthenticationError("4002"), ConfigEntryState.SETUP_ERROR),
    ],
)
async def test_stream_setup_errors(
    hass: HomeAssistant,
    hub_entry: MockConfigEntry,
    error: Exception,
    state: ConfigEntryState,
) -> None:
    """The stream does not come up after a good static read."""
    with patch("aioserin.SerinController.wait_ready", side_effect=error):
        await hass.config_entries.async_setup(hub_entry.entry_id)
        await hass.async_block_till_done()
    assert hub_entry.state is state


async def test_remove_entry_revokes_token(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry)
    assert hub.server.auth.tokens
    await hass.config_entries.async_remove(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert not hub.server.auth.tokens


async def test_remove_entry_revoke_fails(
    hass: HomeAssistant, hub_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    with patch(
        "custom_components.serin.SerinClient.revoke_token",
        side_effect=SerinConnectionError("down"),
    ):
        await hass.config_entries.async_remove(hub_entry.entry_id)
        await hass.async_block_till_done()
    assert "Could not revoke the token on Example House" in caplog.text


async def test_remove_entry_mode_none(hass: HomeAssistant, single_entry: MockConfigEntry) -> None:
    """Mode none has no token to revoke."""
    with patch("custom_components.serin.SerinClient.revoke_token") as revoke:
        await hass.config_entries.async_remove(single_entry.entry_id)
        await hass.async_block_till_done()
    revoke.assert_not_called()


async def test_single_is_one_device(
    hass: HomeAssistant, single_entry: MockConfigEntry, device_registry: dr.DeviceRegistry
) -> None:
    """A one-unit controller is one device that holds every entity."""
    await setup_entry(hass, single_entry)
    devices = dr.async_entries_for_config_entry(device_registry, single_entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.identifiers == {(DOMAIN, "02c0ffee0002")}
    assert device.manufacturer == "Serin Labs"
    assert device.name == "Den heat pump"


async def test_hub_devices(
    hass: HomeAssistant, hub_entry: MockConfigEntry, device_registry: dr.DeviceRegistry
) -> None:
    """The controller, a device per zone, a device per unit of a multi-unit
    zone, and the outdoor units, each linked to the controller (D2)."""
    await setup_entry(hass, hub_entry)
    devices = dr.async_entries_for_config_entry(device_registry, hub_entry.entry_id)
    controller = next(d for d in devices if (DOMAIN, HUB_ID) in d.identifiers)
    names = sorted(str(d.name) for d in devices if d != controller)
    assert all(d.via_device_id == controller.id for d in devices if d != controller)
    assert controller.sw_version == "1.4.0"
    assert (
        controller.configuration_url == f"http://{hub_entry.data['host']}:{hub_entry.data['port']}/"
    )
    # 1 controller, 12 zones, 3 + 2 + 4 units of multi-unit zones, 2 outdoor
    assert len(devices) == 1 + 12 + 9 + 2, names


async def test_stale_devices_removed(
    hass: HomeAssistant, hub_entry: MockConfigEntry, device_registry: dr.DeviceRegistry
) -> None:
    gone = device_registry.async_get_or_create(
        config_entry_id=hub_entry.entry_id, identifiers={(DOMAIN, f"{HUB_ID}_z99")}
    )
    await setup_entry(hass, hub_entry)
    assert device_registry.async_get(gone.id) is None


async def test_remove_config_entry_device(
    hass: HomeAssistant, hub_entry: MockConfigEntry, device_registry: dr.DeviceRegistry
) -> None:
    """A device the controller still has cannot be deleted by hand."""
    await setup_entry(hass, hub_entry)
    current = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert current is not None
    assert not await async_remove_config_entry_device(hass, hub_entry, current)
    other = device_registry.async_get_or_create(
        config_entry_id=hub_entry.entry_id, identifiers={(DOMAIN, f"{HUB_ID}_z99")}
    )
    assert await async_remove_config_entry_device(hass, hub_entry, other)


async def test_stream_lost_and_back(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Entities follow the stream; each change is logged once at info."""
    await setup_entry(hass, hub_entry)
    entity_id = "climate.kitchen"
    assert hass.states.get(entity_id).state != STATE_UNAVAILABLE  # type: ignore[union-attr]
    coordinator = hub_entry.runtime_data

    await mock_hook(hub, "stream/drop")
    await wait_for(lambda: "is lost" in caplog.text)
    await wait_for(lambda: coordinator.last_update_success)
    await hass.async_block_till_done()
    assert "The connection to Example House is lost" in caplog.text
    assert caplog.text.count("The connection to Example House is lost") == 1
    assert "The connection to Example House is back" in caplog.text
    assert hass.states.get(entity_id).state != STATE_UNAVAILABLE  # type: ignore[union-attr]


async def test_stream_down_makes_entities_unavailable(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    coordinator._on_event(Event(EventType.DISCONNECTED, error=SerinConnectionError("gone")))
    await hass.async_block_till_done()
    assert hass.states.get("climate.kitchen").state == STATE_UNAVAILABLE  # type: ignore[union-attr]
    # The same news again changes nothing.
    coordinator._on_event(Event(EventType.DISCONNECTED, error=SerinConnectionError("gone")))
    coordinator._on_event(Event(EventType.CONNECTED))
    coordinator._on_event(Event(EventType.SYNCED))
    await hass.async_block_till_done()
    assert hass.states.get("climate.kitchen").state != STATE_UNAVAILABLE  # type: ignore[union-attr]

    # A manual refresh while the stream is down fails plainly.
    with patch.object(type(coordinator.controller), "available", False):
        await coordinator.async_refresh()
    assert not coordinator.last_update_success


async def test_token_revoked_while_running(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A token the controller stops accepting asks for a new one."""
    await setup_entry(hass, hub_entry)
    await mock_hook(hub, "password", {"password": "a-new-password"})
    await wait_for(lambda: bool(hass.config_entries.flow.async_progress_by_handler(DOMAIN)))
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows[0]["context"]["source"] == SOURCE_REAUTH
    assert hass.states.get("climate.kitchen").state == STATE_UNAVAILABLE  # type: ignore[union-attr]


async def test_fatal_stop_reloads(hass: HomeAssistant, hub_entry: MockConfigEntry) -> None:
    """A version or identity error stops the stream; the entry is set up
    again, which raises the repair issue or waits for discovery."""
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        coordinator._on_event(Event(EventType.STOPPED, error=SerinVersionError(0, 1)))
        coordinator._on_event(Event(EventType.STOPPED))
    reload.assert_called_once_with(hub_entry.entry_id)


async def test_other_device_at_address_stops(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Another device answers at the entry's address while it runs: the
    stream stops, the entities go unavailable, a repair issue shows, and the
    token is not sent there again."""
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    entity = "binary_sensor.example_house_bus_down"
    assert hass.states.get(entity).state != STATE_UNAVAILABLE  # type: ignore[union-attr]

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        hub.controller.device["device_id"] = "02c0ffee00ff"
        hub.controller.bump_crev()
        hub.controller.publish_boundary("heartbeat")
        await wait_for(lambda: not coordinator.last_update_success)
        await wait_for(lambda: hass.states.get(entity).state == STATE_UNAVAILABLE)  # type: ignore[union-attr]
        requests = hub.server.stats.requests
        await asyncio.sleep(0.5)
        await hass.async_block_till_done()
    assert hub.server.stats.requests == requests
    reload.assert_not_called()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"wrong_device_{hub_entry.entry_id}")
    assert hub_entry.state is ConfigEntryState.LOADED
    assert coordinator.other_device


async def test_other_device_during_setup(hass: HomeAssistant, hub_entry: MockConfigEntry) -> None:
    """The stream finds another device at the address while it starts: the
    entry is not set up and the repair issue shows."""
    with patch(
        "aioserin.SerinController.wait_ready",
        side_effect=SerinIdentityMismatchError(HUB_ID, "02c0ffee00ff"),
    ):
        assert not await hass.config_entries.async_setup(hub_entry.entry_id)
        await hass.async_block_till_done()
    assert hub_entry.state is ConfigEntryState.SETUP_ERROR
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"wrong_device_{hub_entry.entry_id}")


async def test_new_unit_adds_devices(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A unit added on the controller becomes a device without a restart, and
    a unit removed there takes its device away."""
    await setup_entry(hass, hub_entry)
    template = hub.controller.units[4]
    hub.controller.units[19] = Unit(
        addr=19,
        equipment_id=119,
        cls="I",
        model=template.model,
        zone_id="z19",
        name=None,
        constraints=template.constraints,
        reach="reachable",
        obs=dict(template.obs),
    )
    hub.controller.zones["z19"] = Zone("z19", "Attic", [19], None)
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")

    def attic() -> dr.DeviceEntry | None:
        return device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{HUB_ID}_z19"), hub_entry.entry_id
        )

    await wait_for(lambda: attic() is not None and hub_entry.state is ConfigEntryState.LOADED)
    await hass.async_block_till_done()
    assert entity_registry.async_get_entity_id("climate", DOMAIN, f"{HUB_ID}_z19")

    del hub.controller.units[19]
    del hub.controller.zones["z19"]
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")
    await wait_for(lambda: attic() is None)


async def test_names_and_firmware_follow(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A renamed zone or controller and new firmware reach the registry
    without a reload."""
    await setup_entry(hass, hub_entry)
    hub.controller.zones["z4"].name = "Galley"
    hub.controller.name = "Example Home"
    hub.controller.device["fw_version"] = "1.5.0"
    hub.controller.publish(hub.controller.msg_device())
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")

    def zone() -> dr.DeviceEntry | None:
        return device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{HUB_ID}_z4"), hub_entry.entry_id
        )

    await wait_for(lambda: (z := zone()) is not None and z.name == "Galley")
    controller = device_registry.async_get_device_by_identifier(
        (DOMAIN, HUB_ID), hub_entry.entry_id
    )
    assert controller is not None
    assert controller.name == "Example Home"
    assert controller.sw_version == "1.5.0"
    version = hass.states.get("sensor.example_house_firmware_version")
    assert version is not None
    assert version.state == controller.sw_version


async def test_unnamed_zones(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A zone the owner has not named (the empty string) gets a translated
    name from its number; a name that appears later, or goes away, reaches
    the registry without a reload."""
    hub.controller.zones["z4"].name = ""
    hub.controller.zones["z10"].name = ""
    await setup_entry(hass, hub_entry)

    def name(identifier: str) -> str | None:
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, f"{HUB_ID}_{identifier}"), hub_entry.entry_id
        )
        return None if device is None else device.name

    assert name("z4") == "Zone 4"
    assert name("u11") == "Zone 10 unit 11"
    climate = hass.states.get("climate.zone_4")
    assert climate is not None

    hub.controller.zones["z4"].name = "Galley"
    hub.controller.zones["z10"].name = "Open plan"
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")
    await wait_for(lambda: name("z4") == "Galley")
    assert name("u11") == "Open plan unit 11"
    assert hub_entry.state is ConfigEntryState.LOADED

    hub.controller.zones["z4"].name = ""
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")
    await wait_for(lambda: name("z4") == "Zone 4")


async def test_odd_units(
    hass: HomeAssistant, make_mock: MockFactory, device_registry: dr.DeviceRegistry
) -> None:
    """A unit with no equipment identity keys on its address; an indoor unit
    in no zone is a device of its own; a unit of unknown class makes nothing
    (contract S8)."""
    fixture = load_fixture("single")
    first = fixture["units"][0]
    fixture["units"] += [
        {**first, "addr": 2, "equipment_id": 0, "zone_id": None, "name": None},
        {**first, "addr": 3, "equipment_id": 0, "cls": "", "zone_id": None},
    ]
    mock = await make_mock(fixture)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="02c0ffee0002",
        data={CONF_HOST: mock.host, CONF_PORT: mock.port},
    )
    entry.add_to_hass(hass)
    await setup_entry(hass, entry)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, "02c0ffee0002_a2"), entry.entry_id
    )
    assert device is not None
    assert device.name == "Indoor unit 2"
    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, "02c0ffee0002_a3"), entry.entry_id)
        is None
    )


async def test_single_rename(
    hass: HomeAssistant,
    single: RunningMock,
    single_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A one-unit controller's device takes the controller's name."""
    await setup_entry(hass, single_entry)
    single.controller.name = "Den"
    single.controller.bump_crev()
    single.controller.publish_boundary("heartbeat")

    def name() -> str | None:
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, "02c0ffee0002"), single_entry.entry_id
        )
        return device.name if device is not None else None

    await wait_for(lambda: name() == "Den")


async def test_mode_not_followed(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A confirmed command alone cannot substitute for the matching reading (9.4)."""
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    with pytest.raises(TimeoutError):
        await coordinator.async_wait_zone_mode("z4", "heat", 0.05)
    await coordinator.async_wait_zone_mode("z4", "cool", 0.05)
    # Only auto has submodes. The shown unit must supply a current reading.
    await coordinator.async_wait_zone_mode("z10", "auto", 0.05)
    with patch("aioserin.ObsMessage.is_current", False), pytest.raises(TimeoutError):
        await coordinator.async_wait_zone_mode("z4", "cool", 0.05)
    with (
        patch("aioserin.LiveState.unit_available", return_value=False),
        pytest.raises(TimeoutError),
    ):
        await coordinator.async_wait_zone_mode("z4", "cool", 0.05)
    hub.controller.set_reading(4, "mode", "heat")
    await coordinator.async_wait_zone_mode("z4", "heat", 1)
