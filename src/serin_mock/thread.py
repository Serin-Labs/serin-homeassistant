"""Run a mock controller on its own event loop in a background thread, for
synchronous callers such as the conformance suite."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from .server import RunningMock, start_mock


class MockThread:
    def __init__(self, fixture: str = "hub", **options: Any) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        future = asyncio.run_coroutine_threadsafe(start_mock(fixture, **options), self.loop)
        self.mock: RunningMock = future.result(timeout=10)

    @property
    def url(self) -> str:
        return self.mock.url

    def call[T](self, fn: Callable[[RunningMock], T]) -> T:
        """Run `fn(mock)` on the mock's loop and return its result."""
        result: Future[T] = Future()

        def run() -> None:
            try:
                result.set_result(fn(self.mock))
            except BaseException as err:  # pragma: no cover - passed to the caller
                result.set_exception(err)

        self.loop.call_soon_threadsafe(run)
        return result.result(timeout=10)

    def stop(self) -> None:
        asyncio.run_coroutine_threadsafe(self.mock.close(), self.loop).result(timeout=10)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=10)
        self.loop.close()
