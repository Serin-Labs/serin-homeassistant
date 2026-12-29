"""The controller's health (contract 6.1): its Wi-Fi signal, when it last
started and why.

The stream carries none of it, so a second coordinator reads the optional
route ``GET /api/v1/device``: once at setup, to learn which members the
controller sends, then once a minute, and only while an enabled entity shows
a value and the stream is attached.
"""

from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, override

from aioserin import ControllerHealth, SerinConnectionError, SerinError
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util.dt import utcnow

from .const import DOMAIN, HEALTH_INTERVAL, LOGGER

if TYPE_CHECKING:
    from .coordinator import SerinConfigEntry, SerinCoordinator


class SerinHealthCoordinator(DataUpdateCoordinator[ControllerHealth | None]):
    """One controller's health, polled. ``data`` is the last answer; ``None``
    after a read that succeeded means the controller does not serve the
    route."""

    config_entry: SerinConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: SerinConfigEntry, stream: SerinCoordinator
    ) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{entry.title} health",
            update_interval=HEALTH_INTERVAL,
        )
        self._stream = stream
        self._shown = 0
        #: When ``data`` arrived; the time of the last start is counted from it.
        self.received: datetime | None = None

    @override
    async def _async_update_data(self) -> ControllerHealth | None:
        if self._stream.stream_held and self.last_update_success:
            # Inside a lost stream's grace the last answer stays, as the
            # other entities' state does (9.10); nothing is read (6.1).
            return self.data
        if not self._stream.controller.available:
            # 6.1: only while the stream is attached. The stream also checks
            # who answers at this address, so the token goes nowhere else.
            raise UpdateFailedUnreachable(translation_domain=DOMAIN, translation_key="stream_down")
        try:
            health = await self._stream.client.get_health()
        except SerinConnectionError as err:
            raise UpdateFailedUnreachable(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from err
        except SerinError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="health_unavailable"
            ) from err
        self.received = utcnow()
        return health

    @callback
    @override
    def async_add_listener(
        self, update_callback: CALLBACK_TYPE, context: Any = None
    ) -> Callable[[], None]:
        """Count the listeners: with none, nothing is read."""
        remove = super().async_add_listener(update_callback, context)
        self._shown += 1

        @callback
        def remove_listener() -> None:
            self._shown -= 1
            remove()

        return remove_listener

    @callback
    def async_stream_changed(self, attached: bool) -> None:
        """Follow the stream at once, not at the next read. A stream lost
        for longer than its grace, or stopped, makes the health entities
        unavailable with all the others. A stream that is back is read now,
        also when it came back inside the grace: a controller that restarted
        says so."""
        if not self._shown:
            return
        if attached:
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), name=f"{self.name} after the stream"
            )
        elif self.last_update_success:
            self.last_update_success = False
            self.async_update_listeners()
