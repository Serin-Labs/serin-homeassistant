"""Outcomes of filter sign resets requested through this integration."""

from typing import override

from aioserin import Kind, Outcome
from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import RESET_OUTCOMES, SerinConfigEntry, SerinCoordinator
from .entity import SerinControllerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Offer one event on the controller once any unit offers a reset."""
    coordinator = entry.runtime_data
    added = False

    @callback
    def add_new() -> None:
        nonlocal added
        data = coordinator.data
        if not added and any(
            data.common.units[addr].constraints.offered(Kind.FILTER_RESET) is not None
            for addr in data.topology.units
        ):
            added = True
            async_add_entities([SerinFilterSignReset(coordinator)])

    add_new()
    entry.async_on_unload(coordinator.async_add_entity_adder(add_new))


class SerinFilterSignReset(SerinControllerEntity, EventEntity):
    """One occurrence for each terminal reset result (contract 10.8)."""

    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "filter_sign_reset"
    _pending: tuple[str, str, Outcome] | None = None

    def __init__(self, coordinator: SerinCoordinator) -> None:
        super().__init__(coordinator, "filter_sign_reset")
        self._attr_event_types = [outcome.value for outcome in RESET_OUTCOMES]

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_reset_listener(self._reset))

    @callback
    def _reset(self, key: str, name: str, outcome: Outcome) -> None:
        if not self.available:
            # A readback can resolve the in-flight press while the stream is
            # down. Buttons are serialized and unavailable during the outage.
            self._pending = key, name, outcome
            return
        self._trigger_event(outcome.value, {"unit_key": key, "unit_name": name})
        self.async_write_ha_state()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        # Event received ignores transitions out of unavailable. Write the
        # restored baseline before delivering a result recovered by readback.
        super()._handle_coordinator_update()
        if self.available and self._pending is not None:
            pending, self._pending = self._pending, None
            self._reset(*pending)
