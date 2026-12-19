from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from serin_mock import RunningMock, start_mock

from .helpers import token_for


@pytest.fixture
async def hub() -> AsyncIterator[RunningMock]:
    mock = await start_mock("hub", heartbeat_s=0.3, command_delay_s=0.05)
    yield mock
    await mock.close()


@pytest.fixture
async def single() -> AsyncIterator[RunningMock]:
    mock = await start_mock("single", heartbeat_s=0.3, command_delay_s=0.05)
    yield mock
    await mock.close()


@pytest.fixture
async def hub_token(hub: RunningMock) -> str:
    return await token_for(hub)
