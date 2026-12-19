"""Helpers of the tests: mock controllers from ``src/serin_mock`` on
loopback, and clients of them. No test reaches a host other than 127.0.0.1."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from aiohttp import web

from aioserin import Event, EventType, SerinClient, SerinController
from serin_mock import RunningMock

HUB_PASSWORD = "correct-horse-battery"
HUB_ID = "02c0ffee0001"
SINGLE_ID = "02c0ffee0002"

type MockFactory = Callable[..., Awaitable[RunningMock]]


def client_for(session: aiohttp.ClientSession, mock: RunningMock, **kw: Any) -> SerinClient:
    return SerinClient(session, mock.host, port=mock.port, **kw)


async def hook(
    session: aiohttp.ClientSession, mock: RunningMock, name: str, body: Any = None
) -> Any:
    """A mock test hook (``POST /_mock/<name>``)."""
    async with session.post(f"{mock.url}/_mock/{name}", json=body or {}) as resp:
        assert resp.status == 200, await resp.text()
        return await resp.json()


class Recorder:
    """Collects a controller's events."""

    def __init__(self) -> None:
        self.events: list[Event] = []
        self._changed = asyncio.Event()

    def __call__(self, event: Event) -> None:
        self.events.append(event)
        self._changed.set()

    def count(self, kind: EventType) -> int:
        return sum(1 for e in self.events if e.type is kind)

    async def wait_for(
        self, predicate: Callable[[Event], bool], timeout: float = 5.0, *, start: int = 0
    ) -> Event:
        async def loop() -> Event:
            seen = start
            while True:
                for event in self.events[seen:]:
                    if predicate(event):
                        return event
                seen = len(self.events)
                self._changed.clear()
                await self._changed.wait()

        return await asyncio.wait_for(loop(), timeout)

    async def wait_count(self, kind: EventType, count: int, timeout: float = 5.0) -> None:
        async def loop() -> None:
            while self.count(kind) < count:
                self._changed.clear()
                await self._changed.wait()

        await asyncio.wait_for(loop(), timeout)


type ControllerFactory = Callable[..., Awaitable[tuple[SerinController, Recorder]]]


class Server:
    """A small aiohttp server on loopback, for answers the mock never gives."""

    def __init__(self, app: web.Application) -> None:
        self.app = app
        self.runner = web.AppRunner(app, handle_signals=False, shutdown_timeout=0.5)
        self.host = "127.0.0.1"
        self.port = 0

    async def __aenter__(self) -> Server:
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.host, 0)
        await site.start()
        server: Any = site._server
        self.port = int(server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.runner.cleanup()

    def client(self, session: aiohttp.ClientSession, **kw: Any) -> SerinClient:
        return SerinClient(session, self.host, port=self.port, **kw)


def free_port() -> int:
    """A loopback port nothing listens on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
