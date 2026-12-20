"""Tests of the user step's search for controllers, with a fake browser and
fake service records on a stand-in for Home Assistant's shared zeroconf
instance: no packet leaves the test."""

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aioserin import AuthMode
from custom_components.serin import search
from custom_components.serin.search import (
    SERVICE_TYPE,
    FoundController,
    async_find_controllers,
    found_controller,
)
from homeassistant.core import HomeAssistant
from zeroconf import BadTypeInNameException, ServiceStateChange
from zeroconf.asyncio import AsyncServiceInfo

SERIN_TXT = {"vendor": "serin", "id": "02c0ffee0001", "auth": "token", "common": "1"}


def info(
    name: str, txt: dict[str, str] | None = None, addresses: tuple[str, ...] = ("192.0.2.10",)
) -> AsyncServiceInfo:
    """A resolved ``_http._tcp`` service."""
    return AsyncServiceInfo(
        SERVICE_TYPE,
        f"{name}.{SERVICE_TYPE}",
        port=80,
        addresses=[ip_address(a).packed for a in addresses],
        properties=SERIN_TXT if txt is None else txt,
    )


def test_found_controller() -> None:
    found = found_controller(info("Example House", addresses=("fe80::1", "192.0.2.10")))
    assert found == FoundController("02c0ffee0001", "Example House", "192.0.2.10", AuthMode.TOKEN)


@pytest.mark.parametrize(
    ("txt", "addresses"),
    [
        ({**SERIN_TXT, "vendor": "acme"}, ("192.0.2.10",)),
        ({k: v for k, v in SERIN_TXT.items() if k != "common"}, ("192.0.2.10",)),
        ({**SERIN_TXT, "common": "0"}, ("192.0.2.10",)),
        ({**SERIN_TXT, "auth": "magic"}, ("192.0.2.10",)),
        (SERIN_TXT, ("fe80::1", "2001:db8::1")),
        (SERIN_TXT, ("169.254.10.1",)),
    ],
)
def test_not_offered(txt: dict[str, str], addresses: tuple[str, ...]) -> None:
    """The discovery rules: vendor=serin, a common key the library accepts,
    a known sign-in mode and an IPv4 address that is not link-local."""
    assert found_controller(info("Other", txt, addresses)) is None


@dataclass
class Service:
    """How one fake service answers."""

    resolved: AsyncServiceInfo | None
    #: In the shared cache (load_from_cache answers at once).
    cached: bool = False
    #: Seconds before a request answers, and whether the records came.
    delay: float = 0.0
    answers: bool = True


@dataclass
class Network:
    services: dict[str, Service] = field(default_factory=dict)
    zc: object = field(default_factory=object)
    browsers: list[FakeBrowser] = field(default_factory=list)


class FakeBrowser:
    """Announces every service of the fake network: the cached ones at once,
    as python-zeroconf seeds a new browser from the cache, the others a
    moment later; and one service twice and one removal."""

    def __init__(self, zc: object, types: list[str], handlers: list[Callable[..., None]]) -> None:
        self.network: Network = NETWORK[0]
        assert zc is self.network.zc
        assert types == [SERVICE_TYPE]
        self.cancelled = False
        self.network.browsers.append(self)
        [handler] = handlers
        loop = asyncio.get_running_loop()
        for name, service in self.network.services.items():
            call: Callable[..., Any] = handler if service.cached else partial_later(loop, handler)
            call(
                zeroconf=zc,
                service_type=SERVICE_TYPE,
                name=name,
                state_change=ServiceStateChange.Added,
            )
        first = next(iter(self.network.services))
        handler(zeroconf=zc, service_type=SERVICE_TYPE, name=first,
                state_change=ServiceStateChange.Updated)  # fmt: skip
        handler(zeroconf=zc, service_type=SERVICE_TYPE, name="Left._http._tcp.local.",
                state_change=ServiceStateChange.Removed)  # fmt: skip

    async def async_cancel(self) -> None:
        self.cancelled = True


def partial_later(
    loop: asyncio.AbstractEventLoop, handler: Callable[..., None]
) -> Callable[..., Any]:
    def later(**kwargs: Any) -> None:
        loop.call_later(0.01, lambda: handler(**kwargs))

    return later


NETWORK: list[Network] = []


def fake_info(type_: str, name: str) -> AsyncServiceInfo:
    """Stands in for ``AsyncServiceInfo(type_, name)`` on the fake network."""
    assert type_ == SERVICE_TYPE
    service = NETWORK[0].services[name]
    if service.resolved is None:
        raise BadTypeInNameException(name)
    resolved = service.resolved

    class Resolving(AsyncServiceInfo):
        def load_from_cache(self, zc: Any, now: float | None = None) -> bool:
            del zc, now
            return service.cached

        async def async_request(self, zc: Any, timeout: float, *args: Any, **kw: Any) -> bool:
            del zc, timeout, args, kw
            await asyncio.sleep(service.delay)
            return service.answers

    return Resolving(
        SERVICE_TYPE,
        resolved.name,
        port=resolved.port,
        addresses=resolved.addresses,
        properties=resolved.properties,
    )


@pytest.fixture
def network() -> Iterator[Network]:
    net = Network()
    NETWORK[:] = [net]
    shared = AsyncMock()
    shared.zeroconf = net.zc
    with (
        patch(
            f"{search.__name__}.zeroconf.async_get_async_instance", AsyncMock(return_value=shared)
        ),
        patch.object(search, "AsyncServiceBrowser", FakeBrowser),
        patch.object(search, "AsyncServiceInfo", fake_info),
        patch.object(search, "BROWSE_SECONDS", 0.05),
        patch.object(search, "SEARCH_SECONDS", 0.3),
    ):
        yield net
    NETWORK.clear()


async def test_search(hass: HomeAssistant, network: Network) -> None:
    """Controllers from the cache and from answers, by name; not a printer,
    not a service that does not answer in time, not a bad name."""
    other = {**SERIN_TXT, "id": "02c0ffee0003", "auth": "none"}
    slow = {**SERIN_TXT, "id": "02c0ffee0004"}
    network.services = {
        "Zone B._http._tcp.local.": Service(info("Zone B"), cached=True),
        "attic._http._tcp.local.": Service(info("attic", other, ("192.0.2.11",))),
        "Printer._http._tcp.local.": Service(info("Printer", {"model": "ink"}), cached=True),
        "Slow._http._tcp.local.": Service(info("Slow", slow), delay=5),
        "Silent._http._tcp.local.": Service(info("Silent"), delay=0.01, answers=False),
        "bad": Service(None),
    }  # fmt: skip
    started = asyncio.get_running_loop().time()
    found = await async_find_controllers(hass)
    assert asyncio.get_running_loop().time() - started < 1
    assert found == [
        FoundController("02c0ffee0003", "attic", "192.0.2.11", AuthMode.NONE),
        FoundController("02c0ffee0001", "Zone B", "192.0.2.10", AuthMode.TOKEN),
    ]
    [browser] = network.browsers
    assert browser.cancelled


async def test_search_finds_nothing(hass: HomeAssistant, network: Network) -> None:
    network.services = {"Printer._http._tcp.local.": Service(info("Printer", {}), cached=True)}
    assert await async_find_controllers(hass) == []
    assert network.browsers[0].cancelled
