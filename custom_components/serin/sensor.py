"""Sensors of the readings a unit sends: the named readings (contract
section 8) and the described ones that are not on or off (7.7). And the
controller's own: its firmware version and its health (6.1)."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import override

from aioserin import (
    ControllerHealth,
    DescribedReading,
    ObsMessage,
    ReadingKey,
    ReadingKind,
    ResetReason,
    Unit,
    last_start,
)
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    Platform,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinControllerEntity, SerinHealthEntity, SerinReadingEntity, SerinUnitEntity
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


@dataclass(frozen=True, kw_only=True)
class SerinHealthSensorDescription(SensorEntityDescription):
    """One member of the controller's health (contract 6.1)."""

    present_fn: Callable[[ControllerHealth], bool]
    value_fn: Callable[[ControllerHealth], int | str | None]


def _restart_reason(health: ControllerHealth) -> str | None:
    """The controller's word. Unknown for ``unknown`` and for a word this
    integration has no text for (contract 6.1)."""
    reason = health.reset_reason
    return None if reason is None or reason is ResetReason.UNKNOWN else reason.value


HEALTH_SENSORS: tuple[SerinHealthSensorDescription, ...] = (
    SerinHealthSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        present_fn=lambda health: health.has_wifi_signal,
        value_fn=lambda health: health.wifi_rssi_dbm,
    ),
    SerinHealthSensorDescription(
        key="restart_reason",
        translation_key="restart_reason",
        device_class=SensorDeviceClass.ENUM,
        options=[reason.value for reason in ResetReason if reason is not ResetReason.UNKNOWN],
        present_fn=lambda health: health.reset_reason is not None,
        value_fn=_restart_reason,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """A sensor for each named reading a unit sends; one that a unit starts to
    send later gets its sensor then. A sensor for each described reading that
    is not on or off, from the static read's lists (7.7). A sensor for each
    member of the controller's health that the controller sends (6.1)."""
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

    health = coordinator.health

    @callback
    def add_health() -> bool:
        """Make the health sensors from the first answer. ``False`` while no
        read has succeeded; an answer of ``None`` means no health route."""
        if not health.last_update_success:
            return False
        if (answer := health.data) is not None:
            sensors: list[SensorEntity] = [
                SerinHealthSensor(coordinator, description)
                for description in HEALTH_SENSORS
                if description.present_fn(answer)
            ]
            if answer.uptime_s is not None:
                sensors.append(SerinLastRestart(coordinator))
            async_add_entities(sensors)
        return True

    if not add_health():
        # The read at setup failed. This listener keeps the health read once
        # a minute until an answer says which sensors the controller has.
        waiting: list[CALLBACK_TYPE] = []

        @callback
        def stop_waiting() -> None:
            while waiting:
                waiting.pop()()

        @callback
        def first_answer() -> None:
            if add_health():
                stop_waiting()

        waiting.append(health.async_add_listener(first_answer))
        entry.async_on_unload(stop_waiting)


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


class SerinHealthSensor(SerinHealthEntity, SensorEntity):
    """One member of the controller's health (contract 6.1)."""

    entity_description: SerinHealthSensorDescription

    def __init__(
        self, coordinator: SerinCoordinator, description: SerinHealthSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    @override
    def native_value(self) -> int | str | None:
        health = self.coordinator.data
        return self.entity_description.value_fn(health) if health is not None else None


class SerinLastRestart(SerinHealthEntity, RestoreSensor):
    """When the controller last started: the time an answer arrived minus its
    uptime. Worked out once for each start and kept, also over a restart of
    Home Assistant, so the state changes only when the controller starts
    again: not at every read, and not as the controller's uptime counter and
    Home Assistant's clock drift apart (contract 6.1, ``last_start``)."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "last_restart"

    def __init__(self, coordinator: SerinCoordinator) -> None:
        super().__init__(coordinator, "last_restart")
        self._started: datetime | None = None
        self._uptime_s: int | None = None

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, datetime):
            self._started = last.native_value
        self._work_out()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        self._work_out()
        super()._handle_coordinator_update()

    def _work_out(self) -> None:
        coordinator = self.coordinator
        health, received = coordinator.data, coordinator.received
        if (
            not coordinator.last_update_success
            or health is None
            or health.uptime_s is None
            or received is None
        ):
            return  # a failed read holds the answer before it; the value stays
        self._started = last_start(
            received.replace(microsecond=0),
            health.uptime_s,
            kept=self._started,
            kept_uptime_s=self._uptime_s,
        )
        self._uptime_s = health.uptime_s

    @property
    @override
    def native_value(self) -> datetime | None:
        return self._started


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
