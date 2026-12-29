"""Diagnostics of a Serin controller, with credentials and identities redacted."""

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .coordinator import SerinConfigEntry
from .readings import described_entities

TO_REDACT = {CONF_HOST, CONF_TOKEN, "device_id", "unique_id", "name", "title"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SerinConfigEntry
) -> dict[str, Any]:
    """The entry, the static read, and what the stream says now."""
    coordinator = entry.runtime_data
    controller = coordinator.controller
    state = coordinator.data.state
    common = coordinator.data.common
    health = coordinator.health
    registry = er.async_get(hass)
    described: dict[int, dict[str, dict[str, Any]]] = {}
    for (addr, key), item in described_entities(coordinator.data).items():
        unique_id = f"{coordinator.device_id}_{coordinator.data.topology.unit_keys[addr]}_{key}"
        entity_id = registry.async_get_entity_id(item.platform, entry.domain, unique_id)
        registry_entry = registry.async_get(entity_id) if entity_id is not None else None
        described.setdefault(addr, {})[key] = {
            "polled": item.reading.polled,
            "platform": item.platform,
            "disabled_by": registry_entry.disabled_by if registry_entry is not None else None,
        }
    return {
        "entry": async_redact_data(
            {"data": dict(entry.data), "title": entry.title, "unique_id": entry.unique_id},
            TO_REDACT,
        ),
        "stream": {
            "available": controller.available,
            "crev": controller.crev,
            "bus_hint": controller.bus_hint,
            "error": repr(controller.error) if controller.error is not None else None,
        },
        # The controller's health (contract 6.1): whether the last read
        # succeeded, and its answer; none when the route is not served.
        "health": {
            "read": health.last_update_success,
            "answer": asdict(health.data) if health.data is not None else None,
        },
        "common": async_redact_data(coordinator.data.common.raw, {"device_id", "name"}),
        "units": {
            addr: {"reach": unit.reach, "climate_action": unit.climate_action}
            for addr, unit in state.units.items()
        },
        "zones": {
            zone_id: {"shown": zone.shown, "lead": zone.lead, "members": list(zone.members)}
            for zone_id, zone in state.zones.items()
        },
        "readings": {
            addr: {
                key: {
                    "value": reading.value,
                    "freshness": reading.freshness,
                    "validity": reading.validity,
                    "status": reading.status,
                }
                for key, reading in readings.items()
                if reading.known or key in common.readings
            }
            for addr, readings in state.readings.items()
        },
        # Described readings (7.7): each unit's entities and why they are
        # enabled or not.
        "described": described,
        "issues": [
            {
                "def": issue.def_,
                "subject": issue.subject,
                "state": issue.state,
                "fault_code": issue.fault_code,
            }
            for issue in state.issues.values()
        ],
    }
