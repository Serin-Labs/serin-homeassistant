"""Binary sensors: a unit's on/off readings and the Common API's issues."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, override

from aioserin import CondMessage, IssueDef, ObsMessage, ReadingKey, Unit
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import CONTROLLER, SerinConfigEntry, SerinCoordinator, unit_subject
from .entity import SerinEntity, SerinReadingEntity, SerinUnitEntity
from .readings import current_reading

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SerinReadingBinaryDescription(BinarySensorEntityDescription):
    """A reading shown as on or off."""

    is_on_fn: Callable[[ObsMessage], bool | None]


READINGS: tuple[SerinReadingBinaryDescription, ...] = (
    SerinReadingBinaryDescription(
        key=ReadingKey.OPERATION_ON,
        translation_key="running",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_registry_enabled_default=False,
        is_on_fn=lambda reading: reading.is_on,
    ),
    SerinReadingBinaryDescription(
        key=ReadingKey.FILTER_SIGN,
        translation_key="filter",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda reading: reading.is_on,
    ),
    SerinReadingBinaryDescription(
        # The unit reports a fault now; "" is none (contract S13).
        key=ReadingKey.FAULT,
        translation_key="fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda reading: None if reading.word is None else reading.word != "",
    ),
)

#: The Common API's issues on a unit (contract 11.1).
UNIT_ISSUES: tuple[BinarySensorEntityDescription, ...] = (
    BinarySensorEntityDescription(
        key=IssueDef.UNIT_UNREACHABLE,
        translation_key="unit_unreachable",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key=IssueDef.UNIT_FAULT_RECORDED,
        translation_key="unit_fault_recorded",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

CONTROLLER_ISSUES = tuple(
    BinarySensorEntityDescription(
        key=definition,
        translation_key=definition.value,
        device_class=None
        if definition is IssueDef.GROUP_MAP_CHANGED
        else BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    for definition in (
        IssueDef.BUS_DOWN,
        IssueDef.BUS_DEGRADED,
        IssueDef.STATE_PERSIST_FAILED,
        IssueDef.CTL_ADDR_OCCUPIED,
        IssueDef.GROUP_MAP_CHANGED,
    )
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """The controller's issues, each unit's issues, a binary sensor for each
    named on/off reading a unit sends, and one for each described ``onoff``
    reading (7.7)."""
    coordinator = entry.runtime_data
    data = coordinator.data
    registry = er.async_get(hass)
    entities: list[BinarySensorEntity] = []
    for description in CONTROLLER_ISSUES:
        if description.key in data.common.controller_issue_defs:
            entities.append(SerinIssue(coordinator, None, description))
        elif stale := registry.async_get_entity_id(
            Platform.BINARY_SENSOR, DOMAIN, f"{coordinator.device_id}_{description.key}"
        ):
            # A firmware change can withdraw an issue without removing
            # the controller device. A leftover entry would never update.
            registry.async_remove(stale)
    for addr in data.topology.units:
        unit = data.common.units[addr]
        entities.extend(SerinIssue(coordinator, unit, d) for d in UNIT_ISSUES)
    async_add_entities(entities)

    added: set[tuple[int, str]] = set()

    @callback
    def add_new() -> None:
        new: list[BinarySensorEntity] = []
        data = coordinator.data
        for addr in data.topology.units:
            if not data.state.same_equipment(data.common, addr):
                continue
            readings = data.state.readings.get(addr, {})
            for description in READINGS:
                if description.key in readings and (addr, description.key) not in added:
                    added.add((addr, description.key))
                    new.append(
                        SerinReadingBinary(coordinator, data.common.units[addr], description)
                    )
        for wanted in coordinator.described.values():
            if wanted.platform is Platform.BINARY_SENSOR and coordinator.claim_described(wanted):
                unit = data.common.units[wanted.addr]
                new.append(SerinDescribedBinary(coordinator, unit, wanted.reading))
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_entity_adder(add_new))


class SerinReadingBinary(SerinUnitEntity, BinarySensorEntity):
    """One on/off reading of one unit."""

    entity_description: SerinReadingBinaryDescription

    def __init__(
        self,
        coordinator: SerinCoordinator,
        unit: Unit,
        description: SerinReadingBinaryDescription,
    ) -> None:
        super().__init__(coordinator, unit, description.key)
        if (
            description.key == ReadingKey.OPERATION_ON
            and unit.addr in coordinator.data.power_reports
        ):
            description = replace(
                description,
                translation_key="power_report",
                device_class=BinarySensorDeviceClass.POWER,
                entity_category=EntityCategory.DIAGNOSTIC,
            )
        self.entity_description = description

    @property
    @override
    def is_on(self) -> bool | None:
        reading = current_reading(
            self.coordinator.data.state.reading(self.addr, self.entity_description.key)
        )
        return self.entity_description.is_on_fn(reading) if reading is not None else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key != ReadingKey.FAULT:
            return None
        reading = current_reading(self.coordinator.data.state.reading(self.addr, ReadingKey.FAULT))
        return {"fault_code": reading.value if reading is not None and reading.value else None}


class SerinDescribedBinary(SerinReadingEntity, BinarySensorEntity):
    """One described ``onoff`` reading of one unit (7.7), compared without
    case (S13); unknown with no value yet."""

    @property
    @override
    def device_class(self) -> BinarySensorDeviceClass | None:
        """The unit can declare activity independently of its English label (7.7)."""
        item = self.coordinator.described.get((self.addr, self.key))
        if item is not None and item.reading.role == "running":
            return BinarySensorDeviceClass.RUNNING
        return None

    @property
    @override
    def is_on(self) -> bool | None:
        reading = self._reading
        return reading.is_on if reading is not None else None


class SerinIssue(SerinEntity, BinarySensorEntity):
    """One issue of the Common API: on while present. It follows only the
    controller's availability, so a fault stays visible while its unit is
    unreachable (contract 11.1)."""

    def __init__(
        self,
        coordinator: SerinCoordinator,
        unit: Unit | None,
        description: BinarySensorEntityDescription,
    ) -> None:
        topology = coordinator.data.topology
        if unit is None:
            super().__init__(coordinator, CONTROLLER, description.key)
            self.subject_addr = 0
            identifier = topology.controller
        else:
            unique_id = f"{topology.unit_keys[unit.addr]}_{description.key}"
            super().__init__(
                coordinator, unit_subject(unit.addr), unique_id, equipment_id=unit.equipment_id
            )
            self.subject_addr = unit.addr
            identifier = topology.units[unit.addr]
        self._attr_device_info = self._device_info(identifier)
        self.entity_description = description

    def _issue(self) -> CondMessage | None:
        data = self.coordinator.data
        definition = self.entity_description.key
        if self.subject_addr == 0:
            return data.state.issue(definition, 0)
        return data.state.unit_issue(data.common, definition, self.subject_addr)

    @property
    @override
    def is_on(self) -> bool | None:
        issue = self._issue()
        # Only the current declaration and replay together make a
        # missing optional controller issue mean Off (11.1).
        if (
            self.subject_addr == 0
            and self.entity_description.key != IssueDef.BUS_DOWN
            and not self.coordinator.controller_issues_current
        ):
            return None
        if issue is not None and issue.state not in ("present", "cleared"):
            return None
        return issue is not None and issue.present

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.key != IssueDef.UNIT_FAULT_RECORDED:
            return None
        issue = self._issue()
        # The code is absent once the controller no longer holds the evidence (S22).
        code = issue.fault_code if issue is not None and issue.present else None
        return {"fault_code": code}
