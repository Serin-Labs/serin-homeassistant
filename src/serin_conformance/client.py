"""The suite's own minimal client: one HTTP request at a time, and one stream.

Deliberately small and separate from the future library, so the suite
checks a host against the contract text rather than against a client.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import aiohttp

JSON = dict[str, Any]
SUBPROTOCOL = "serin.v1"


@dataclass
class Target:
    """The host under test."""

    label: str
    base_url: str  # http://host[:port]
    token: str | None = None
    is_mock: bool = False
    # Filled by the suite as it learns them.
    txt: dict[str, str] | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def ws_url(self) -> str:
        return "ws" + self.base_url[len("http") :] + "/api/v1/stream"


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: Any
    text: str


def _session() -> aiohttp.ClientSession:
    # limit=1: never two requests open to the controller at once (section 2).
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=1),
        timeout=aiohttp.ClientTimeout(total=30),
    )


async def request(
    target: Target,
    method: str,
    path: str,
    *,
    credential: bool = True,
    body: JSON | None = None,
) -> Answer:
    headers = {}
    if credential and target.token:
        headers["Authorization"] = f"Bearer {target.token}"
    async with (
        _session() as session,
        session.request(
            method,
            target.base_url + path,
            headers=headers,
            data=None if body is None else json.dumps(body),
        ) as resp,
    ):
        text = await resp.text()
        try:
            parsed: Any = json.loads(text) if text else None
        except ValueError:
            parsed = None
        return Answer(resp.status, dict(resp.headers), parsed, text)


@dataclass
class Capture:
    """What a fresh attach received."""

    messages: list[JSON] = field(default_factory=list)
    replay_end_index: int | None = None
    close_code: int | None = None
    close_reason: str = ""
    subprotocol: str | None = None
    error: str | None = None
    elapsed_s: float = 0.0

    def kinds(self) -> list[str]:
        return [str(m.get("t")) for m in self.messages]


class Stream:
    """One stream connection, read as it arrives."""

    def __init__(self, target: Target) -> None:
        self.target = target
        self.session: aiohttp.ClientSession | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.capture = Capture()

    async def __aenter__(self) -> Stream:
        self.session = aiohttp.ClientSession()
        headers = {}
        if self.target.token:
            headers["Authorization"] = f"Bearer {self.target.token}"
        self.ws = await self.session.ws_connect(
            self.target.ws_url, protocols=(SUBPROTOCOL,), headers=headers, autoping=True
        )
        self.capture.subprotocol = self.ws.protocol
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        if self.session is not None:
            await self.session.close()

    async def next(self, timeout: float) -> JSON | None:
        """The next message, or None when the stream closed or timed out."""
        assert self.ws is not None
        try:
            msg = await self.ws.receive(timeout=timeout)
        except TimeoutError:
            return None
        if msg.type == aiohttp.WSMsgType.TEXT:
            try:
                parsed = json.loads(msg.data)
            except ValueError:
                self.capture.error = f"not JSON: {msg.data[:80]!r}"
                return None
            if not isinstance(parsed, dict):
                self.capture.error = f"not an object: {msg.data[:80]!r}"
                return None
            self.capture.messages.append(parsed)
            return parsed
        if msg.type == aiohttp.WSMsgType.CLOSE:
            # The close frame's own code: ws.close_code can read 1006 when the
            # controller drops the connection before the client replies.
            self.capture.close_code = int(msg.data)
            self.capture.close_reason = str(msg.extra or "")
            return None
        if msg.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            self.capture.close_code = self.ws.close_code
            return None
        if msg.type == aiohttp.WSMsgType.ERROR:
            self.capture.error = str(self.ws.exception())
            return None
        self.capture.error = f"unexpected frame type {msg.type}"
        return None

    async def until(self, predicate: Any, timeout: float) -> JSON | None:
        """Read until a message satisfies `predicate`, or the time runs out."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            msg = await self.next(left)
            if msg is None:
                return None
            if predicate(msg):
                return msg


async def attach_and_capture(target: Target, heartbeat_timeout: float) -> Capture:
    """A fresh attach, read to `replay_end`, then to the first heartbeat."""
    started = time.monotonic()
    try:
        async with Stream(target) as stream:
            end = await stream.until(
                lambda m: m.get("t") == "boundary" and m.get("phase") == "replay_end",
                timeout=60.0,
            )
            if end is not None:
                stream.capture.replay_end_index = len(stream.capture.messages) - 1
                await stream.until(
                    lambda m: m.get("t") == "boundary" and m.get("phase") == "heartbeat",
                    timeout=heartbeat_timeout,
                )
            capture = stream.capture
    except (aiohttp.ClientError, OSError) as err:
        capture = Capture(error=f"could not attach: {err}")
    capture.elapsed_s = time.monotonic() - started
    return capture


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run one coroutine to completion from a synchronous test."""
    return asyncio.run(coro)
