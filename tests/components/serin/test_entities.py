"""Tests of the sensor, binary sensor, button and update entities."""

import asyncio
from unittest.mock import patch

import pytest
from aioserin import SerinCommandUnconfirmedError
from custom_components.serin.const import DOMAIN
from custom_components.serin.sensor import SENSORS
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from serin_mock import RunningMock

from .conftest import HUB_ID, mock_hook, report, setup_entry, wait_for


def state_of(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("platform", [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.UPDATE])
async def test_snapshot(
    hass: HomeAssistant,
    single_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
    platform: Platform,
) -> None:
    """The single controller's entities of each platform. It has no filter
    sign, so no button (the hub's are tested below)."""
    await setup_entry(hass, single_entry, [platform])
    await snapshot_platform(hass, entity_registry, snapshot, single_entry.entry_id)


async def test_new_reading_adds_sensor(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A reading a unit starts to send gets its entity then."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR, Platform.BINARY_SENSOR])
    assert state_of(hass, "sensor.kitchen_power") is None
    await mock_hook(hub, "obs", {"unit": 4, "key": "power_w", "value": "812"})
    await wait_for(lambda: state_of(hass, "sensor.kitchen_power") == "812.0")
    # A key neither named nor described makes no entity.
    await mock_hook(hub, "obs", {"unit": 4, "key": "service_counter", "value": "30"})
    await hass.async_block_till_done()
    assert not [s for s in hass.states.async_entity_ids() if "service" in s]


async def test_sensor_follows_unit(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A unit that is not reachable makes its sensors unavailable; an invalid
    reading is unknown."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    entity_id = "sensor.kitchen_room_temperature"
    assert state_of(hass, entity_id) == "24.5"
    await mock_hook(hub, "reach", {"unit": 4})
    await wait_for(lambda: state_of(hass, entity_id) == STATE_UNAVAILABLE)
    await mock_hook(hub, "reach", {"unit": 4, "reach": "reachable"})
    await wait_for(lambda: state_of(hass, entity_id) == "24.5")
    await mock_hook(hub, "obs", {"unit": 4, "key": "intake_temp", "value": "warm"})
    await wait_for(lambda: state_of(hass, entity_id) == STATE_UNKNOWN)


async def test_current_evidence(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A raw value remains inspectable without becoming a current HA observation."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR, Platform.BINARY_SENSOR])
    room = "sensor.kitchen_room_temperature"
    for evidence in ({"freshness": "stale"}, {"validity": "suspect"}):
        await report(hub, hub_entry, 4, "intake_temp", value="22", **evidence)
        assert state_of(hass, room) == STATE_UNKNOWN
        assert hub_entry.runtime_data.data.state.readings[4]["intake_temp"].value == "22"
    await report(hub, hub_entry, 4, "intake_temp", value="0")
    assert state_of(hass, room) == "0.0"
    await report(hub, hub_entry, 4, "filter_sign", value="off")
    assert state_of(hass, "binary_sensor.kitchen_filter") == STATE_OFF
    await report(hub, hub_entry, 4, "filter_sign", freshness="stale")
    assert state_of(hass, "binary_sensor.kitchen_filter") == STATE_UNKNOWN
    fault = "binary_sensor.kitchen_fault"
    await report(hub, hub_entry, 4, "fault", value="1500", validity="suspect")
    state = hass.states.get(fault)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes["fault_code"] is None
    await report(hub, hub_entry, 4, "fault", value="")
    assert state_of(hass, fault) == STATE_OFF


async def test_power_role_preserves_registry_choice(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Receiving a declaration changes the default label and class, keeping the same ID."""
    await setup_entry(hass, hub_entry)
    unique_id = f"{HUB_ID}_u4_operation_on"
    entity_id = entity_registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, unique_id)
    assert entity_id
    original = entity_registry.async_get(entity_id)
    assert original
    assert original.original_device_class == BinarySensorDeviceClass.RUNNING
    entity_registry.async_update_entity(
        entity_id, name="My setting", disabled_by=er.RegistryEntryDisabler.USER
    )
    assert hub.controller.descriptions
    hub.controller.descriptions.append(
        {
            "key": "operation_on",
            "name": "Power (status report)",
            "kind": "onoff",
            "quantity": "boolean",
            "unit": "",
        }
    )
    readings = hub.controller.units[4].readings
    assert readings
    readings.append({"key": "operation_on", "role": "power_report", "polled": True})
    hub.controller.readings_changed()
    await wait_for(
        lambda: (
            (entry := entity_registry.async_get(entity_id)) is not None
            and entry.original_device_class == BinarySensorDeviceClass.POWER
        )
    )
    await hass.async_block_till_done()
    updated = entity_registry.async_get(entity_id)
    assert updated
    assert updated.id == original.id
    assert updated.original_name == "Power (status report)"
    assert updated.original_device_class == BinarySensorDeviceClass.POWER
    assert updated.entity_category is EntityCategory.DIAGNOSTIC
    assert updated.disabled_by == er.RegistryEntryDisabler.USER
    assert updated.name == "My setting"


async def test_issue_entities(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """The three issues: on the controller and on each unit, following only
    the controller's availability."""
    await setup_entry(hass, hub_entry, [Platform.BINARY_SENSOR])
    # Unit 5 is unreachable, yet its issue entity is available and on.
    assert state_of(hass, "binary_sensor.office_unit_unreachable") == STATE_ON
    assert state_of(hass, "binary_sensor.office_fault") == STATE_UNAVAILABLE
    fault = hass.states.get("binary_sensor.guest_room_recorded_fault")
    assert fault is not None
    assert fault.state == STATE_ON
    assert fault.attributes["fault_code"] == "1500"
    assert state_of(hass, "binary_sensor.example_house_bus_down") == STATE_OFF

    await mock_hook(hub, "fault", {"unit": 4, "code": "6607"})
    await wait_for(lambda: state_of(hass, "binary_sensor.kitchen_fault") == STATE_ON)
    kitchen = hass.states.get("binary_sensor.kitchen_recorded_fault")
    assert kitchen is not None
    assert kitchen.state == STATE_ON
    assert kitchen.attributes["fault_code"] == "6607"
    reading = hass.states.get("binary_sensor.kitchen_fault")
    assert reading is not None
    assert reading.attributes["fault_code"] == "6607"

    await mock_hook(hub, "bus", {"bus": "down"})
    await wait_for(lambda: state_of(hass, "binary_sensor.example_house_bus_down") == STATE_ON)
    assert state_of(hass, "binary_sensor.kitchen_unit_unreachable") == STATE_ON


@pytest.mark.parametrize("address", [1, 2], ids=["replacement", "moved"])
async def test_issue_after_replacement(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    address: int,
) -> None:
    """Replay, material changes and clear keep the original equipment subject."""
    controller = hub.controller
    controller.units[1].equipment_id = 257
    controller.units[address].equipment_id = 256
    definition = "unit_fault_recorded"
    controller.raise_issue(definition, 1, "1102", subject_kind="equipment_id")
    await setup_entry(hass, hub_entry, [Platform.BINARY_SENSOR])
    entity_id = entity_registry.async_get_entity_id(
        Platform.BINARY_SENSOR, DOMAIN, f"{HUB_ID}_u256_{definition}"
    )
    assert entity_id is not None
    assert state_of(hass, entity_id) == STATE_OFF
    controller.raise_issue(definition, 256, "6607", subject_kind="equipment_id")
    await wait_for(lambda: state_of(hass, entity_id) == STATE_ON)

    def recorded_code() -> str | None:
        state = hass.states.get(entity_id)
        assert state is not None
        code = state.attributes["fault_code"]
        assert isinstance(code, str | None)
        return code

    assert recorded_code() == "6607"
    assert controller.clear_issue(definition, 1)
    issue = controller.issues[(definition, 256)]
    issue.fault_code = "7102"
    controller.publish(controller.msg_cond(issue))
    await wait_for(lambda: recorded_code() == "7102")
    await mock_hook(hub, "obs", {"unit": address, "key": "fault", "value": "1102"})
    assert recorded_code() == "7102"
    await hub_entry.runtime_data.controller.clear_issue(definition, 256)
    await wait_for(lambda: state_of(hass, entity_id) == STATE_OFF)
    assert recorded_code() is None


async def test_filter_reset(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    # An unavailable element can be listed before the first filter sign (7.5.4).
    del hub.controller.units[4].obs["filter_sign"]
    await setup_entry(hass, hub_entry, [Platform.BUTTON, Platform.BINARY_SENSOR])
    button = "button.kitchen_reset_filter_sign"
    assert entity_registry.async_get(button) is None
    await mock_hook(hub, "obs", {"unit": 4, "key": "filter_sign", "value": "ON"})
    await wait_for(lambda: state_of(hass, "binary_sensor.kitchen_filter") == STATE_ON)
    await wait_for(lambda: entity_registry.async_get(button) is not None)
    entry = entity_registry.async_get(button)
    assert entry is not None
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True
    )
    await wait_for(lambda: state_of(hass, "binary_sensor.kitchen_filter") == STATE_OFF)

    # A temporary loss of support leaves the existing button in the registry.
    del hub.controller.units[4].obs["filter_sign"]
    hub.controller.bump_crev()
    hub.controller.publish_boundary("heartbeat")
    await wait_for(lambda: state_of(hass, button) == STATE_UNAVAILABLE)
    assert entity_registry.async_get(button) == entry

    hub.controller.set_reading(4, "filter_sign", "OFF")
    await wait_for(lambda: state_of(hass, button) != STATE_UNAVAILABLE)
    assert entity_registry.async_get(button) == entry

    # Unit reachability can recover before the sign's status does.
    await report(hub, hub_entry, 4, "filter_sign", status="down")
    assert state_of(hass, button) == STATE_UNAVAILABLE
    await report(hub, hub_entry, 4, "filter_sign", status="ok")
    assert state_of(hass, button) != STATE_UNAVAILABLE

    # Unavailable while the filter sign is not current.
    await mock_hook(hub, "obs", {"unit": 4, "key": "filter_sign", "value": "garbage"})
    with patch("aioserin.ObsMessage.is_current", False):
        hub_entry.runtime_data.async_update_listeners()
        await hass.async_block_till_done()
        assert state_of(hass, button) == STATE_UNAVAILABLE


async def test_filter_reset_error(hass: HomeAssistant, hub_entry: MockConfigEntry) -> None:
    await setup_entry(hass, hub_entry, [Platform.BUTTON])
    with (
        patch(
            "aioserin.SerinController.filter_reset",
            side_effect=SerinCommandUnconfirmedError("u"),
        ) as reset,
        pytest.raises(HomeAssistantError) as caught,
    ):
        await hass.services.async_call(
            BUTTON_DOMAIN,
            SERVICE_PRESS,
            {ATTR_ENTITY_ID: "button.kitchen_reset_filter_sign"},
            blocking=True,
        )
    reset.assert_awaited_once_with(4, check=False)
    assert caught.value.translation_key == "command_unconfirmed"


async def test_update_entity(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """The update entity reports and never installs (D5)."""
    await setup_entry(hass, hub_entry, [Platform.UPDATE])
    entity_id = "update.example_house_firmware_update"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == STATE_ON
    assert state.attributes["installed_version"] == "1.4.0"
    assert state.attributes["latest_version"] == "1.5.0"
    assert state.attributes["supported_features"] == 0

    await mock_hook(hub, "update", {"available_version": None})
    await wait_for(lambda: state_of(hass, entity_id) == STATE_OFF)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["latest_version"] == "1.4.0"

    hub.controller.set_update("unknown", None)
    await wait_for(lambda: state_of(hass, entity_id) == STATE_UNKNOWN)

    # Before the stream's device message, the static read's versions count.
    hub_entry.runtime_data.data.state.device = None
    hub_entry.runtime_data.async_update_listeners()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["installed_version"] == "1.4.0"


async def test_update_unknown_at_setup(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The installed version stays visible before a verified update check."""
    hub.controller.set_update("unknown", None)
    await setup_entry(hass, hub_entry)
    state = hass.states.get("update.example_house_firmware_update")
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes["installed_version"] == "1.4.0"
    assert state.attributes["latest_version"] is None
    assert state.attributes["friendly_name"] == "Example House Firmware update"
    sensor_id = "sensor.example_house_firmware_version"
    assert state_of(hass, sensor_id) == "1.4.0"
    version = entity_registry.async_get(sensor_id)
    update = entity_registry.async_get(state.entity_id)
    assert version is not None
    assert update is not None
    assert version.device_id == update.device_id
    assert version.entity_category is EntityCategory.DIAGNOSTIC
    assert version.unique_id == f"{HUB_ID}_firmware_version"
    assert update.unique_id == f"{HUB_ID}_firmware"


async def test_entity_unique_ids(
    hass: HomeAssistant, hub_entry: MockConfigEntry, entity_registry: er.EntityRegistry
) -> None:
    """Unit entities key on the unit's equipment identity, not its address."""
    await setup_entry(hass, hub_entry, [Platform.SENSOR])
    entry = entity_registry.async_get("sensor.guest_room_room_temperature")
    assert entry is not None
    assert entry.unique_id == f"{HUB_ID}_u107_intake_temp"
    assert entry.platform == DOMAIN


async def test_temperature_precision_in_fahrenheit(
    hass: HomeAssistant, single_entry: MockConfigEntry, entity_registry: er.EntityRegistry
) -> None:
    """The temperature sensors suggest one decimal, also in °F. Home
    Assistant 2026.12 infers one decimal for a temperature without it; the
    integration states it rather than depend on that."""
    precision = {d.key: d.suggested_display_precision for d in SENSORS}
    assert precision["intake_temp"] == precision["ambient_temp"] == 1
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_entry(hass, single_entry, [Platform.SENSOR])
    for entity_id in (
        "sensor.den_heat_pump_outdoor_air_temperature",
        "sensor.den_heat_pump_room_temperature",
    ):
        entry = entity_registry.async_get(entity_id)
        assert entry is not None
        assert entry.options["sensor"]["suggested_display_precision"] == 1
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes["unit_of_measurement"] == "°F"


async def test_optional_controller_issues(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Only declared controller issues on subject zero, across replay, live changes and removal."""
    ctrl = hub.controller
    labels = {
        "bus_degraded": "Bus errors",
        "state_persist_failed": "Device storage error",
        "ctl_addr_occupied": "Controller address in use",
        "group_map_changed": "Group map changed",
    }

    def entity_id(key: str) -> str | None:
        return entity_registry.async_get_entity_id(
            Platform.BINARY_SENSOR, DOMAIN, f"{HUB_ID}_{key}"
        )

    async def wait_state(eid: str, state: str) -> None:
        await wait_for(lambda: state_of(hass, eid) == state)

    ctrl.raise_issue("bus_degraded", 0)
    ctrl.raise_issue("group_map_changed", 14)
    await setup_entry(hass, hub_entry, [Platform.BINARY_SENSOR])
    # Older producers can send additional conditions on their stream.
    bus = entity_id("bus_down")
    assert bus is not None
    assert not any(entity_id(key) for key in labels)
    ctrl.controller_issue_defs = ["bus_down", *labels, "future_controller_issue"]
    ctrl.readings_changed()
    await wait_for(lambda: all(entity_id(key) for key in labels))
    await hass.async_block_till_done()
    assert entity_id("future_controller_issue") is None
    for key, label in labels.items():
        eid = entity_id(key)
        assert eid is not None
        entry = entity_registry.async_get(eid)
        assert entry is not None
        assert entry.original_name == label
        assert entry.entity_category is EntityCategory.DIAGNOSTIC
        assert entry.device_class is None
        expected = None if key == "group_map_changed" else BinarySensorDeviceClass.PROBLEM
        assert entry.original_device_class == expected
        assert state_of(hass, eid) == (STATE_ON if key == "bus_degraded" else STATE_OFF)
        if key != "bus_degraded":
            ctrl.raise_issue(key, 0)
            await wait_state(eid, STATE_ON)
        assert ctrl.clear_issue(key, 0)
        await wait_state(eid, STATE_OFF)
    assert state_of(hass, bus) == STATE_OFF
    errors = entity_id("bus_degraded")
    assert errors is not None
    entity_registry.async_update_entity(
        errors, name="Network check", disabled_by=er.RegistryEntryDisabler.USER
    )
    ctrl.controller_issue_defs = None
    ctrl.readings_changed()
    await wait_for(lambda: not any(entity_id(key) for key in labels))
    assert entity_id("bus_down") == bus
    ctrl.controller_issue_defs = ["bus_down", "bus_degraded"]
    ctrl.readings_changed()
    await wait_for(lambda: entity_id("bus_degraded") == errors)
    restored = entity_registry.async_get(errors)
    assert restored is not None
    assert restored.name == "Network check"
    assert restored.disabled_by is er.RegistryEntryDisabler.USER


@pytest.mark.parametrize(
    ("invalid", "expected"),
    [
        ({"subject_kind": "equipment_id", "state": "cleared"}, STATE_ON),
        ({"subject": 14, "state": "cleared"}, STATE_ON),
        ({"state": "future"}, STATE_UNKNOWN),
    ],
)
async def test_controller_issue_malformed_report(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    invalid: dict[str, str | int],
    expected: str,
) -> None:
    """A malformed report does not establish the presence or absence of a controller issue."""
    ctrl = hub.controller
    ctrl.controller_issue_defs = ["bus_down", "ctl_addr_occupied", "bus_degraded"]
    ctrl.raise_issue("ctl_addr_occupied", 0)
    await setup_entry(hass, hub_entry, [Platform.BINARY_SENSOR])
    eid = "binary_sensor.example_house_controller_address_in_use"
    assert state_of(hass, eid) == STATE_ON
    report = ctrl.msg_cond(ctrl.issues[("ctl_addr_occupied", 0)])
    ctrl.publish({**report, **invalid})
    # Wait for the next controller message before checking an unchanged state.
    ctrl.raise_issue("bus_degraded", 0)
    await wait_for(lambda: state_of(hass, "binary_sensor.example_house_bus_errors") == STATE_ON)
    assert state_of(hass, eid) == expected
    assert ctrl.clear_issue("ctl_addr_occupied", 0)
    await wait_for(lambda: state_of(hass, eid) == STATE_OFF)


async def test_controller_issue_replay_needs_current_declaration(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The new replay's missing issue is not an all-clear from a previous firmware."""
    ctrl = hub.controller
    ctrl.controller_issue_defs = ["bus_down", "bus_degraded"]
    ctrl.raise_issue("bus_degraded", 0)
    await setup_entry(hass, hub_entry, [Platform.BINARY_SENSOR])
    coordinator = hub_entry.runtime_data
    eid = "binary_sensor.example_house_bus_errors"
    assert state_of(hass, eid) == STATE_ON
    read_common = coordinator.controller.refresh_common
    release = asyncio.Event()

    async def delayed() -> None:
        await release.wait()
        await read_common()

    with patch.object(coordinator.controller, "refresh_common", delayed):
        await mock_hook(hub, "stream/drop")
        await wait_for(lambda: state_of(hass, eid) == STATE_UNAVAILABLE)
        del ctrl.issues[("bus_degraded", 0)]
        ctrl.controller_issue_defs = None
        await wait_for(lambda: coordinator.last_update_success)
        assert state_of(hass, eid) in (STATE_UNKNOWN, STATE_UNAVAILABLE)
        release.set()
        await wait_for(lambda: entity_registry.async_get(eid) is None)
