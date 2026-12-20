"""A short search for Serin controllers, for the manual setup step.

Home Assistant reads the zeroconf matchers of custom integrations once, when
it starts, so an integration installed after the start is not discovered
until Home Assistant restarts. The ``user`` step therefore looks for
controllers itself, through Home Assistant's shared zeroconf instance, the
way discovery would find them (contract 4.1).
"""

import asyncio
from dataclasses import dataclass
from typing import Final

from aioserin import AuthMode, Offer, TxtRecord
from homeassistant.components import zeroconf
from homeassistant.core import HomeAssistant
from zeroconf import BadTypeInNameException, IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

#: The service type a controller announces (contract 4.1); the same as the
#: manifest's zeroconf matcher.
SERVICE_TYPE: Final = "_http._tcp.local."
#: How long the search listens for answers, and how long it waits at most in
#: all, in seconds.
BROWSE_SECONDS: Final = 1.5
SEARCH_SECONDS: Final = 2.0
#: How long one service's records are asked for, in milliseconds.
RESOLVE_MS: Final = 1500


@dataclass(frozen=True, slots=True)
class FoundController:
    """A controller that announces itself and that the integration offers."""

    device_id: str
    #: The service instance name, which the controller sets.
    name: str
    #: Its IPv4 address; the Common API is on port 80 (contract 2, 4.1).
    host: str
    auth_mode: AuthMode


def found_controller(info: AsyncServiceInfo) -> FoundController | None:
    """The controller a resolved service names, or ``None`` when it is not a
    controller this integration offers (the discovery rules: a ``vendor=serin``
    record with a ``common`` key the library accepts, and an IPv4 address)."""
    record = TxtRecord.parse(info.properties)
    if record.offer() is not Offer.OFFER:
        return None
    address = next(
        (a for a in info.ip_addresses_by_version(IPVersion.V4Only) if not a.is_link_local),
        None,
    )
    if address is None or record.id is None or record.auth_mode is None:
        return None
    name = info.name.removesuffix(f".{SERVICE_TYPE}")
    return FoundController(record.id, name, str(address), record.auth_mode)


async def async_find_controllers(hass: HomeAssistant) -> list[FoundController]:
    """The controllers on the network, by name, found within about 2 s.

    A short browse on Home Assistant's shared zeroconf instance: services
    already in its cache come at once, the others answer the browse's query.
    No Zeroconf instance of its own is made."""
    aiozc = await zeroconf.async_get_async_instance(hass)
    zc: Zeroconf = aiozc.zeroconf
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SEARCH_SECONDS
    found: dict[str, FoundController] = {}
    seen: set[str] = set()
    tasks: set[asyncio.Task[None]] = set()

    async def resolve(name: str) -> None:
        try:
            info = AsyncServiceInfo(SERVICE_TYPE, name)
        except BadTypeInNameException:
            return
        if not info.load_from_cache(zc) and not await info.async_request(zc, RESOLVE_MS):
            return
        if (controller := found_controller(info)) is not None:
            found.setdefault(controller.device_id, controller)

    def add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            tasks.add(loop.create_task(resolve(name)))

    def on_change(
        zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange
    ) -> None:
        del zeroconf, service_type
        if state_change is not ServiceStateChange.Removed:
            add(name)

    # The browser is seeded from the shared cache first (python-zeroconf's
    # record manager), so services Home Assistant already knows come at once.
    browser = AsyncServiceBrowser(zc, [SERVICE_TYPE], handlers=[on_change])
    try:
        await asyncio.sleep(BROWSE_SECONDS)
    finally:
        await browser.async_cancel()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    return sorted(found.values(), key=lambda c: (c.name.casefold(), c.host))
