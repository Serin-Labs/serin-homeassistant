"""The filter-sign reset: a command to one unit (contract 10.8)."""

from typing import override

from aioserin import Kind, ReadingKey, Unit
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinUnitEntity, serin_command

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """A reset button for each unit whose constraints list the filter reset;
    a unit that lists it later gets its button then."""
    coordinator = entry.runtime_data
    added: set[int] = set()

    @callback
    def add_new() -> None:
        data = coordinator.data
        new = [
            SerinFilterReset(coordinator, data.common.units[addr])
            for addr in data.topology.units
            if addr not in added and Kind.FILTER_RESET in data.common.units[addr].constraints
        ]
        added.update(button.addr for button in new)
        if new:
            async_add_entities(new)

    add_new()
    entry.async_on_unload(coordinator.async_add_entity_adder(add_new))


class SerinFilterReset(SerinUnitEntity, ButtonEntity):
    """Says that the unit's filter was cleaned."""

    _attr_translation_key = "filter_reset"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: SerinCoordinator, unit: Unit) -> None:
        super().__init__(coordinator, unit, Kind.FILTER_RESET)

    @property
    @override
    def available(self) -> bool:
        """Offered while the unit lists the reset and its filter sign reading
        is current and valid, lit or clear (contract 7.5.4)."""
        if not super().available:
            return False
        data = self.coordinator.data
        if data.common.units[self.addr].constraints.offered(Kind.FILTER_RESET) is None:
            return False
        reading = data.state.reading(self.addr, ReadingKey.FILTER_SIGN)
        return reading is not None and reading.is_current

    @serin_command
    async def async_press(self) -> None:
        await self.coordinator.controller.filter_reset(self.addr)
