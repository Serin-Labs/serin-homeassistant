"""Described readings (contract 7.7): which entities a controller's static
read asks for, and how a reading's quantity becomes Home Assistant metadata.

The controller describes its readings, so the integration holds no list of
them: one diagnostic entity for each described key of each unit, a binary
sensor for ``onoff`` and a sensor otherwise.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from aioserin import (
    READING_KEYS,
    DescribedReading,
    IssueDef,
    LiveState,
    ObsMessage,
    ObsStatus,
    Quantity,
    ReadingKind,
)
from homeassistant.components.sensor import (
    DEVICE_CLASS_UNITS,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    Platform,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfFrequency,
    UnitOfPressure,
    UnitOfTemperature,
)

if TYPE_CHECKING:
    from .coordinator import SerinData

#: Keys the integration has a named entity for, or that an issue entity uses
#: in its unique ID. A described key among them makes no entity (7.7 rule 2).
#: Every other sensor or binary sensor of a unit is taken for a described
#: reading's, and the coordinator removes it when no unit lists its key: a
#: new named entity of a unit on those platforms needs its key in this set.
NAMED_KEYS: Final = READING_KEYS | frozenset(d.value for d in IssueDef)

#: The pressure units a firmware may send that Home Assistant's pressure
#: class lacks, and the accepted unit and factor they are shown in (N12).
PRESSURE_SCALE: Final[dict[str, tuple[str, Decimal]]] = {
    "MPa": (UnitOfPressure.KPA, Decimal(1000)),
}


def current_reading(obs: ObsMessage | None) -> ObsMessage | None:
    """Use only valid, current observations. Restored values never enter the stream (9.7)."""
    return obs if obs is not None and obs.is_current and obs.status is ObsStatus.OK else None


@dataclass(frozen=True, slots=True)
class Described:
    """One entity a static read asks for: a described key of one unit."""

    addr: int
    reading: DescribedReading

    @property
    def key(self) -> str:
        return self.reading.key

    def supported(self, state: LiveState) -> bool:
        """Whether this unit has supplied usable evidence for a conditional field."""
        obs = current_reading(state.reading(self.addr, self.key))
        if obs is None or not state.unit_available(self.addr):
            return False
        match self.reading.description.kind:
            case ReadingKind.NUMBER:
                return obs.number is not None
            case ReadingKind.ONOFF:
                return obs.is_on is not None
            case _:
                return bool(obs.value.strip())

    @property
    def platform(self) -> Platform:
        """``onoff`` is a binary sensor; every other kind, also one this
        integration does not know, is a sensor (N11)."""
        if self.reading.description.kind is ReadingKind.ONOFF:
            return Platform.BINARY_SENSOR
        return Platform.SENSOR


def described_entities(data: SerinData) -> dict[tuple[int, str], Described]:
    """The described keys of every unit that has a device, skipping the keys
    with a named entity (7.7 rule 2)."""
    out: dict[tuple[int, str], Described] = {}
    for addr in data.topology.units:
        for reading in data.common.described(addr):
            if reading.key not in NAMED_KEYS:
                out[(addr, reading.key)] = Described(addr, reading)
    return out


@dataclass(frozen=True, slots=True)
class SensorMeta:
    """How a ``number`` reading is shown."""

    device_class: SensorDeviceClass | None = None
    unit: str | None = None
    state_class: SensorStateClass | None = None
    precision: int | None = None
    #: The factor from the value on the stream to the value shown.
    scale: Decimal = Decimal(1)


@dataclass(frozen=True, slots=True)
class _QuantityMeta:
    device_class: SensorDeviceClass | None
    #: The unit when the description gives none.
    default_unit: str | None
    measurement: bool
    precision: int | None


# As the firmware's own MQTT discovery: a temperature, temperature
# difference, frequency, voltage, current, pressure and percentage are
# measurements; a pulse count, a step and a plain number are not (a counter
# that may read lower is neither a measurement nor total_increasing).
QUANTITIES: Final[dict[Quantity, _QuantityMeta]] = {
    Quantity.ROOM_TEMPERATURE: _QuantityMeta(
        SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, True, 1
    ),
    Quantity.TEMPERATURE: _QuantityMeta(
        SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS, True, 1
    ),
    Quantity.TEMPERATURE_DELTA: _QuantityMeta(
        SensorDeviceClass.TEMPERATURE_DELTA, UnitOfTemperature.KELVIN, True, 1
    ),
    Quantity.FREQUENCY: _QuantityMeta(SensorDeviceClass.FREQUENCY, UnitOfFrequency.HERTZ, True, 0),
    Quantity.VOLTAGE: _QuantityMeta(
        SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT, True, 0
    ),
    Quantity.CURRENT: _QuantityMeta(
        SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE, True, 1
    ),
    Quantity.PRESSURE: _QuantityMeta(SensorDeviceClass.PRESSURE, None, True, None),
    Quantity.PERCENT: _QuantityMeta(None, PERCENTAGE, True, 0),
    Quantity.PULSE: _QuantityMeta(None, None, False, 0),
    Quantity.STEP: _QuantityMeta(None, None, False, 0),
}

#: Display precision of a pressure, by the unit it is shown in; 0 for any
#: other unit. Home Assistant adjusts it when it converts the value: from kPa
#: with 0 decimals, psi has 0 too, finer than the controller's 0.01 MPa.
PRESSURE_PRECISION: Final[dict[str, int]] = {
    UnitOfPressure.BAR: 2,
    UnitOfPressure.ATM: 2,
    UnitOfPressure.INHG: 2,
}


def sensor_meta(reading: DescribedReading) -> SensorMeta:
    """Device class, unit, state class and display precision of a ``number``
    reading, from its quantity and unit. A unit the device class does not
    accept leaves the entity without a device class (N12)."""
    description = reading.description
    meta = QUANTITIES.get(description.quantity)
    unit = description.unit or None
    if meta is None:
        # number, and a word this integration does not know: the given unit.
        return SensorMeta(unit=unit)
    unit = unit or meta.default_unit
    scale = Decimal(1)
    device_class = meta.device_class
    if device_class is SensorDeviceClass.PRESSURE and unit in PRESSURE_SCALE:
        unit, scale = PRESSURE_SCALE[unit]
    if device_class is not None and unit not in DEVICE_CLASS_UNITS.get(device_class, set()):
        device_class = None
    precision = meta.precision
    if description.quantity is Quantity.PRESSURE:
        precision = PRESSURE_PRECISION.get(unit or "", 0)
    return SensorMeta(
        device_class=device_class,
        unit=unit,
        state_class=SensorStateClass.MEASUREMENT if meta.measurement else None,
        precision=precision,
        scale=scale,
    )
