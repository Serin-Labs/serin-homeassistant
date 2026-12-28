"""Sensors of the readings a unit sends: the named readings (contract
section 8) and the described ones that are not on or off (7.7)."""

from dataclasses import dataclass
from typing import override

from aioserin import DescribedReading, ObsMessage, ReadingKey, ReadingKind, Unit
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    Platform,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinControllerEntity, SerinReadingEntity, SerinUnitEntity
from .readings import current_reading, sensor_meta

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SerinSensorEntityDescription(SensorEntityDescription):
    """A reading shown as a number."""


SENSORS: tuple[SerinSensorEntityDescription, ...] = (
    SerinSensorEntityDescription(
        key=ReadingKey.INTAKE_TEMP,
        translation_key="room_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        # One decimal also after conversion: °F otherwise shows two.
        suggested_display_precision=1,
    ),
    SerinSensorEntityDescription(
        key=ReadingKey.AMBIENT_TEMP,
        translation_key="outdoor_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
    ),
    SerinSensorEntityDescription(
        key=ReadingKey.COMPRESSOR_HZ,
        translation_key="compressor_frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SerinSensorEntityDescription(
        key=ReadingKey.POWER_W,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
    ),
    SerinSensorEntityDescription(
        key=ReadingKey.ENERGY_KWH,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """A sensor for each named reading a unit sends; one that a unit starts to
    send later gets its sensor then. A sensor for each described reading that
    is not on or off, from the static read's lists (7.7)."""
    coordinator = entry.runtime_data
    async_add_entities([SerinFirmwareVersion(coordinator)])
    added: set[tuple[int, str]] = set()

    @callback
    def add_new() -> None:
        new: list[SensorEntity] = []
        data = coordinator.data
        for addr, unit in data.common.units.items():
            if addr not in data.topology.units or not data.state.same_equipment(data.common, addr):
                continue
            readings = data.state.readings.get(addr, {})
            for description in SENSORS:
                if description.key in readings and (addr, description.key) not in added:
                    added.add((addr, description.key))
                    new.append(SerinSensor(coordinator, unit, description))
        for wanted in coordinator.described.values():
            if wanted.platform is Platform.SENSOR and coordinator.claim_described(wanted):
                unit = data.common.units[wanted.addr]
                new.append(SerinDescribedSensor(coordinator, unit, wanted.reading))
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_entity_adder(add_new))


class SerinFirmwareVersion(SerinControllerEntity, SensorEntity):
    """Installed firmware, independent of the last verified update check."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "firmware_version"

    def __init__(self, coordinator: SerinCoordinator) -> None:
        super().__init__(coordinator, "firmware_version")

    @property
    @override
    def native_value(self) -> str | None:
        return self.coordinator.data.firmware.fw_version


class SerinSensor(SerinUnitEntity, SensorEntity):
    """One numeric reading of one unit."""

    entity_description: SerinSensorEntityDescription

    def __init__(
        self,
        coordinator: SerinCoordinator,
        unit: Unit,
        description: SerinSensorEntityDescription,
    ) -> None:
        super().__init__(coordinator, unit, description.key)
        self.entity_description = description

    @property
    def _reading(self) -> ObsMessage | None:
        return current_reading(
            self.coordinator.data.state.reading(self.addr, self.entity_description.key)
        )

    @property
    def native_value(self) -> float | None:
        """The reading, or unknown when it is invalid (contract 8.2)."""
        reading = self._reading
        number = reading.number if reading is not None else None
        return float(number) if number is not None else None


class SerinDescribedSensor(SerinReadingEntity, SensorEntity):
    """One described reading of one unit (7.7): a number, or text for an
    ``enum`` or ``text`` reading and for a kind this integration does not
    know. The controller sends no precision, so it comes from the quantity."""

    def __init__(
        self, coordinator: SerinCoordinator, unit: Unit, reading: DescribedReading
    ) -> None:
        super().__init__(coordinator, unit, reading)
        self._kind = reading.description.kind
        if self._kind is ReadingKind.NUMBER:
            meta = sensor_meta(reading)
            self._scale = meta.scale
            self._attr_device_class = meta.device_class
            self._attr_native_unit_of_measurement = meta.unit
            self._attr_state_class = meta.state_class
            self._attr_suggested_display_precision = meta.precision

    @property
    @override
    def native_value(self) -> float | str | None:
        """The reading; unknown with no value yet or when invalid (7.7, 8.2)."""
        reading = self._reading
        if reading is None or (self._kind is ReadingKind.ENUM and not reading.value.strip()):
            return None
        if self._kind is not ReadingKind.NUMBER:
            return reading.value
        number = reading.number
        return float(number * self._scale) if number is not None else None
