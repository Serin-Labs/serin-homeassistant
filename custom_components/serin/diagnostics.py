"""Diagnostics of a Serin controller, with credentials and identities redacted."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_HOST, CONF_TOKEN
from homeassistant.core import HomeAssistant

from .coordinator import SerinConfigEntry

TO_REDACT = {CONF_HOST, CONF_TOKEN, "device_id", "unique_id", "name", "title"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SerinConfigEntry
) -> dict[str, Any]:
    """The entry, the static read, and what the stream says now."""
    coordinator = entry.runtime_data
    controller = coordinator.controller
    state = coordinator.data.state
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
                if reading.known
            }
            for addr, readings in state.readings.items()
        },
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
