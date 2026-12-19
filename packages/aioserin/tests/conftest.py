"""Fixtures: mock controllers on loopback, clients and controllers of them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import aiohttp
import pytest

from aioserin import SerinClient, SerinController
from serin_mock import RunningMock, start_mock
from support import HUB_PASSWORD, ControllerFactory, MockFactory, Recorder, client_for


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


@pytest.fixture
async def make_mock() -> AsyncIterator[MockFactory]:
    mocks: list[RunningMock] = []

    async def make(fixture: str = "hub", **kw: Any) -> RunningMock:
        kw.setdefault("heartbeat_s", 0.3)
        kw.setdefault("command_delay_s", 0.05)
        mock = await start_mock(fixture, **kw)
        mocks.append(mock)
        return mock

    yield make
    for mock in mocks:
        await mock.close()


@pytest.fixture
async def hub(make_mock: MockFactory) -> RunningMock:
    return await make_mock("hub")


@pytest.fixture
async def single(make_mock: MockFactory) -> RunningMock:
    return await make_mock("single")


@pytest.fixture
async def hub_client(session: aiohttp.ClientSession, hub: RunningMock) -> SerinClient:
    client = client_for(session, hub)
    await client.obtain_token("ha-c0ffee00", HUB_PASSWORD)
    return client


@pytest.fixture
async def make_controller() -> AsyncIterator[ControllerFactory]:
    controllers: list[SerinController] = []

    async def make(
        client: SerinClient, *, ready: bool = True, **kw: Any
    ) -> tuple[SerinController, Recorder]:
        kw.setdefault("backoff_min", 0.05)
        kw.setdefault("backoff_max", 0.2)
        kw.setdefault("backoff_capacity", 0.1)
        controller = SerinController(client, **kw)
        recorder = Recorder()
        controller.add_listener(recorder)
        controllers.append(controller)
        await controller.start()
        if ready:
            await controller.wait_ready(timeout=5)
        return controller, recorder

    yield make
    for controller in controllers:
        await controller.stop()
