"""The controller's firmware: reported, not installed (owner ruling D5)."""

from typing import override

from aioserin import UpdateInfo, UpdateState
from homeassistant.components.update import UpdateDeviceClass, UpdateEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SerinConfigEntry, SerinCoordinator
from .entity import SerinControllerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SerinConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """The controller's firmware update entity."""
    async_add_entities([SerinFirmware(entry.runtime_data)])


class SerinFirmware(SerinControllerEntity, UpdateEntity):
    """The running firmware and the one the controller offers. Installing
    stays in the controller's own web page."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_translation_key = "firmware"

    def __init__(self, coordinator: SerinCoordinator) -> None:
        super().__init__(coordinator, "firmware")

    def _versions(self) -> tuple[str | None, UpdateInfo]:
        data = self.coordinator.data
        if (message := data.state.device) is not None:
            return message.fw_version, message.update
        return data.common.device.fw_version, data.common.device.update

    @property
    @override
    def installed_version(self) -> str | None:
        return self._versions()[0]

    @property
    @override
    def latest_version(self) -> str | None:
        """The offered version; the running one when the controller says it is
        current; unknown when the controller cannot tell (contract 7.2)."""
        installed, update = self._versions()
        if update.state is UpdateState.AVAILABLE:
            return update.available_version
        if update.state is UpdateState.CURRENT:
            return installed
        return None

    @property
    @override
    def has_update(self) -> bool:
        """The controller says whether an update is offered; its version words
        need not compare as Home Assistant's do."""
        return self._versions()[1].state is UpdateState.AVAILABLE
