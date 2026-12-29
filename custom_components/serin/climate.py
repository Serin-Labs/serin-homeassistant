"""One climate entity per zone."""

from decimal import ROUND_HALF_UP, Decimal
from math import ceil, floor, isfinite
from typing import Any, override

from aioserin import CommandValue, Kind, Range, ReadingKey, SerinValidationError, Zone, decimal_text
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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, MODE_FOLLOW_TIMEOUT
from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinZoneEntity, serin_command
from .readings import current_reading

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
FAN_TRANSLATIONS: dict[int | None, str] = {3: "zone_three_speed", 4: "zone_four_speed"}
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


def _on_grid(value: float, step: float, limits: Range | None = None) -> str:
    """A temperature as decimal text on the setpoint grid. Home Assistant
    converts a Fahrenheit value to Celsius, which rarely falls on the grid."""
    # Drop conversion noise at exact bounds and ties before testing the range.
    value = round(value, 10)
    grid = Decimal(str(step))
    steps = int((Decimal(str(value)) / grid).to_integral_value(rounding=ROUND_HALF_UP))
    if limits is not None:
        if value not in limits:
            raise SerinValidationError("temperature outside the effective range")
        # Owner limits may be half degrees on whole-degree equipment (ADR 0104).
        steps = max(ceil(limits.min / step), min(steps, floor(limits.max / step)))
    return format((steps * grid).normalize(), "f")


class SerinClimate(SerinZoneEntity, ClimateEntity):
    """A zone: what its shown unit says, and the commands the zone takes."""

    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator: SerinCoordinator, zone: Zone) -> None:
        super().__init__(coordinator, zone)
        self._update_attrs()

    @property
    def _fahrenheit(self) -> bool:
        return self.coordinator.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        previous = self._attr_translation_key
        self._update_attrs()
        if self._attr_translation_key != previous:
            # HA refreshes the available modes on state writes. The key
            # for their captions is registered only when adding the entity.
            er.async_get(self.hass).async_update_entity(
                self.entity_id, translation_key=self._attr_translation_key
            )
        super()._handle_coordinator_update()

    def _word(self, key: str) -> str | None:
        reading = current_reading(self.coordinator.data.state.zone_reading(self.zone_id, key))
        return reading.word if reading is not None else None

    def _number(self, key: str) -> float | None:
        reading = current_reading(self.coordinator.data.state.zone_reading(self.zone_id, key))
        number = reading.number if reading is not None else None
        return float(number) if number is not None else None

    def _power(self) -> bool | None:
        """Resolve declared power sources by observation order, then test freshness (8.2)."""
        data = self.coordinator.data
        shown = data.state.zone_shown(self.zone_id)
        if not data.unit_available(shown):
            return None
        power = data.state.reading(shown, ReadingKey.POWER)
        if shown in data.power_reports:
            report = data.state.reading(shown, ReadingKey.OPERATION_ON)
            if report is not None:
                if power is None:
                    power = report
                elif power.seq is None or report.seq is None or power.seq == report.seq:
                    if current_reading(report) is None or report.is_on != power.is_on:
                        return None
                elif report.seq > power.seq:
                    power = report
        reading = current_reading(power)
        return reading.is_on if reading is not None else None

    def _update_attrs(self) -> None:
        data = self.coordinator.data
        # A zone that went away sets the entry up again before this runs.
        constraints = data.common.zones[self.zone_id].constraints
        # A speed word can have different captions on different equipment
        # (7.5.3). Never count the offered options to infer a stage count.
        fan = constraints.offered(Kind.FAN)
        self._attr_translation_key = FAN_TRANSLATIONS.get(fan.stage_count if fan else None, "zone")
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

        mode_word = self._word(ReadingKey.MODE)
        powered = self._power()
        if powered is None:
            self._attr_hvac_mode = None
        elif powered:
            self._attr_hvac_mode = MODE_READINGS.get(mode_word or "")
        else:
            self._attr_hvac_mode = HVACMode.OFF

        self._attr_min_temp, self._attr_max_temp = DEFAULT_MIN_TEMP, DEFAULT_MAX_TEMP
        setpoint = constraints.setpoint if constraints.offered(Kind.SETPOINT) else None
        band = constraints.setpoint_band if constraints.offered(Kind.SETPOINT_BAND) else None
        step = None
        if (
            band is not None
            and band.heat is not None
            and band.cool is not None
            and mode_word in AUTO_WORDS
        ):
            # In auto with two setpoints, the target is the band (7.5.2).
            features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            self._attr_min_temp, self._attr_max_temp = band.heat.min, band.cool.max
            step = band.step
        elif setpoint is not None and (limits := setpoint.range_for(mode_word)) is not None:
            # No setpoint in fan, nor in a mode whose range is not known (R6).
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
            self._attr_min_temp, self._attr_max_temp = limits.min, limits.max
            step = setpoint.step
        # HA converts temperatures but uses this step in display units as-is.
        self._attr_target_temperature_step = step * 2 if step and self._fahrenheit else step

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

    def _target_value(self, value: float, step: float, limits: Range | None) -> str:
        if step not in (0.5, 1.0) or not isfinite(value):
            raise SerinValidationError("invalid temperature or setpoint step")
        return decimal_text(_on_grid(value, step, limits) if self._fahrenheit else value)

    def _target_command(
        self, kwargs: dict[str, Any], mode: str | None
    ) -> tuple[Kind, CommandValue]:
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
                "heat": self._target_value(kwargs[ATTR_TARGET_TEMP_LOW], band.step, band.heat),
                "cool": self._target_value(kwargs[ATTR_TARGET_TEMP_HIGH], band.step, band.cool),
            }
        setpoint = constraints.setpoint
        if setpoint is None or ATTR_TEMPERATURE not in kwargs:
            raise SerinValidationError("missing setpoint")
        return Kind.SETPOINT, self._target_value(
            kwargs[ATTR_TEMPERATURE], setpoint.step, setpoint.range_for(mode)
        )

    @serin_command
    async def _async_set_temperature(self, kwargs: dict[str, Any]) -> None:
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        # Off has no target. Home Assistant requires a temperature even for Off.
        if hvac_mode == HVACMode.OFF or (hvac_mode is not None and len(kwargs) == 1):
            await self.async_set_hvac_mode(hvac_mode)
            return
        controller = self.coordinator.controller
        if hvac_mode is None:
            await self._send_target(
                *self._target_command(kwargs, controller.state.zone_mode(self.zone_id))
            )
            return

        # Setting a mode can power on an off unit (S25). Validate both steps first.
        if (word := MODE_WORDS.get(hvac_mode)) is None:
            raise SerinValidationError("unsupported mode")
        kind, value = self._target_command(kwargs, word)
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
