"""Base entities of the Serin integration."""

from collections.abc import Callable, Coroutine
from functools import wraps
from typing import Any, Concatenate, override

from aioserin import (
    DescribedReading,
    NotSentCategory,
    ObsMessage,
    SerinAuthenticationError,
    SerinCommandBusyError,
    SerinCommandNotSentError,
    SerinCommandTimeoutError,
    SerinCommandUnconfirmedError,
    SerinConnectionError,
    SerinControllerRestartingError,
    SerinError,
    SerinNotReadyError,
    SerinStaleRequestIdError,
    SerinValidationError,
    Unit,
    Zone,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import (
    CONTROLLER,
    SerinCoordinator,
    reach_subject,
    reading_subject,
    unit_subject,
    zone_subject,
)
from .health import SerinHealthCoordinator
from .readings import current_reading


class SerinEntity(CoordinatorEntity[SerinCoordinator]):
    """An entity of one controller. ``subject`` names the stream messages that
    wake it: the controller's, one unit's or one zone's."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: SerinCoordinator, subject: str, unique_id: str, *, equipment_id: int = 0
    ) -> None:
        super().__init__(coordinator)
        self._subject = subject
        self._attr_unique_id = f"{coordinator.device_id}_{unique_id}"
        # Outside the address range (Common 7.3), include the equipment
        # identity in the default entity ID. Otherwise HA can reuse a
        # retired ID and join recorder history across a replacement.
        self._equipment_object_id = self._attr_unique_id if equipment_id > 255 else None

    @property
    @override
    def suggested_object_id(self) -> str | None:
        return self._equipment_object_id or super().suggested_object_id

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_subject_listener(
                self._subject, self._handle_coordinator_update
            )
        )

    def _device_info(self, identifier: str) -> DeviceInfo:
        """The device an entity belongs to, by its identifier (topology)."""
        return self.coordinator.device_info(identifier)


class SerinControllerEntity(SerinEntity):
    """An entity of the controller itself."""

    def __init__(self, coordinator: SerinCoordinator, unique_id: str) -> None:
        super().__init__(coordinator, CONTROLLER, unique_id)
        self._attr_device_info = self._device_info(coordinator.data.topology.controller)


class SerinHealthEntity(CoordinatorEntity[SerinHealthCoordinator]):
    """An entity of the controller's health (contract 6.1): diagnostic, and
    disabled until a person enables it, so that a controller nobody asks
    about its health is not read for it. Unavailable while the last read
    failed or the stream is lost."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: SerinCoordinator, unique_id: str) -> None:
        super().__init__(coordinator.health)
        self._attr_unique_id = f"{coordinator.device_id}_{unique_id}"
        self._attr_device_info = coordinator.device_info(coordinator.data.topology.controller)

    @property
    @override
    def available(self) -> bool:
        return super().available and self.coordinator.data is not None


class SerinUnitEntity(SerinEntity):
    """An entity of one unit. It is unavailable while the unit is not
    reachable (contract 8.2)."""

    def __init__(self, coordinator: SerinCoordinator, unit: Unit, key: str) -> None:
        topology = coordinator.data.topology
        super().__init__(
            coordinator,
            unit_subject(unit.addr),
            f"{topology.unit_keys[unit.addr]}_{key}",
            equipment_id=unit.equipment_id,
        )
        self.addr = unit.addr
        self._attr_device_info = self._device_info(topology.units[unit.addr])

    @property
    @override
    def available(self) -> bool:
        return super().available and self.coordinator.data.unit_available(self.addr)


class SerinReadingEntity(SerinUnitEntity):
    """An entity of one described reading of one unit (contract 7.7): a
    diagnostic entity named by the controller. Its messages are its own reading's and the unit's
    ``unit`` messages, so a unit's many readings do not wake each other."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: SerinCoordinator, unit: Unit, reading: DescribedReading
    ) -> None:
        super().__init__(coordinator, unit, reading.key)
        self._subject = reading_subject(unit.addr, reading.key)
        self.key = reading.key
        # The controller's English name; the integration cannot know it (7.7).
        self._attr_name = reading.description.name
        self._attr_entity_registry_enabled_default = (
            reading.polled and reading.presentation != "service_only"
        )

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_subject_listener(
                reach_subject(self.addr), self._handle_coordinator_update
            )
        )

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        # HA updates original_name on the state write while preserving any user alias.
        if item := self.coordinator.described.get((self.addr, self.key)):
            self._attr_name = item.reading.description.name
        super()._handle_coordinator_update()

    @property
    def _reading(self) -> ObsMessage | None:
        return current_reading(self.coordinator.data.state.reading(self.addr, self.key))


class SerinZoneEntity(SerinEntity):
    """An entity of one zone. It is unavailable while no member is reachable."""

    def __init__(self, coordinator: SerinCoordinator, zone: Zone) -> None:
        super().__init__(coordinator, zone_subject(zone.id), zone.id)
        self.zone_id = zone.id
        self._attr_device_info = self._device_info(coordinator.data.topology.zones[zone.id])

    @property
    @override
    def available(self) -> bool:
        data = self.coordinator.data
        return super().available and data.unit_available(data.state.zone_shown(self.zone_id))


def serin_command[EntityT: SerinEntity, **P](
    func: Callable[Concatenate[EntityT, P], Coroutine[Any, Any, Any]],
) -> Callable[Concatenate[EntityT, P], Coroutine[Any, Any, None]]:
    """Turn a command's library errors into translated Home Assistant errors
    (contract 10.6)."""

    @wraps(func)
    async def handler(self: EntityT, /, *args: P.args, **kwargs: P.kwargs) -> None:
        try:
            await func(self, *args, **kwargs)
        except SerinValidationError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_value"
            ) from err
        except SerinCommandNotSentError as err:
            raise _not_sent(err) from err
        except SerinCommandUnconfirmedError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_unconfirmed"
            ) from err
        except (SerinCommandBusyError, SerinStaleRequestIdError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_busy"
            ) from err
        except SerinCommandTimeoutError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_timeout"
            ) from err
        except SerinControllerRestartingError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="controller_restarting"
            ) from err
        except SerinNotReadyError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_ready"
            ) from err
        except SerinAuthenticationError as err:
            self.coordinator.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except SerinConnectionError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except SerinError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from err

    return handler


def _not_sent(err: SerinCommandNotSentError) -> HomeAssistantError:
    """The error a ``not_sent`` outcome raises, by its category (10.6)."""
    if err.category == NotSentCategory.INVALID:
        return ServiceValidationError(
            translation_domain=DOMAIN, translation_key=f"not_sent_{err.reason}"
        )
    if err.category == NotSentCategory.CONTROLLER:
        return HomeAssistantError(
            translation_domain=DOMAIN, translation_key=f"not_sent_{err.reason}"
        )
    return HomeAssistantError(translation_domain=DOMAIN, translation_key="not_sent_retry")
