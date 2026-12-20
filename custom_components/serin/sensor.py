"""Sensors of the readings a unit sends (contract section 8)."""

from dataclasses import dataclass

from aioserin import ObsMessage, ReadingKey, Unit
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinUnitEntity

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
    """A sensor for each reading a unit sends; one that a unit starts to send
    later gets its sensor then."""
    coordinator = entry.runtime_data
    added: set[tuple[int, str]] = set()

    @callback
    def add_new() -> None:
        new: list[SerinSensor] = []
        data = coordinator.data
        for addr, unit in data.common.units.items():
            if addr not in data.topology.units:
                continue
            readings = data.state.readings.get(addr, {})
            for description in SENSORS:
                if description.key in readings and (addr, description.key) not in added:
                    added.add((addr, description.key))
                    new.append(SerinSensor(coordinator, unit, description))
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_entity_adder(add_new))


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
        return self.coordinator.data.state.reading(self.addr, self.entity_description.key)

    @property
    def native_value(self) -> float | None:
        """The reading, or unknown when it is invalid (contract 8.2)."""
        reading = self._reading
        number = reading.number if reading is not None else None
        return float(number) if number is not None else None
