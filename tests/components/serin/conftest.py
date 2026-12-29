"""Fixtures of the Serin integration's tests: mock controllers from
``src/serin_mock`` on loopback, and config entries of them. No test reaches a
host other than 127.0.0.1."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import timedelta
from functools import partial
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from aioserin import SerinClient, SerinController, token_name_for
from custom_components.serin.const import DOMAIN, STREAM_LOSS_GRACE
from custom_components.serin.search import FoundController
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import instance_id
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from serin_mock import RunningMock, start_mock

HUB_PASSWORD = "correct-horse-battery"
HUB_ID = "02c0ffee0001"
SINGLE_ID = "02c0ffee0002"

type MockFactory = Callable[..., Awaitable[RunningMock]]


@pytest.fixture(autouse=True)
def fast_controller() -> Iterator[None]:
    """Reconnect within a fraction of a second instead of 1 s to 60 s."""
    fast = partial(SerinController, backoff_min=0.05, backoff_max=0.2, backoff_capacity=0.1)
    with patch("custom_components.serin.coordinator.SerinController", fast):
        yield


@pytest.fixture(autouse=True)
def found_controllers() -> Iterator[list[FoundController]]:
    """What the user step's search finds on the network: nothing, unless a
    test adds controllers to this list. The search itself is tested with a
    fake zeroconf instance (test_search.py)."""
    found: list[FoundController] = []

    async def find(hass: HomeAssistant) -> list[FoundController]:
        del hass
        return list(found)

    with patch("custom_components.serin.config_flow.async_find_controllers", find):
        yield found


@pytest.fixture
async def make_mock(socket_enabled: None) -> AsyncIterator[MockFactory]:
    """Start mock controllers; each closes at the end of the test. Sockets
    stay limited to 127.0.0.1 (pytest-socket's allowed hosts). Each mock's
    uptime is held (``hold_uptime``)."""
    mocks: list[RunningMock] = []

    async def make(fixture: str = "hub", **kw: Any) -> RunningMock:
        kw.setdefault("heartbeat_s", 0.3)
        kw.setdefault("command_delay_s", 0.05)
        mock = await start_mock(fixture, **kw)
        # The uptime is the fixture's and moves only when a test moves it:
        # no assertion depends on how long a test ran.
        mock.controller.hold_uptime()
        mocks.append(mock)
        return mock

    yield make
    for mock in mocks:
        await mock.close()


@pytest.fixture
async def hub(make_mock: MockFactory) -> RunningMock:
    """The hub fixture: mode token with a password, 20 units, 14 zones."""
    return await make_mock("hub")


@pytest.fixture
async def single(make_mock: MockFactory) -> RunningMock:
    """The single fixture: mode none, one unit in one zone."""
    return await make_mock("single")


@pytest.fixture
def port_of(hub: RunningMock) -> Iterator[None]:
    """The flow uses the mock's port instead of port 80."""
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", hub.port):
        yield


async def mint(hass: HomeAssistant, mock: RunningMock) -> str:
    """A token of this Home Assistant on the mock, as the flow mints one."""
    async with aiohttp.ClientSession() as session:
        client = SerinClient(session, mock.host, port=mock.port)
        name = token_name_for(await instance_id.async_get(hass))
        minted = await client.obtain_token(name, HUB_PASSWORD)
    return minted.value


async def wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Wait until ``condition`` holds while the stream runs. The condition
    reads Home Assistant's state, which has no event to wait on here."""
    async with asyncio.timeout(timeout):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def report(
    mock: RunningMock, entry: MockConfigEntry, addr: int, key: str, **fields: Any
) -> None:
    """Send a reading with controlled evidence and wait until the client receives it."""
    state = entry.runtime_data.controller.state
    previous = state.reading(addr, key)
    message = mock.controller.msg_obs(mock.controller.units[addr], key)
    mock.controller.publish({**message, **fields})
    await wait_for(lambda: state.reading(addr, key) is not previous)


async def mock_hook(mock: RunningMock, name: str, body: dict[str, Any] | None = None) -> Any:
    """A mock test hook (``POST /_mock/<name>``)."""
    async with (
        aiohttp.ClientSession() as session,
        session.post(f"{mock.url}/_mock/{name}", json=body or {}) as resp,
    ):
        assert resp.status == 200, await resp.text()
        return await resp.json()


async def drop_stream(mock: RunningMock, entry: MockConfigEntry) -> None:
    """End every stream of the mock with no close frame, and wait until the
    client saw it. The client attaches again by itself, inside the grace."""
    controller = entry.runtime_data.controller
    await mock_hook(mock, "stream/drop")
    await wait_for(lambda: not controller.synced)


async def pass_grace(hass: HomeAssistant, seconds: float = STREAM_LOSS_GRACE + 1) -> None:
    """Move the clock past a lost stream's grace, or ``seconds`` into it."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


@pytest.fixture
async def hub_entry(hass: HomeAssistant, hub: RunningMock) -> MockConfigEntry:
    """A config entry of the hub with a minted token, not set up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Example House",
        unique_id=HUB_ID,
        data={CONF_HOST: hub.host, CONF_PORT: hub.port, CONF_TOKEN: await mint(hass, hub)},
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def single_entry(hass: HomeAssistant, single: RunningMock) -> MockConfigEntry:
    """A config entry of the single controller (mode none), not set up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Single",
        unique_id=SINGLE_ID,
        data={CONF_HOST: single.host, CONF_PORT: single.port},
    )
    entry.add_to_hass(hass)
    return entry


async def setup_entry(
    hass: HomeAssistant, entry: MockConfigEntry, platforms: list[str] | None = None
) -> None:
    """Set up an entry, with only ``platforms`` when given."""
    if platforms is None:
        assert await hass.config_entries.async_setup(entry.entry_id)
    else:
        with patch("custom_components.serin.PLATFORMS", platforms):
            assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
