"""Tests of the described readings' entities (contract 7.7): one diagnostic
entity per described key of each unit, made from the static read's lists,
and the enable rule (rule 5)."""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from aioserin import DescribedReading, Quantity, ReadingDescription, ReadingKind
from custom_components.serin.const import DOMAIN
from custom_components.serin.readings import NAMED_KEYS, sensor_meta
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
    async_rounded_state,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    Platform,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from serin_mock import RunningMock

from .conftest import HUB_ID, mock_hook, report, setup_entry, wait_for

PLATFORMS: list[str] = [Platform.SENSOR, Platform.BINARY_SENSOR]


def entity_id_of(
    entity_registry: er.EntityRegistry, unit_key: str, key: str, domain: str = Platform.SENSOR
) -> str | None:
    """The entity of a described reading, by its unique ID."""
    return entity_registry.async_get_entity_id(domain, DOMAIN, f"{HUB_ID}_{unit_key}_{key}")


def registry_entry(
    entity_registry: er.EntityRegistry, unit_key: str, key: str, domain: str = Platform.SENSOR
) -> er.RegistryEntry:
    entity_id = entity_id_of(entity_registry, unit_key, key, domain)
    assert entity_id is not None, (unit_key, key)
    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    return entry


def is_described(entry: er.RegistryEntry) -> bool:
    """A described reading's entity: diagnostic, named by the controller."""
    return entry.entity_category is EntityCategory.DIAGNOSTIC and entry.translation_key is None


def state_of(hass: HomeAssistant, entity_id: str | None) -> str | None:
    assert entity_id is not None
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


def attributes_of(hass: HomeAssistant, entity_id: str | None) -> dict[str, Any]:
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return dict(state.attributes)


async def test_entities_from_the_lists(
    hass: HomeAssistant, hub_entry: MockConfigEntry, entity_registry: er.EntityRegistry
) -> None:
    """Every described key of every unit, by kind and quantity; enabled
    when polled; none for a named key or for a unit with no list."""
    await setup_entry(hass, hub_entry, PLATFORMS)

    pressure = registry_entry(entity_registry, "u51", "pressure_high")
    assert pressure.entity_category is EntityCategory.DIAGNOSTIC
    assert pressure.original_name == "High pressure"
    assert pressure.disabled_by is None
    assert pressure.options["sensor"] == {"suggested_display_precision": 0}
    assert state_of(hass, pressure.entity_id) == "2710.0"  # MPa on the wire, shown in kPa
    assert attributes_of(hass, pressure.entity_id) == {
        "device_class": SensorDeviceClass.PRESSURE,
        "state_class": SensorStateClass.MEASUREMENT,
        "unit_of_measurement": "kPa",
        "friendly_name": "North yard High pressure",
    }

    superheat = entity_id_of(entity_registry, "u51", "superheat")
    assert state_of(hass, superheat) == "18.5"
    assert attributes_of(hass, superheat)["device_class"] == SensorDeviceClass.TEMPERATURE_DELTA
    current = entity_id_of(entity_registry, "u51", "comp_current")
    assert attributes_of(hass, current)["unit_of_measurement"] == "A"
    assert state_of(hass, current) == "7.42"
    hours = entity_id_of(entity_registry, "u51", "comp_hours")
    assert attributes_of(hass, hours) == {
        "unit_of_measurement": "h",
        "friendly_name": "North yard Compressor run hours",
    }
    # A quantity word the integration does not know: a plain number.
    duty = registry_entry(entity_registry, "u51", "comp_duty")
    assert duty.original_device_class is None
    assert duty.unit_of_measurement == "%"
    step = entity_id_of(entity_registry, "u51", "fan_step")
    assert state_of(hass, step) == "6.0"
    assert "unit_of_measurement" not in attributes_of(hass, step)
    assert state_of(hass, entity_id_of(entity_registry, "u51", "op_stage")) == "normal"
    assert state_of(hass, entity_id_of(entity_registry, "u51", "model_code")) == "PX-80YA"
    defrost = entity_id_of(entity_registry, "u51", "defrost", Platform.BINARY_SENSOR)
    assert state_of(hass, defrost) == STATE_OFF
    # Polled, with no value yet: unknown (rule 3).
    oil = entity_id_of(entity_registry, "u51", "oil_recovery", Platform.BINARY_SENSOR)
    assert state_of(hass, oil) == STATE_UNKNOWN
    assert state_of(hass, entity_id_of(entity_registry, "u2", "pipe_temp")) == "31.0"
    assert state_of(hass, entity_id_of(entity_registry, "u8", "pipe_temp")) == STATE_UNKNOWN
    # Unit 7's equipment identity is 107: the unique ID follows it.
    assert state_of(hass, entity_id_of(entity_registry, "u107", "liquid_pipe_temp")) == "17.5"

    # Not polled when first seen: disabled by the integration.
    for unit_key, key in (("u51", "lev1"), ("u52", "lev1"), ("u4", "remote_temp")):
        entry = registry_entry(entity_registry, unit_key, key)
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entry.entity_id) is None

    # Named keys keep their named entity (rule 2); unit 6 lists nothing.
    entries = er.async_entries_for_config_entry(entity_registry, hub_entry.entry_id)
    unique_ids = [e.unique_id for e in entries]
    assert unique_ids.count(f"{HUB_ID}_u1_intake_temp") == 1
    assert (
        registry_entry(entity_registry, "u1", "intake_temp").translation_key == "room_temperature"
    )
    assert unique_ids.count(f"{HUB_ID}_u51_compressor_hz") == 1
    named = registry_entry(entity_registry, "u51", "compressor_hz")
    assert named.translation_key == "compressor_frequency"
    assert not [u for u in unique_ids if u.startswith(f"{HUB_ID}_u6_") and "pipe" in u]
    described = [e for e in entries if is_described(e)]
    # 17 indoor units with 3 keys, 17 on unit 51 (not compressor_hz), 5 on unit 52.
    assert len(described) == 17 * 3 + 17 + 5


async def test_no_generic_entity_for_a_named_key(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Rule 2: a controller may list any named key, the command kinds' keys
    too; the integration makes no described entity for one, and a change of
    the lists leaves the named entities alone."""
    await setup_entry(hass, hub_entry, PLATFORMS)
    data = hub_entry.runtime_data.data
    listed_named = {
        (addr, reading.key)
        for addr, unit in data.common.units.items()
        for reading in unit.readings
        if reading.key in NAMED_KEYS
    }
    assert {key for _, key in listed_named} == {
        "power", "mode", "target_temp", "fan", "vane", "hvane", "intake_temp", "compressor_hz",
    }  # fmt: skip
    assert len(listed_named) == 16 * 5 + 6 + 1 + 1
    entries = er.async_entries_for_config_entry(entity_registry, hub_entry.entry_id)
    by_unique_id: dict[str, list[er.RegistryEntry]] = {}
    for entry in entries:
        by_unique_id.setdefault(entry.unique_id, []).append(entry)
    for addr, key in listed_named:
        found = by_unique_id.get(f"{HUB_ID}_{data.topology.unit_keys[addr]}_{key}", [])
        assert len(found) <= 1, (addr, key)
        assert not [e for e in found if is_described(e)], (addr, key)
    names = {d.name for key, d in data.common.readings.items() if key in NAMED_KEYS}
    assert not [e for e in entries if is_described(e) and e.original_name in names]

    room = registry_entry(entity_registry, "u1", "intake_temp").entity_id
    for key in ("intake_temp", "power"):
        await mock_hook(hub, "reading/polled", {"unit": 1, "key": key, "polled": False})
    await mock_hook(hub, "reading/remove", {"unit": 51, "key": "compressor_hz"})
    await wait_for(lambda: "compressor_hz" not in hub_entry.runtime_data.data.common.readings)
    await hass.async_block_till_done()
    assert state_of(hass, room) == "20.5"
    assert registry_entry(entity_registry, "u51", "compressor_hz").translation_key is not None


async def test_values_follow_the_stream(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await setup_entry(hass, hub_entry, PLATFORMS)
    superheat = entity_id_of(entity_registry, "u51", "superheat")
    stage = entity_id_of(entity_registry, "u51", "op_stage")
    oil = entity_id_of(entity_registry, "u51", "oil_recovery", Platform.BINARY_SENSOR)
    await mock_hook(hub, "obs", {"unit": 51, "key": "superheat", "value": "21.25"})
    await mock_hook(hub, "obs", {"unit": 51, "key": "op_stage", "value": "defrost"})
    await mock_hook(hub, "obs", {"unit": 51, "key": "oil_recovery", "value": "On"})
    await wait_for(lambda: state_of(hass, oil) == STATE_ON)
    assert state_of(hass, superheat) == "21.25"
    assert state_of(hass, stage) == "defrost"
    await mock_hook(hub, "obs", {"unit": 51, "key": "superheat", "value": "n/a"})
    await mock_hook(hub, "obs", {"unit": 51, "key": "oil_recovery", "value": "maybe"})
    await wait_for(lambda: state_of(hass, oil) == STATE_UNKNOWN)
    assert state_of(hass, superheat) == STATE_UNKNOWN

    await report(hub, hub_entry, 51, "superheat", value="22", freshness="stale")
    await report(hub, hub_entry, 51, "op_stage", value=" ")
    await report(hub, hub_entry, 51, "oil_recovery", value="off", validity="suspect")
    assert state_of(hass, superheat) == STATE_UNKNOWN
    assert state_of(hass, stage) == STATE_UNKNOWN
    assert state_of(hass, oil) == STATE_UNKNOWN
    await report(hub, hub_entry, 51, "op_stage", value="normal")
    assert state_of(hass, stage) == "normal"

    # An invalid reading is unknown (8.2).
    hub.controller.units[51].obs["op_stage"].value = "start"
    original = hub.controller.msg_obs

    def invalid(unit: Any, key: str) -> dict[str, Any]:
        message = original(unit, key)
        message["validity"] = "invalid"
        return message

    hub.controller.msg_obs = invalid  # type: ignore[method-assign]
    hub.controller.publish(invalid(hub.controller.units[51], "op_stage"))
    await wait_for(lambda: state_of(hass, stage) == STATE_UNKNOWN)

    # A unit that is not reachable makes its described entities unavailable.
    await mock_hook(hub, "reach", {"unit": 51})
    await wait_for(lambda: state_of(hass, superheat) == STATE_UNAVAILABLE)
    assert state_of(hass, oil) == STATE_UNAVAILABLE


async def test_compressor_running(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Use the controller's activity report independently of frequency and the old flag."""
    controller = hub.controller
    key = "compressor_running"
    for field, label in ((key, "Compressor running"), ("outdoor_running", "Outdoor unit running")):
        controller.add_described(
            51, field, True, {"name": label, "kind": "onoff", "quantity": "boolean", "unit": ""}
        )
    rows = controller.units[51].readings
    assert rows
    activity = next(item for item in rows if item["key"] == key)
    activity.update(role="running", presentation="conditional")
    legacy = next(item for item in rows if item["key"] == "outdoor_running")
    legacy["presentation"] = "service_only"
    controller.set_reading(51, "outdoor_running", "OFF")
    await setup_entry(hass, hub_entry, PLATFORMS)

    old = registry_entry(entity_registry, "u51", "outdoor_running", Platform.BINARY_SENSOR)
    assert old.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert old.original_device_class is None
    # A fresh 62 Hz reading alone cannot discover an activity sensor.
    assert entity_id_of(entity_registry, "u51", key, Platform.BINARY_SENSOR) is None
    assert entity_id_of(entity_registry, "u52", key, Platform.BINARY_SENSOR) is None
    controller.set_reading(51, key, "")
    await wait_for(lambda: hub_entry.runtime_data.data.state.reading(51, key) is not None)
    await report(hub, hub_entry, 51, key, value="ON", freshness="stale")
    assert entity_id_of(entity_registry, "u51", key, Platform.BINARY_SENSOR) is None

    # Off is evidence of support, even as the very first usable value.
    controller.set_reading(51, "compressor_hz", "0")
    controller.set_reading(51, key, "off")
    await wait_for(
        lambda: entity_id_of(entity_registry, "u51", key, Platform.BINARY_SENSOR) is not None
    )
    await hass.async_block_till_done()
    running = registry_entry(entity_registry, "u51", key, Platform.BINARY_SENSOR)
    assert is_described(running)
    assert running.disabled_by is None
    assert running.original_name == "Compressor running"
    assert running.original_device_class == BinarySensorDeviceClass.RUNNING
    assert state_of(hass, running.entity_id) == STATE_OFF
    await report(hub, hub_entry, 51, key, validity="invalid")
    assert state_of(hass, running.entity_id) == STATE_UNKNOWN

    controller.set_reading(51, "compressor_hz", "1")
    controller.set_reading(51, key, "ON")
    await wait_for(lambda: state_of(hass, running.entity_id) == STATE_ON)
    await report(hub, hub_entry, 51, key, freshness="stale")
    assert state_of(hass, running.entity_id) == STATE_UNKNOWN
    controller.set_reach(51, "unreachable")
    await wait_for(lambda: state_of(hass, running.entity_id) == STATE_UNAVAILABLE)

    # Older firmware may omit the role. Preserve the entity as an ordinary on/off reading.
    del activity["role"]
    controller.readings_changed()
    await wait_for(lambda: hub_entry.runtime_data.data.common.crev == controller.crev)
    updated = registry_entry(entity_registry, "u51", key, Platform.BINARY_SENSOR)
    assert updated.id == running.id
    assert updated.original_device_class is None


async def test_compressor_hours(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Both a new unit and an existing disabled counter need a usable reported value."""
    controller = hub.controller
    key = "compressor_hours"
    description = {
        "name": "Compressor operating hours",
        "kind": "number",
        "quantity": "number",
        "unit": "h",
    }
    controller.add_described(51, key, False, description)
    controller.add_described(52, key, True)
    controller.set_reading(51, key, "")
    rows = [
        next(r for r in controller.units[addr].readings or [] if r["key"] == key)
        for addr in (51, 52)
    ]
    rows[1]["presentation"] = "conditional"
    await setup_entry(hass, hub_entry, PLATFORMS)
    existing = registry_entry(entity_registry, "u51", key)
    assert existing.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entity_id_of(entity_registry, "u52", key) is None

    rows[0]["presentation"] = "conditional"
    await set_group(hass, hub, hub_entry, rows, True)
    controller.set_reading(52, key, "")
    await wait_for(lambda: hub_entry.runtime_data.data.state.reading(52, key) is not None)
    for addr in (51, 52):
        await report(hub, hub_entry, addr, key, value="12", freshness="stale")
        await report(hub, hub_entry, addr, key, value="0", validity="invalid")
    assert (
        registry_entry(entity_registry, "u51", key).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert entity_id_of(entity_registry, "u52", key) is None
    for addr in (51, 52):
        controller.set_reading(addr, key, "0")
    await wait_for(lambda: entity_id_of(entity_registry, "u52", key) is not None)
    await hass.async_block_till_done()
    assert registry_entry(entity_registry, "u51", key).id == existing.id
    for addr in (51, 52):
        hours = registry_entry(entity_registry, f"u{addr}", key)
        assert is_described(hours)
        assert hours.disabled_by is None
        assert hours.unit_of_measurement == "h"
        assert state_of(hass, hours.entity_id) == "0.0"
        await report(hub, hub_entry, addr, key, value="1")
        assert state_of(hass, hours.entity_id) == "1.0"
        await report(hub, hub_entry, addr, key, freshness="stale")
        assert state_of(hass, hours.entity_id) == STATE_UNKNOWN


async def test_polled_enables_only_what_the_integration_disabled(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Rule 5: polled later true enables an entity disabled by the
    integration, at once; a person's choice stands; polled false disables
    nothing."""
    await setup_entry(hass, hub_entry, PLATFORMS)
    coordinator = hub_entry.runtime_data
    lev1 = registry_entry(entity_registry, "u51", "lev1").entity_id
    low = registry_entry(entity_registry, "u51", "pressure_low").entity_id
    voltage = registry_entry(entity_registry, "u51", "supply_voltage").entity_id
    current = registry_entry(entity_registry, "u51", "comp_current").entity_id
    # The person disables one the integration disabled, and enables another.
    entity_registry.async_update_entity(low, disabled_by=er.RegistryEntryDisabler.USER)
    entity_registry.async_update_entity(voltage, disabled_by=None)
    # The person disables one that was enabled.
    entity_registry.async_update_entity(current, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()

    for key in ("lev1", "pressure_low", "comp_current"):
        await mock_hook(hub, "reading/polled", {"unit": 51, "key": key, "polled": True})
    await mock_hook(hub, "reading/polled", {"unit": 51, "key": "discharge_temp", "polled": False})
    await mock_hook(hub, "reading/polled", {"unit": 51, "key": "supply_voltage", "polled": False})
    await wait_for(lambda: hass.states.get(lev1) is not None)
    assert state_of(hass, lev1) == STATE_UNKNOWN  # enabled at once, no value yet
    assert hub_entry.runtime_data is coordinator  # without a reload of its own
    assert registry_entry(entity_registry, "u51", "lev1").disabled_by is None
    assert (
        registry_entry(entity_registry, "u51", "pressure_low").disabled_by
        is er.RegistryEntryDisabler.USER
    )
    assert (
        registry_entry(entity_registry, "u51", "comp_current").disabled_by
        is er.RegistryEntryDisabler.USER
    )
    assert registry_entry(entity_registry, "u51", "supply_voltage").disabled_by is None
    discharge = registry_entry(entity_registry, "u51", "discharge_temp")
    assert discharge.disabled_by is None
    assert state_of(hass, discharge.entity_id) == "71.5"

    # Home Assistant reloads the entry after an entity was enabled, as when a
    # person enables one; the entities are the same after it.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done()
    await wait_for(lambda: hub_entry.runtime_data is not coordinator)
    assert hub_entry.state is ConfigEntryState.LOADED
    await wait_for(lambda: hass.states.get(voltage) is not None)
    assert state_of(hass, lev1) == STATE_UNKNOWN
    assert hass.states.get(low) is None


async def test_no_enabling_while_new_entities_are_disabled(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """With the entry's option to disable new entities, Home Assistant marks
    every new entity disabled by the integration; the integration then
    enables none, as it cannot tell its own from the person's choice."""
    hass.config_entries.async_update_entry(hub_entry, pref_disable_new_entities=True)
    await setup_entry(hass, hub_entry, PLATFORMS)
    pressure = registry_entry(entity_registry, "u51", "pressure_high")
    assert pressure.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    crev = hub.controller.crev
    await mock_hook(hub, "reading/polled", {"unit": 51, "key": "lev1", "polled": True})
    await wait_for(lambda: hub_entry.runtime_data.data.common.crev != crev)
    await hass.async_block_till_done()
    lev1 = registry_entry(entity_registry, "u51", "lev1")
    assert lev1.disabled_by is er.RegistryEntryDisabler.INTEGRATION


COIL_UNITS = (14, 15, 16, 17, 18)
COIL_KEYS = ("liquid_pipe_temp", "pipe_temp", "indoor_eev_pulse")
OPTIONAL_COIL = "indoor_th4_temp"


def add_coils(hub: RunningMock) -> list[dict[str, Any]]:
    """The same conditional detailed group on five single-unit zones."""
    group = []
    for addr in COIL_UNITS:
        for key, name in [
            ("liquid_pipe_temp", "Liquid pipe temperature"),
            ("pipe_temp", "Gas pipe temperature"),
            ("indoor_eev_pulse", "Indoor valve pulses (Li)"),
            (OPTIONAL_COIL, "Indoor TH4 temperature"),
        ]:
            valve = key == "indoor_eev_pulse"
            hub.controller.add_described(
                addr,
                key,
                False,
                {
                    "name": name,
                    "kind": "number",
                    "quantity": "pulse" if valve else "temperature",
                    "unit": "" if valve else "°C",
                },
            )
            item = next(r for r in hub.controller.units[addr].readings or [] if r["key"] == key)
            item.update(name=name, presentation="conditional", polled=False, poll_controlled=True)
            group.append(item)
    return group


async def set_group(
    hass: HomeAssistant,
    hub: RunningMock,
    entry: MockConfigEntry,
    group: list[dict[str, Any]],
    polled: bool,
) -> None:
    for item in group:
        item["polled"] = polled
    hub.controller.readings_changed()
    await wait_for(lambda: entry.runtime_data.data.common.crev == hub.controller.crev)
    await hass.async_block_till_done()


@pytest.mark.parametrize("replay", [False, True], ids=["live", "replay"])
async def test_replacement_during_common_refresh(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    replay: bool,
) -> None:
    """A replacement's stream can arrive first. Never publish its data as the old unit."""
    for item in add_coils(hub):
        item["polled"] = True
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    controller = hub.controller
    room = registry_entry(entity_registry, "u14", "intake_temp")
    other = registry_entry(entity_registry, "u15", "intake_temp")
    before = state_of(hass, other.entity_id)
    assert before != STATE_UNAVAILABLE
    read_common = coordinator.controller.refresh_common
    release = asyncio.Event()

    async def delayed() -> None:
        await release.wait()
        await read_common()

    with patch.object(coordinator.controller, "refresh_common", delayed):
        if replay:
            await mock_hook(hub, "stream/drop")
            await wait_for(lambda: not coordinator.last_update_success)
        unit = controller.units[14]
        unit.equipment_id = 256
        controller.bump_crev()
        controller.publish(controller.msg_unit(unit))
        controller.set_reading(14, "intake_temp", "35.5")
        controller.set_reading(14, OPTIONAL_COIL, "24.5")
        await wait_for(lambda: coordinator.controller.state.reading(14, OPTIONAL_COIL) is not None)
        await hass.async_block_till_done()
        assert entity_id_of(entity_registry, "u14", OPTIONAL_COIL) is None
        assert state_of(hass, room.entity_id) == STATE_UNAVAILABLE
        assert state_of(hass, other.entity_id) == before
        release.set()
        await wait_for(lambda: entity_id_of(entity_registry, "u256", OPTIONAL_COIL) is not None)
        await hass.async_block_till_done()
    assert state_of(hass, entity_id_of(entity_registry, "u256", OPTIONAL_COIL)) == "24.5"
    replacement = registry_entry(entity_registry, "u256", "intake_temp")
    assert replacement.entity_id != room.entity_id
    assert state_of(hass, replacement.entity_id) == "35.5"


async def test_unit_history_after_absence(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The zone survives a move and replacement. Its unit readings have separate histories."""
    controller = hub.controller
    zone = controller.zones["z14"]
    zone.name = ""
    await setup_entry(hass, hub_entry)
    room = registry_entry(entity_registry, "u14", "intake_temp")
    assert room.entity_id == "sensor.zone_14_room_temperature"
    climate = entity_registry.async_get("climate.zone_14")
    assert climate is not None
    assert await hass.config_entries.async_unload(hub_entry.entry_id)

    # A move keeps the equipment identity and registry entry.
    unit = controller.units.pop(14)
    unit.addr = 19
    controller.units[19] = unit
    zone.members = [19]
    controller.bump_crev()
    await setup_entry(hass, hub_entry)
    moved = registry_entry(entity_registry, "u14", "intake_temp")
    assert (moved.entity_id, moved.id) == (room.entity_id, room.id)
    assert await hass.config_entries.async_unload(hub_entry.entry_id)

    # One census without the zone frees the old room entity ID.
    del controller.units[19], controller.zones["z14"]
    controller.bump_crev()
    await setup_entry(hass, hub_entry)
    assert entity_registry.async_get(room.entity_id) is None
    assert await hass.config_entries.async_unload(hub_entry.entry_id)

    unit.equipment_id = 256
    controller.units[19] = unit
    controller.zones["z14"] = zone
    controller.bump_crev()
    await setup_entry(hass, hub_entry)
    replacement = registry_entry(entity_registry, "u256", "intake_temp")
    assert replacement.entity_id != room.entity_id
    assert replacement.original_name == room.original_name
    assert replacement.unique_id in replacement.entity_id
    issue = registry_entry(entity_registry, "u256", "unit_unreachable", Platform.BINARY_SENSOR)
    assert issue.unique_id in issue.entity_id
    restored = entity_registry.async_get(climate.entity_id)
    assert restored is not None
    assert restored.id == climate.id

    entity_registry.async_update_entity(
        replacement.entity_id, new_entity_id="sensor.my_room", name="My thermometer"
    )
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    current = registry_entry(entity_registry, "u256", "intake_temp")
    assert (current.entity_id, current.id, current.name) == (
        "sensor.my_room",
        replacement.id,
        "My thermometer",
    )


async def test_outdoor_replacement_first_reading(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The first outdoor report can arrive after HA removes the previous device."""
    await setup_entry(hass, hub_entry)
    old = registry_entry(entity_registry, "u51", "ambient_temp")
    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    unit = hub.controller.units[51]
    unit.equipment_id = 257
    del unit.obs["ambient_temp"]
    hub.controller.bump_crev()
    await setup_entry(hass, hub_entry)
    assert entity_registry.async_get(old.entity_id) is None
    hub.controller.set_reading(51, "ambient_temp", "18.5")
    await wait_for(lambda: entity_id_of(entity_registry, "u257", "ambient_temp") is not None)
    new = registry_entry(entity_registry, "u257", "ambient_temp")
    assert new.entity_id != old.entity_id
    assert state_of(hass, new.entity_id) == "18.5"


@pytest.mark.parametrize("source", ["replay", "restart", "boundary", "unit", "zone"])
async def test_polling_revision_before_discovery(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    source: str,
) -> None:
    """A replay or live sample can arrive after polling stops but before Common catches up."""
    controller = hub.controller
    group = add_coils(hub)
    for item in group:
        item["polled"] = True
    await setup_entry(hass, hub_entry, PLATFORMS)
    coordinator = hub_entry.runtime_data
    # This disabled upgrade entry is eligible under the previous revision, too.
    lev = next(r for r in controller.units[51].readings or [] if r["key"] == "lev1")
    lev.update(presentation="conditional")
    await set_group(hass, hub, hub_entry, [lev], True)
    read_common = coordinator.controller.refresh_common
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed() -> None:
        started.set()
        await release.wait()
        await read_common()

    replay = source in ("replay", "restart")
    with patch.object(coordinator.controller, "refresh_common", delayed):
        try:
            if replay:
                await mock_hook(hub, "stream/drop")
                await wait_for(lambda: not coordinator.last_update_success)
            for item in controller.units[14].readings or []:
                if item["key"] in COIL_KEYS:
                    item["polled"] = False
            lev["polled"] = False
            # A controller restart can reuse a revision number (§7.6).
            if source != "restart":
                controller.bump_crev()
            if source == "boundary":
                controller.publish_boundary("heartbeat")
            elif source == "unit":
                controller.publish(controller.msg_unit(controller.units[14]))
            elif source == "zone":
                controller.publish(controller.msg_zone(controller.zones["z14"]))
            controller.set_reading(14, COIL_KEYS[0], "16")
            controller.set_reading(51, "lev1", "28")
            async with asyncio.timeout(5):
                await started.wait()
            controller.set_reading(14, COIL_KEYS[1], "18")
            controller.set_reading(15, COIL_KEYS[0], "20")
            await wait_for(lambda: coordinator.data.state.reading(15, COIL_KEYS[0]) is not None)
            await hass.async_block_till_done()
            assert entity_id_of(entity_registry, "u14", COIL_KEYS[0]) is None
            assert entity_id_of(entity_registry, "u14", COIL_KEYS[1]) is None
            assert (
                registry_entry(entity_registry, "u51", "lev1").disabled_by
                is er.RegistryEntryDisabler.INTEGRATION
            )
        finally:
            release.set()
        # The other unit still polls this group. Apply the retained evidence once safe.
        await wait_for(lambda: entity_id_of(entity_registry, "u15", COIL_KEYS[0]) is not None)
        await hass.async_block_till_done()
    assert entity_id_of(entity_registry, "u14", COIL_KEYS[0]) is None
    assert entity_id_of(entity_registry, "u14", COIL_KEYS[1]) is None
    assert (
        registry_entry(entity_registry, "u51", "lev1").disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert state_of(hass, entity_id_of(entity_registry, "u15", COIL_KEYS[0])) == "20.0"


async def test_follow_polling_enabled(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Only the scheduled, supported readings follow the group. Overrides survive reload."""
    group = add_coils(hub)
    await setup_entry(hass, hub_entry, PLATFORMS)
    hass.config_entries.async_update_entry(
        hub_entry, options={"follow_detailed_polling": True, "managed_readings": {}}
    )
    await set_group(hass, hub, hub_entry, group, True)
    assert not hub_entry.options["managed_readings"]
    for addr in COIL_UNITS:
        for key in COIL_KEYS:
            hub.controller.set_reading(addr, key, "5")
    await wait_for(lambda: entity_id_of(entity_registry, "u18", COIL_KEYS[-1]) is not None)
    await hass.async_block_till_done()

    def readings() -> list[er.RegistryEntry]:
        return [
            registry_entry(entity_registry, f"u{addr}", key)
            for addr in COIL_UNITS
            for key in COIL_KEYS
        ]

    ids = {reg.unique_id for reg in readings()}
    await set_group(hass, hub, hub_entry, group, True)  # interval-only revision
    coordinator = hub_entry.runtime_data
    await set_group(hass, hub, hub_entry, group, False)
    assert all(reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION for reg in readings())
    assert all(hass.states.get(reg.entity_id) is None for reg in readings())
    assert hub_entry.options["managed_readings"] == dict.fromkeys(ids, False)
    assert hub_entry.runtime_data is coordinator
    assert entity_id_of(entity_registry, "u14", OPTIONAL_COIL) is None
    assert registry_entry(entity_registry, "u14", "intake_temp").disabled_by is None
    assert (
        registry_entry(
            entity_registry, "u14", "unit_unreachable", Platform.BINARY_SENSOR
        ).disabled_by
        is None
    )

    # Manual enable releases the entity. Restart carries over the other 14.
    manual, disabled, *_ = readings()
    entity_registry.async_update_entity(manual.entity_id, disabled_by=None)
    await hass.async_block_till_done()
    assert manual.unique_id not in hub_entry.options["managed_readings"]
    assert await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    await set_group(hass, hub, hub_entry, group, True)
    assert all(reg.disabled_by is None for reg in readings())
    assert all(state_of(hass, reg.entity_id) == "5.0" for reg in readings())
    entity_registry.async_update_entity(
        disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert disabled.unique_id not in hub_entry.options["managed_readings"]
    await set_group(hass, hub, hub_entry, group, False)
    await set_group(hass, hub, hub_entry, group, False)
    assert readings()[0].disabled_by is None
    assert readings()[1].disabled_by is er.RegistryEntryDisabler.USER
    assert sum(reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION for reg in readings()) == 13
    await set_group(hass, hub, hub_entry, group, True)
    assert readings()[1].disabled_by is er.RegistryEntryDisabler.USER
    assert {reg.unique_id for reg in readings()} == ids


async def test_follow_polling_existing_selection(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Offer named choices, preserve unselected entities and stop following on opt-out."""
    group = add_coils(hub)
    for item in group:
        item["polled"] = True
    for addr in COIL_UNITS:
        hub.controller.set_reading(addr, COIL_KEYS[0], "20")
    await setup_entry(hass, hub_entry, PLATFORMS)
    flow = hass.config_entries.options
    step = await flow.async_init(hub_entry.entry_id)
    schema = step["data_schema"]
    assert schema is not None
    assert not schema({})["managed_readings"]
    selected = registry_entry(entity_registry, "u14", COIL_KEYS[0])
    choices = schema.schema["managed_readings"].config["options"]
    assert len(choices) == 5
    assert any(
        option["value"] == selected.unique_id and "Bedroom 1" in option["label"]
        for option in choices
    )
    await flow.async_configure(
        step["flow_id"], {"follow_detailed_polling": True, "managed_readings": [selected.unique_id]}
    )
    await hass.async_block_till_done()
    assert hub_entry.options["managed_readings"] == {selected.unique_id: True}
    # A firmware change can temporarily remove a key. Its restored HA
    # entry is still the same unselected reading, even when now polled.
    unselected = registry_entry(entity_registry, "u15", COIL_KEYS[0])
    rows = hub.controller.units[15].readings
    assert rows is not None
    original = next(item for item in rows if item["key"] == COIL_KEYS[0])
    rows.remove(original)
    hub.controller.readings_changed()
    await wait_for(lambda: entity_id_of(entity_registry, "u15", COIL_KEYS[0]) is None)
    rows.append(original)
    hub.controller.readings_changed()
    await wait_for(lambda: entity_id_of(entity_registry, "u15", COIL_KEYS[0]) is not None)
    restored = registry_entry(entity_registry, "u15", COIL_KEYS[0])
    assert restored.entity_id == unselected.entity_id
    assert restored.unique_id == unselected.unique_id
    # Temporary reach loss or an unchanged schedule cannot stop history.
    hub.controller.set_reach(14, "unreachable")
    await set_group(hass, hub, hub_entry, group, True)
    assert registry_entry(entity_registry, "u14", COIL_KEYS[0]).disabled_by is None
    hub.controller.set_reach(14, "reachable")
    await set_group(hass, hub, hub_entry, group, False)
    assert (
        registry_entry(entity_registry, "u14", COIL_KEYS[0]).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert registry_entry(entity_registry, "u15", COIL_KEYS[0]).disabled_by is None
    await set_group(hass, hub, hub_entry, group, True)

    step = await flow.async_init(hub_entry.entry_id)
    assert step["data_schema"] is not None
    assert step["data_schema"]({})["managed_readings"] == [selected.unique_id]
    await flow.async_configure(step["flow_id"], {"follow_detailed_polling": False})
    await hass.async_block_till_done()
    await set_group(hass, hub, hub_entry, group, False)
    assert registry_entry(entity_registry, "u14", COIL_KEYS[0]).disabled_by is None
    assert not hub_entry.options["managed_readings"]


async def test_follow_polling_new_normal_reading(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A normal diagnostic first registered with its group off still follows later."""
    hass.config_entries.async_update_entry(
        hub_entry, options={"follow_detailed_polling": True, "managed_readings": {}}
    )
    group = [r for r in hub.controller.units[51].readings or [] if r["key"] == "lev1"]
    group[0]["poll_controlled"] = True
    await setup_entry(hass, hub_entry, PLATFORMS)
    lev = registry_entry(entity_registry, "u51", "lev1")
    assert lev.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    await set_group(hass, hub, hub_entry, group, True)
    assert registry_entry(entity_registry, "u51", "lev1").disabled_by is None
    await set_group(hass, hub, hub_entry, group, False)
    assert (
        registry_entry(entity_registry, "u51", "lev1").disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )


async def test_follow_polling_identity_and_preference(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Only known identities and a confirmed schedule can change the registry."""
    group = add_coils(hub)
    controller = hub.controller
    controller.units[15].equipment_id = 0
    for item in group:
        item["polled"] = True
    for addr in (14, 15, 16):
        controller.set_reading(addr, COIL_KEYS[0], "20")
    hass.config_entries.async_update_entry(
        hub_entry, options={"follow_detailed_polling": True, "managed_readings": {}}
    )
    await setup_entry(hass, hub_entry, PLATFORMS)
    first = registry_entry(entity_registry, "u14", COIL_KEYS[0])
    third = registry_entry(entity_registry, "u16", COIL_KEYS[0])
    outside = entity_registry.async_get_or_create(Platform.SENSOR, "example", "test")
    entity_registry.async_update_entity(
        outside.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hub_entry.options["managed_readings"] == {first.unique_id: True, third.unique_id: True}

    # A malformed field cannot stand in for a confirmed transition to false.
    group[0].pop("polled")
    controller.readings_changed()
    await wait_for(lambda: hub_entry.runtime_data.data.common.crev == controller.crev)
    assert registry_entry(entity_registry, "u14", COIL_KEYS[0]).disabled_by is None
    assert first.unique_id not in hub_entry.options["managed_readings"]
    await set_group(hass, hub, hub_entry, group, False)
    assert registry_entry(entity_registry, "a15", COIL_KEYS[0]).disabled_by is None
    assert registry_entry(entity_registry, "u14", COIL_KEYS[0]).disabled_by is None
    assert (
        registry_entry(entity_registry, "u16", COIL_KEYS[0]).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )

    # A new unit at the same address cannot inherit the previous unit's enrollment.
    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    controller.units[16].equipment_id = 116
    hass.config_entries.async_update_entry(hub_entry, pref_disable_new_entities=True)
    for item in group:
        item["polled"] = True
    controller.readings_changed()
    assert await hass.config_entries.async_setup(hub_entry.entry_id)
    await hass.async_block_till_done()
    replacement = registry_entry(entity_registry, "u116", COIL_KEYS[0])
    assert replacement.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert not hub_entry.options["managed_readings"]
    await set_group(hass, hub, hub_entry, group, False)
    await set_group(hass, hub, hub_entry, group, True)
    assert (
        registry_entry(entity_registry, "u116", COIL_KEYS[0]).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )


async def test_conditional_coils_wait_for_support(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A five-zone group adds only the fields each unit can actually report."""
    group = add_coils(hub)
    controller = hub.controller
    await setup_entry(hass, hub_entry, PLATFORMS)

    def coils() -> list[er.RegistryEntry]:
        return [
            reg
            for addr in COIL_UNITS
            for key in (*COIL_KEYS, OPTIONAL_COIL)
            if (entity := entity_id_of(entity_registry, f"u{addr}", key))
            and (reg := entity_registry.async_get(entity))
        ]

    assert not coils()
    # A one-off read while the group is off does not discover an entity.
    controller.set_reading(14, OPTIONAL_COIL, "15.5")
    await wait_for(lambda: hub_entry.runtime_data.data.state.reading(14, OPTIONAL_COIL) is not None)
    await hass.async_block_till_done()
    assert not coils()
    await report(hub, hub_entry, 14, OPTIONAL_COIL, freshness="stale")
    await set_group(hass, hub, hub_entry, group, True)
    assert not coils()
    for addr in COIL_UNITS:
        controller.set_reading(addr, OPTIONAL_COIL, "")
        for key in COIL_KEYS:
            controller.set_reading(addr, key, "0")
    await report(hub, hub_entry, 14, OPTIONAL_COIL, value="12", validity="suspect")
    await report(hub, hub_entry, 15, OPTIONAL_COIL, value="unavailable")
    await report(hub, hub_entry, 16, OPTIONAL_COIL, value="14", freshness="unknown")
    await hass.async_block_till_done()
    assert len(coils()) == 15
    assert all(reg.disabled_by is None and is_described(reg) for reg in coils())
    assert all(state_of(hass, reg.entity_id) == "0.0" for reg in coils())
    assert all(
        entity_id_of(entity_registry, f"u{addr}", OPTIONAL_COIL) is None for addr in COIL_UNITS
    )
    # On recovery, the first usable observation can arrive just before reachability.
    controller.set_reach(17, "unreachable")
    await wait_for(lambda: not hub_entry.runtime_data.data.state.unit_available(17))
    await report(hub, hub_entry, 17, OPTIONAL_COIL, value="23.5", status="ok")
    await hass.async_block_till_done()
    assert len(coils()) == 15
    unit = controller.units[17]
    unit.reach = "reachable"
    controller.publish(controller.msg_unit(unit))
    await wait_for(lambda: len(coils()) == 16)
    extra = registry_entry(entity_registry, "u17", OPTIONAL_COIL)
    assert state_of(hass, extra.entity_id) == "23.5"
    entity_registry.async_update_entity(extra.entity_id, name="Guest coil")

    # A pause or stop, an aged sample and a restart preserve existing choices.
    ids = {reg.entity_id for reg in coils()}
    await set_group(hass, hub, hub_entry, group, False)
    controller.units[17].obs.pop(OPTIONAL_COIL)
    assert await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert {reg.entity_id for reg in coils()} == ids
    assert all(reg.disabled_by is None for reg in coils())
    assert registry_entry(entity_registry, "u17", OPTIONAL_COIL).name == "Guest coil"
    assert state_of(hass, extra.entity_id) == STATE_UNKNOWN


@pytest.mark.parametrize("disable_new", [False, True])
async def test_conditional_upgrade_preserves_user_choices(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    disable_new: bool,
) -> None:
    """A previously disabled entity needs trustworthy support before promotion."""
    controller = hub.controller
    hass.config_entries.async_update_entry(hub_entry, pref_disable_new_entities=disable_new)
    await setup_entry(hass, hub_entry, PLATFORMS)
    low = registry_entry(entity_registry, "u51", "pressure_low")
    entity_registry.async_update_entity(low.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    lev = registry_entry(entity_registry, "u51", "lev1")
    group = [
        item
        for item in controller.units[51].readings or []
        if item["key"] in ("lev1", "pressure_low")
    ]
    for item in group:
        item["presentation"] = "conditional"
    await set_group(hass, hub, hub_entry, group, True)
    assert (
        registry_entry(entity_registry, "u51", "lev1").disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    controller.set_reading(51, "pressure_low", "500")
    controller.set_reading(51, "lev1", "17")
    await wait_for(lambda: hub_entry.runtime_data.data.state.reading(51, "lev1") is not None)
    await hass.async_block_till_done()
    assert (
        registry_entry(entity_registry, "u51", "pressure_low").disabled_by
        is er.RegistryEntryDisabler.USER
    )
    promoted = registry_entry(entity_registry, "u51", "lev1")
    assert promoted.entity_id == lev.entity_id
    if disable_new:
        assert promoted.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    else:
        assert promoted.disabled_by is None
        assert state_of(hass, lev.entity_id) == "17.0"


async def test_service_only_and_conditional_kinds(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Installer fields retain manual access. Empty or invalid words do not prove support."""
    controller = hub.controller
    for item in controller.units[51].readings or []:
        if item["key"] in ("oil_recovery", "op_stage"):
            item.update(presentation="conditional", polled=True)
            controller.set_reading(
                51, item["key"], "maybe" if item["key"] == "oil_recovery" else " "
            )
        if item["key"] in ("supply_voltage", "lev1"):
            item.update(presentation="service_only", polled=True)
            controller.set_reading(51, item["key"], "22")
    await setup_entry(hass, hub_entry, PLATFORMS)
    voltage = registry_entry(entity_registry, "u51", "supply_voltage")
    assert voltage.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert entity_id_of(entity_registry, "u51", "oil_recovery", Platform.BINARY_SENSOR) is None
    assert entity_id_of(entity_registry, "u51", "op_stage") is None
    entity_registry.async_update_entity(voltage.entity_id, disabled_by=None)
    controller.set_reading(51, "oil_recovery", "off")
    controller.set_reading(51, "op_stage", "normal")
    await wait_for(lambda: entity_id_of(entity_registry, "u51", "op_stage") is not None)
    assert await hass.config_entries.async_reload(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert state_of(hass, voltage.entity_id) == "22.0"
    oil = registry_entry(entity_registry, "u51", "oil_recovery", Platform.BINARY_SENSOR)
    assert state_of(hass, oil.entity_id) == STATE_OFF
    assert (
        registry_entry(entity_registry, "u51", "lev1").disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )


async def test_label_refresh_preserves_identity(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Learn a unit's series after discovery, without renaming a sibling or a user alias."""
    controller = hub.controller
    for addr in (1, 2):
        controller.set_reading_name(addr, "pipe_temp", "Gas pipe temperature")
    for addr in (51, 52):
        controller.add_described(
            addr,
            "compressor_temp",
            True,
            {
                "name": "Compressor temperature",
                "kind": "number",
                "quantity": "temperature",
                "unit": "°C",
            },
        )
    await setup_entry(hass, hub_entry, PLATFORMS)
    coordinator = hub_entry.runtime_data
    for addr in (1, 2):
        pipe = registry_entry(entity_registry, f"u{addr}", "pipe_temp")
        assert attributes_of(hass, pipe.entity_id)["friendly_name"] == (
            f"Living room unit {addr} Gas pipe temperature"
        )
    first = registry_entry(entity_registry, "u51", "compressor_temp")
    second = registry_entry(entity_registry, "u52", "compressor_temp")
    disabled = registry_entry(entity_registry, "u51", "lev1")
    entity_registry.async_update_entity(second.entity_id, name="My thermometer")
    await hass.async_block_till_done()
    controller.units[51].name = "Back yard"
    controller.set_reading_name(51, "compressor_temp", "Compressor surface temperature")
    controller.set_reading_name(52, "compressor_temp", "Discharge temperature")
    controller.set_reading_name(51, "lev1", "Valve command, slot 1")
    await wait_for(lambda: coordinator.data.common.crev == controller.crev)
    await hass.async_block_till_done()
    for original, label in (
        (first, "Compressor surface temperature"),
        (second, "Discharge temperature"),
        (disabled, "Valve command, slot 1"),
    ):
        updated = entity_registry.async_get(original.entity_id)
        assert updated
        assert updated.id == original.id
        assert updated.unique_id == original.unique_id
        assert updated.device_id == original.device_id
        assert updated.disabled_by == original.disabled_by
        assert updated.original_name == label
    assert attributes_of(hass, first.entity_id)["friendly_name"] == (
        "Back yard Compressor surface temperature"
    )
    assert registry_entry(entity_registry, "u52", "compressor_temp").name == "My thermometer"
    assert hub_entry.runtime_data is coordinator


async def test_lists_change_without_a_reload(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A key that joins a unit gets its entity, and a key that leaves loses
    it and its registry entry, while the entry stays loaded."""
    await setup_entry(hass, hub_entry, PLATFORMS)
    coordinator = hub_entry.runtime_data
    gas = {"name": "Gas pipe temperature", "kind": "number", "unit": "°C",
           "quantity": "temperature"}  # fmt: skip
    await mock_hook(hub, "reading/add", {"unit": 4, "key": "gas_pipe_temp", "description": gas})
    await mock_hook(hub, "obs", {"unit": 4, "key": "gas_pipe_temp", "value": "9.5"})
    await wait_for(lambda: entity_id_of(entity_registry, "u4", "gas_pipe_temp") is not None)
    gas_entity = entity_id_of(entity_registry, "u4", "gas_pipe_temp")
    await wait_for(lambda: state_of(hass, gas_entity) == "9.5")
    # A unit with no list gains one; a kind the integration does not know is text.
    gauge = {"name": "Odd gauge", "kind": "gauge", "unit": "", "quantity": "dial"}
    await mock_hook(hub, "reading/add", {"unit": 6, "key": "odd", "description": gauge})
    await mock_hook(hub, "obs", {"unit": 6, "key": "odd", "value": "3 of 5"})
    await wait_for(lambda: entity_id_of(entity_registry, "u6", "odd") is not None)
    await wait_for(lambda: state_of(hass, entity_id_of(entity_registry, "u6", "odd")) == "3 of 5")

    await mock_hook(hub, "reading/remove", {"unit": 4, "key": "gas_pipe_temp"})
    await wait_for(lambda: entity_id_of(entity_registry, "u4", "gas_pipe_temp") is None)
    assert hass.states.get(gas_entity or "") is None
    assert hub_entry.runtime_data is coordinator
    assert hub_entry.state is ConfigEntryState.LOADED

    # A key that comes back gets its entity again.
    await mock_hook(hub, "reading/add", {"unit": 4, "key": "gas_pipe_temp", "description": gas})
    await wait_for(lambda: entity_id_of(entity_registry, "u4", "gas_pipe_temp") is not None)

    # A key whose kind changes moves to the other platform (a firmware bug:
    # rule 4 keeps a key's meaning).
    described = hub.controller.descriptions
    assert described is not None
    next(d for d in described if d["key"] == "op_stage")["kind"] = "onoff"
    hub.controller.readings_changed()
    await wait_for(
        lambda: entity_id_of(entity_registry, "u51", "op_stage", Platform.BINARY_SENSOR) is not None
    )
    assert entity_id_of(entity_registry, "u51", "op_stage") is None


async def test_stale_entities_go_at_setup(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A key that left while Home Assistant was not attached loses its
    entity at the next setup; one polled meanwhile is enabled then."""
    await setup_entry(hass, hub_entry, PLATFORMS)
    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    await hass.async_block_till_done()
    await mock_hook(hub, "reading/remove", {"unit": 52, "key": "defrost"})
    await mock_hook(hub, "reading/polled", {"unit": 52, "key": "lev1", "polled": True})
    assert await hass.config_entries.async_setup(hub_entry.entry_id)
    await hass.async_block_till_done()
    assert entity_id_of(entity_registry, "u52", "defrost", Platform.BINARY_SENSOR) is None
    assert entity_id_of(entity_registry, "u51", "defrost", Platform.BINARY_SENSOR) is not None
    lev1 = registry_entry(entity_registry, "u52", "lev1")
    assert lev1.disabled_by is None
    assert state_of(hass, lev1.entity_id) == STATE_UNKNOWN


async def test_a_controller_without_descriptions(
    hass: HomeAssistant, single_entry: MockConfigEntry, entity_registry: er.EntityRegistry
) -> None:
    """The one-unit fixture sends no `readings`: only the named entities."""
    await setup_entry(hass, single_entry, PLATFORMS)
    entries = er.async_entries_for_config_entry(entity_registry, single_entry.entry_id)
    assert entries
    assert not [e for e in entries if is_described(e)]


def shown(hass: HomeAssistant, entity_registry: er.EntityRegistry, entity_id: str | None) -> str:
    """The state as the frontend formats it: with the display precision the
    registry hands the frontend (``dp`` of ``list_for_display``), else the
    state text as it is. It must agree with Home Assistant's own rounding
    (``states(..., rounded=True)``, the LLM API)."""
    assert entity_id is not None
    entry = entity_registry.async_get(entity_id)
    state = hass.states.get(entity_id)
    assert entry is not None
    assert state is not None
    assert entry.display_json_repr is not None
    display = json.loads(entry.display_json_repr)
    text = state.state if "dp" not in display else f"{float(state.state):.{display['dp']}f}"
    assert text == async_rounded_state(hass, entity_id, state)
    return text


async def test_display_precision_in_us_units(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Every number reading shows a sensible number of decimals after Home
    Assistant converts it to °F or psi. The state itself holds the
    unrounded converted value (33.08, 104.427...): Home Assistant never
    rounds a state, and the precision applies where the state is shown."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_entry(hass, hub_entry, PLATFORMS)
    for key in ("supply_voltage", "lev1", "comp_duty"):
        await mock_hook(hub, "reading/polled", {"unit": 51, "key": key, "polled": True})
    values = {
        (51, "ambient_temp"): "0.6",  # the named outdoor temperature
        (2, "intake_temp"): "21.3",  # the named room temperature
        (2, "pipe_temp"): "1.9",
        (51, "superheat"): "18.5",
        (51, "pressure_high"): "0.72",
        (51, "comp_current"): "7.42",
        (51, "supply_voltage"): "231.4",
        (51, "fan_hz"): "38.4",
        (51, "valve_open"): "35.5",
        (51, "lev1"): "480",
        (51, "fan_step"): "6",
        (51, "comp_hours"): "10342.25",
        (51, "comp_duty"): "41.25",
    }
    for (unit, key), value in values.items():
        await mock_hook(hub, "obs", {"unit": unit, "key": key, "value": value})
    lev1 = entity_id_of(entity_registry, "u51", "lev1")
    await wait_for(lambda: hass.states.get(lev1 or "") is not None)
    duty = entity_id_of(entity_registry, "u51", "comp_duty")
    await wait_for(lambda: state_of(hass, duty) == "41.25")
    await wait_for(lambda: state_of(hass, lev1) == "480.0")

    expected = {
        ("u51", "ambient_temp"): ("33.08", "33.1", "°F"),
        ("u2", "intake_temp"): ("70.34", "70.3", "°F"),
        ("u2", "pipe_temp"): ("35.42", "35.4", "°F"),
        ("u51", "superheat"): ("18.5", "18.5", "K"),
        ("u51", "pressure_high"): ("104.427175606044", "104", "psi"),
        ("u51", "comp_current"): ("7.42", "7.4", "A"),
        ("u51", "supply_voltage"): ("231.4", "231", "V"),
        ("u51", "fan_hz"): ("38.4", "38", "Hz"),
        ("u51", "valve_open"): ("35.5", "36", "%"),
        ("u51", "lev1"): ("480.0", "480", None),
        ("u51", "fan_step"): ("6.0", "6", None),
        # number, and a quantity word the integration does not know: as received
        ("u51", "comp_hours"): ("10342.25", "10342.25", "h"),
        ("u51", "comp_duty"): ("41.25", "41.25", "%"),
    }
    for (unit_key, key), (state, text, shown_unit) in expected.items():
        entity_id = entity_id_of(entity_registry, unit_key, key)
        assert state_of(hass, entity_id) == state, key
        assert shown(hass, entity_registry, entity_id) == text, key
        assert attributes_of(hass, entity_id).get("unit_of_measurement") == shown_unit, key


def reading(
    quantity: Quantity, unit: str, kind: ReadingKind = ReadingKind.NUMBER
) -> DescribedReading:
    return DescribedReading(
        ReadingDescription("k", "K", kind, unit, quantity, quantity.value), polled=True
    )


@pytest.mark.parametrize(
    ("quantity", "unit", "expected"),
    [
        (Quantity.TEMPERATURE, "", (SensorDeviceClass.TEMPERATURE, "°C", True, 1, 1)),
        (Quantity.ROOM_TEMPERATURE, "°F", (SensorDeviceClass.TEMPERATURE, "°F", True, 1, 1)),
        (Quantity.TEMPERATURE, "deg", (None, "deg", True, 1, 1)),
        (Quantity.TEMPERATURE_DELTA, "K", (SensorDeviceClass.TEMPERATURE_DELTA, "K", True, 1, 1)),
        (Quantity.FREQUENCY, "Hz", (SensorDeviceClass.FREQUENCY, "Hz", True, 0, 1)),
        (Quantity.VOLTAGE, "V", (SensorDeviceClass.VOLTAGE, "V", True, 0, 1)),
        (Quantity.CURRENT, "", (SensorDeviceClass.CURRENT, "A", True, 1, 1)),
        (Quantity.PRESSURE, "MPa", (SensorDeviceClass.PRESSURE, "kPa", True, 0, 1000)),
        (Quantity.PRESSURE, "bar", (SensorDeviceClass.PRESSURE, "bar", True, 2, 1)),
        (Quantity.PRESSURE, "psi", (SensorDeviceClass.PRESSURE, "psi", True, 0, 1)),
        (Quantity.PRESSURE, "Pa", (SensorDeviceClass.PRESSURE, "Pa", True, 0, 1)),
        (Quantity.PRESSURE, "inHg", (SensorDeviceClass.PRESSURE, "inHg", True, 2, 1)),
        (Quantity.PRESSURE, "Torr", (None, "Torr", True, 0, 1)),
        (Quantity.PRESSURE, "", (None, None, True, 0, 1)),
        (Quantity.PERCENT, "", (None, "%", True, 0, 1)),
        (Quantity.PULSE, "", (None, None, False, 0, 1)),
        (Quantity.STEP, "step", (None, "step", False, 0, 1)),
        (Quantity.NUMBER, "h", (None, "h", False, None, 1)),
        (Quantity.NUMBER, "", (None, None, False, None, 1)),
    ],
)
def test_quantity_to_metadata(
    quantity: Quantity,
    unit: str,
    expected: tuple[SensorDeviceClass | None, str | None, bool, int | None, int],
) -> None:
    """As the firmware's MQTT discovery maps them; pressure in MPa as kPa."""
    meta = sensor_meta(reading(quantity, unit))
    device_class, shown_unit, measurement, precision, scale = expected
    assert meta.device_class == device_class
    assert meta.unit == shown_unit
    assert (meta.state_class is SensorStateClass.MEASUREMENT) is measurement
    assert meta.precision == precision
    assert meta.scale == Decimal(scale)
