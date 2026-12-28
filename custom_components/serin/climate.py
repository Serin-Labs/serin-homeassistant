"""One climate entity per zone."""

from decimal import ROUND_HALF_UP, Decimal
from typing import Any, override

from aioserin import CommandValue, Kind, ReadingKey, SerinValidationError, Zone, decimal_text
from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MODE_FOLLOW_TIMEOUT
from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinZoneEntity, serin_command

PARALLEL_UPDATES = 1

#: The Common API's mode words (contract 7.5) as Home Assistant's modes. The
#: controller's ``auto`` changes over between heating and cooling by itself.
HVAC_MODES = {
    "cool": HVACMode.COOL,
    "heat": HVACMode.HEAT,
    "dry": HVACMode.DRY,
    "fan": HVACMode.FAN_ONLY,
    "auto": HVACMode.HEAT_COOL,
}
#: The ``mode`` reading also says which way ``auto`` runs (section 8).
MODE_READINGS = {**HVAC_MODES, "auto_heat": HVACMode.HEAT_COOL, "auto_cool": HVACMode.HEAT_COOL}
MODE_WORDS = {mode: word for word, mode in HVAC_MODES.items()}
AUTO_WORDS = frozenset({"auto", "auto_heat", "auto_cool"})
ACTIONS = {action.value: action for action in HVACAction}

DEFAULT_MIN_TEMP = 16.0
DEFAULT_MAX_TEMP = 31.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """One climate entity per zone; a new zone sets the entry up again."""
    coordinator = entry.runtime_data
    async_add_entities(
        SerinClimate(coordinator, zone) for zone in coordinator.data.common.zones.values()
    )


def _on_grid(value: float, step: float) -> str:
    """A temperature as decimal text on the setpoint grid. Home Assistant
    converts a Fahrenheit value to Celsius, which rarely falls on the grid."""
    if step not in (0.5, 1.0):
        raise SerinValidationError("the zone has no usable setpoint step")
    grid = Decimal(str(step))
    steps = (Decimal(str(value)) / grid).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return format((steps * grid).normalize(), "f")


class SerinClimate(SerinZoneEntity, ClimateEntity):
    """A zone: what its shown unit says, and the commands the zone takes."""

    _attr_name = None
    _attr_translation_key = "zone"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: SerinCoordinator, zone: Zone) -> None:
        super().__init__(coordinator, zone)
        self._step = 0.5
        self._update_attrs()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        self._update_attrs()
        super()._handle_coordinator_update()

    def _word(self, key: str) -> str | None:
        reading = self.coordinator.data.state.zone_reading(self.zone_id, key)
        return reading.word if reading is not None else None

    def _number(self, key: str) -> float | None:
        reading = self.coordinator.data.state.zone_reading(self.zone_id, key)
        number = reading.number if reading is not None else None
        return float(number) if number is not None else None

    def _update_attrs(self) -> None:
        data = self.coordinator.data
        # A zone that went away sets the entry up again before this runs.
        constraints = data.common.zones[self.zone_id].constraints
        features = ClimateEntityFeature(0)

        modes: list[HVACMode] = []
        if (power := constraints.offered(Kind.POWER)) is not None and "off" in power.options:
            modes.append(HVACMode.OFF)
            features |= ClimateEntityFeature.TURN_OFF
            if "on" in power.options:
                features |= ClimateEntityFeature.TURN_ON
        if (mode := constraints.offered(Kind.MODE)) is not None:
            modes.extend(HVAC_MODES[word] for word in mode.options)
        self._attr_hvac_modes = modes

        mode_word = data.state.zone_mode(self.zone_id)
        power_reading = data.state.zone_reading(self.zone_id, ReadingKey.POWER)
        if power_reading is not None and power_reading.is_on is False:
            self._attr_hvac_mode = HVACMode.OFF
        else:
            self._attr_hvac_mode = MODE_READINGS.get(mode_word or "")

        self._attr_min_temp, self._attr_max_temp = DEFAULT_MIN_TEMP, DEFAULT_MAX_TEMP
        setpoint = constraints.setpoint if constraints.offered(Kind.SETPOINT) else None
        band = constraints.setpoint_band if constraints.offered(Kind.SETPOINT_BAND) else None
        if (
            band is not None
            and band.heat is not None
            and band.cool is not None
            and mode_word in AUTO_WORDS
        ):
            # In auto with two setpoints, the target is the band (7.5.2).
            features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            self._attr_min_temp, self._attr_max_temp = band.heat.min, band.cool.max
            self._step = band.step
        elif setpoint is not None and (limits := setpoint.range_for(mode_word)) is not None:
            # No setpoint in fan, nor in a mode whose range is not known (R6).
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
            self._attr_min_temp, self._attr_max_temp = limits.min, limits.max
            self._step = setpoint.step
        self._attr_target_temperature_step = self._step

        for kind, feature, options_attr, value_attr in (
            (Kind.FAN, ClimateEntityFeature.FAN_MODE, "_attr_fan_modes", "_attr_fan_mode"),
            (Kind.VANE, ClimateEntityFeature.SWING_MODE, "_attr_swing_modes", "_attr_swing_mode"),
            (
                Kind.HVANE,
                ClimateEntityFeature.SWING_HORIZONTAL_MODE,
                "_attr_swing_horizontal_modes",
                "_attr_swing_horizontal_mode",
            ),
        ):
            element = constraints.offered(kind)
            options = list(element.options) if element is not None else []
            if options:
                features |= feature
            word = self._word(kind)
            setattr(self, options_attr, options or None)
            # A word outside the constraint's list is unknown (section 2).
            setattr(self, value_attr, word if word in options else None)

        self._attr_supported_features = features
        self._attr_native_current_temperature = self._number(ReadingKey.INTAKE_TEMP)
        self._attr_native_target_temperature = self._number(ReadingKey.TARGET_TEMP)
        self._attr_native_target_temperature_low = self._number(ReadingKey.TARGET_TEMP_HEAT)
        self._attr_native_target_temperature_high = self._number(ReadingKey.TARGET_TEMP_COOL)
        unit = data.state.units.get(data.state.zone_shown(self.zone_id))
        action = unit.climate_action if unit is not None else None
        self._attr_hvac_action = ACTIONS.get(action or "")

    @serin_command
    async def async_turn_on(self) -> None:
        await self.coordinator.controller.set_power(self.zone_id, True)

    @serin_command
    async def async_turn_off(self) -> None:
        await self.coordinator.controller.set_power(self.zone_id, False)

    @serin_command
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.controller.set_power(self.zone_id, False)
            return
        if (word := MODE_WORDS.get(hvac_mode)) is None:
            raise SerinValidationError("unsupported mode")
        await self.coordinator.controller.set_mode(self.zone_id, word)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        await self._async_set_temperature(kwargs)

    def _target_command(self, kwargs: dict[str, Any]) -> tuple[Kind, CommandValue]:
        """Normalize once, using the requested target's own grid (7.5)."""
        constraints = self.coordinator.data.common.zones[self.zone_id].constraints
        if ATTR_TARGET_TEMP_LOW in kwargs or ATTR_TARGET_TEMP_HIGH in kwargs:
            band = constraints.setpoint_band
            if (
                band is None
                or ATTR_TEMPERATURE in kwargs
                or ATTR_TARGET_TEMP_LOW not in kwargs
                or ATTR_TARGET_TEMP_HIGH not in kwargs
                or kwargs[ATTR_TARGET_TEMP_LOW] > kwargs[ATTR_TARGET_TEMP_HIGH]
            ):
                raise SerinValidationError("invalid setpoint band")
            return Kind.SETPOINT_BAND, {
                "heat": decimal_text(_on_grid(kwargs[ATTR_TARGET_TEMP_LOW], band.step)),
                "cool": decimal_text(_on_grid(kwargs[ATTR_TARGET_TEMP_HIGH], band.step)),
            }
        setpoint = constraints.setpoint
        if setpoint is None or ATTR_TEMPERATURE not in kwargs:
            raise SerinValidationError("missing setpoint")
        return Kind.SETPOINT, decimal_text(_on_grid(kwargs[ATTR_TEMPERATURE], setpoint.step))

    @serin_command
    async def _async_set_temperature(self, kwargs: dict[str, Any]) -> None:
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        # Off has no target. Home Assistant requires a temperature even for Off.
        if hvac_mode == HVACMode.OFF or (hvac_mode is not None and len(kwargs) == 1):
            await self.async_set_hvac_mode(hvac_mode)
            return
        kind, value = self._target_command(kwargs)
        if hvac_mode is None:
            await self._send_target(kind, value)
            return

        # Setting a mode can power on an off unit (S25). Validate both steps first.
        if (word := MODE_WORDS.get(hvac_mode)) is None:
            raise SerinValidationError("unsupported mode")
        controller = self.coordinator.controller
        controller.validate_zone_command(self.zone_id, kind, value, mode=word)
        await controller.set_mode(self.zone_id, word)
        try:
            await self.coordinator.async_wait_zone_mode(self.zone_id, word, MODE_FOLLOW_TIMEOUT)
        except TimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="mode_not_observed"
            ) from err
        try:
            await self._send_target(kind, value)
        except HomeAssistantError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="mode_changed_target_failed",
                translation_placeholders={"reason": str(err)},
            ) from err

    @serin_command
    async def _send_target(self, kind: Kind, value: CommandValue) -> None:
        # zone_command checks the normalized value again against current constraints.
        await self.coordinator.controller.zone_command(self.zone_id, kind, value)

    @serin_command
    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.coordinator.controller.set_fan(self.zone_id, fan_mode)

    @serin_command
    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.coordinator.controller.set_vane(self.zone_id, swing_mode)

    @serin_command
    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        await self.coordinator.controller.set_hvane(self.zone_id, swing_horizontal_mode)
