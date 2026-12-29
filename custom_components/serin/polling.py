"""Optional two-way enablement for diagnostics supplied by detailed polling (7.7)."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import CONF_FOLLOW_POLLING, CONF_MANAGED_READINGS, DOMAIN
from .readings import Described
from .topology import Topology


class DetailedPolling:
    """Manage only the readings that this config entry owns.

    Store the expected enabled state by stable unique ID. A mismatch releases
    ownership, including when the owner made a change while HA was restarting.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._eligible: dict[str, Described] = {}
        self._writing: str | None = None
        entry.async_on_unload(
            hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_updated)
        )

    @property
    def managed(self) -> dict[str, bool]:
        """The last decisions written by this integration, scoped to this controller."""
        return dict(self.entry.options.get(CONF_MANAGED_READINGS, {}))

    @callback
    def _save(self, managed: dict[str, bool]) -> None:
        if managed != self.managed:
            self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, CONF_MANAGED_READINGS: managed}
            )

    @callback
    def async_set_enabled(self, entity_id: str, enabled: bool) -> None:
        """HA can notify us synchronously, before the batch of changes has finished."""
        self._writing = entity_id
        try:
            er.async_get(self.hass).async_update_entity(
                entity_id, disabled_by=None if enabled else er.RegistryEntryDisabler.INTEGRATION
            )
        finally:
            self._writing = None

    @callback
    def _registry_updated(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """Honor manual overrides even when the person toggles twice between revisions."""
        data = event.data
        if (
            data["action"] != "update"
            or "disabled_by" not in data["changes"]
            or self._writing == data["entity_id"]
        ):
            return
        reg = er.async_get(self.hass).async_get(data["entity_id"])
        if reg is None or reg.config_entry_id != self.entry.entry_id:
            return
        managed = self.managed
        if reg.unique_id in managed and (
            data["changes"]["disabled_by"] == er.RegistryEntryDisabler.USER
            or reg.disabled_by is er.RegistryEntryDisabler.USER
            or managed[reg.unique_id] != (reg.disabled_by is None)
        ):
            del managed[reg.unique_id]
            self._save(managed)

    def choices(self) -> dict[str, er.RegistryEntry]:
        """Offer existing enabled readings for explicit enrollment, plus current selections."""
        registry = er.async_get(self.hass)
        managed = self.managed
        choices = {}
        for uid, item in self._eligible.items():
            entity_id = registry.async_get_entity_id(item.platform, DOMAIN, uid)
            if (
                entity_id
                and (reg := registry.async_get(entity_id))
                and ((reg.disabled_by is None and item.reading.polled) or uid in managed)
            ):
                choices[uid] = reg
        return choices

    @callback
    def async_sync(
        self, topology: Topology, described: dict[tuple[int, str], Described], promoted: set[str]
    ) -> None:
        """Apply confirmed changes after normal promotion, before creating new entities."""
        self._eligible = {
            f"{topology.controller}_{topology.unit_keys[item.addr]}_{item.key}": item
            for item in described.values()
            if item.reading.poll_controlled
            and item.reading.presentation != "service_only"
            and topology.unit_keys[item.addr].startswith("u")
        }
        if not self.entry.options.get(CONF_FOLLOW_POLLING):
            return
        previous = self.managed
        registry = er.async_get(self.hass)
        managed: dict[str, bool] = {}
        for uid, item in self._eligible.items():
            entity_id = registry.async_get_entity_id(item.platform, DOMAIN, uid)
            enabled = item.reading.polled
            if entity_id is None:
                # HA restores the owner's old registry entry if a key returns.
                # Keep the same opt-in rule as for other existing entities.
                if (
                    not self.entry.pref_disable_new_entities
                    and (item.platform, DOMAIN, uid) not in registry.deleted_entities
                ):
                    managed[uid] = enabled
                continue
            if uid not in previous or not (reg := registry.async_get(entity_id)):
                continue
            if previous[uid] is False and reg.disabled_by is er.RegistryEntryDisabler.INTEGRATION:
                # Stays off until a supported reading qualifies for normal promotion.
                managed[uid] = False
            elif reg.disabled_by is None and (previous[uid] is True or uid in promoted):
                if enabled:
                    managed[uid] = True
                elif not self.entry.pref_disable_new_entities:
                    self.async_set_enabled(entity_id, False)
                    managed[uid] = False
        self._save(managed)
