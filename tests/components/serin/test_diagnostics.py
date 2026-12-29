"""Tests of the diagnostics download."""

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from .conftest import setup_entry


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    single_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Credentials, addresses, identities and names are redacted."""
    await setup_entry(hass, single_entry)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, single_entry)
    assert diagnostics == snapshot(exclude=props("crev", "error", "port"))
    text = str(diagnostics)
    assert single_entry.data["host"] not in text
    assert "02c0ffee0002" not in text
    assert "Den heat pump" not in text


async def test_diagnostics_token_redacted(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, hub_entry: MockConfigEntry
) -> None:
    await setup_entry(hass, hub_entry)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, hub_entry)
    assert hub_entry.data["token"] not in str(diagnostics)
    assert diagnostics["entry"]["data"]["token"] == "**REDACTED**"
    # Described readings (7.7): why each entity is enabled or not.
    north = diagnostics["described"]["51"]
    assert north["lev1"] == {"polled": False, "platform": "sensor", "disabled_by": "integration"}
    assert north["defrost"] == {"polled": True, "platform": "binary_sensor", "disabled_by": None}
    assert diagnostics["readings"]["51"]["pressure_high"]["value"] == "2.71"
    assert "service_counter" not in diagnostics["readings"]["1"]
    # The controller's health (6.1), as last read.
    health = diagnostics["health"]
    assert health["read"] is True
    assert health["answer"]["reset_reason_word"] == "poweron"
    assert health["answer"]["wifi_rssi_dbm"] == -58
    assert health["answer"]["has_wifi_signal"] is True
    assert 86400 <= health["answer"]["uptime_s"] <= 86460
