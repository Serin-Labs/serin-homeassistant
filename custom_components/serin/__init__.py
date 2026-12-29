"""The Serin integration: Serin heat pump controllers over the Common API."""

from aioserin import SerinClient, SerinError
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DEFAULT_PORT, DOMAIN, LOGGER
from .coordinator import SerinConfigEntry, SerinCoordinator

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.EVENT,
    Platform.SENSOR,
    Platform.UPDATE,
]


def client_for(hass: HomeAssistant, entry: SerinConfigEntry) -> SerinClient:
    """A client of the entry's controller, on Home Assistant's web session."""
    return SerinClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        token=entry.data.get(CONF_TOKEN),
    )


async def async_setup_entry(hass: HomeAssistant, entry: SerinConfigEntry) -> bool:
    """Set up a controller from a config entry."""
    coordinator = SerinCoordinator(hass, entry, client_for(hass, entry))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    coordinator.async_register_controller()
    # Before the platforms, so a described reading enabled now gets its
    # entity at once and a stale one is gone (contract 7.7).
    coordinator.async_sync_described()
    # One read says whether the controller serves its health and which
    # members it sends (contract 6.1). A read that fails does not stop the
    # setup: the sensor platform waits for the first answer.
    await coordinator.health.async_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_remove_stale_devices()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SerinConfigEntry) -> bool:
    """Unload a config entry; the coordinator's shutdown closes the stream."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SerinConfigEntry) -> None:
    """Revoke the entry's token, so it does not keep one of the controller's
    token places (contract 5.4)."""
    if not entry.data.get(CONF_TOKEN):
        return
    try:
        await client_for(hass, entry).revoke_token()
    except SerinError as err:
        LOGGER.warning(
            "Could not revoke the token on %s; delete the token named for Home "
            "Assistant in the controller's settings: %s",
            entry.title,
            err,
        )


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SerinConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a device only when the controller no longer has it."""
    wanted = {(DOMAIN, identifier) for identifier in entry.runtime_data.data.topology.identifiers}
    return not device.identifiers & wanted
