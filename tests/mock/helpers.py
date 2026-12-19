"""A small async client for testing the mock."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable
from typing import Any

import aiohttp

from serin_mock import RunningMock

JSON = dict[str, Any]
HUB_PASSWORD = "correct-horse-battery"


class Http:
    """Requests to one mock, with an optional bearer token or session."""

    def __init__(self, mock: RunningMock, token: str | None = None) -> None:
        self.mock = mock
        self.token = token
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        self.csrf: str | None = None

    async def close(self) -> None:
        await self.session.close()

    async def call(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
        bearer: bool = True,
    ) -> tuple[int, Any, dict[str, str]]:
        hdrs = dict(headers or {})
        if bearer and self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if self.csrf and method != "GET":
            hdrs.setdefault("X-Serin-CSRF", self.csrf)
        data = raw if raw is not None else (None if body is None else json.dumps(body))
        async with self.session.request(
            method, self.mock.url + path, data=data, headers=hdrs
        ) as resp:
            text = await resp.text()
            parsed = json.loads(text) if text else None
            return resp.status, parsed, dict(resp.headers)

    async def hook(self, name: str, body: JSON | None = None) -> Any:
        status, parsed, _ = await self.call("POST", f"/_mock/{name}", body or {}, bearer=False)
        assert status == 200, parsed
        return parsed

    async def login(self, password: str | None = HUB_PASSWORD) -> int:
        raw = b"" if password is None else json.dumps({"password": password}).encode()
        status, body, _ = await self.call("POST", "/api/v1/auth/login", raw=raw, bearer=False)
        if status == 200:
            self.csrf = body["csrf"]
        return status

    async def mint(self, name: str = "ha-c0ffee00", scopes: str = "read respond control") -> str:
        status, body, _ = await self.call(
            "POST", "/api/v1/tokens", {"name": name, "scopes": scopes}, bearer=False
        )
        assert status == 201, body
        value: str = body["value"]
        return value


async def token_for(mock: RunningMock, scopes: str = "read respond control") -> str:
    """The token steps of contract section 5.2."""
    http = Http(mock)
    try:
        password = mock.server.auth.password
        assert await http.login(password) == 200
        token = await http.mint(scopes=scopes, name=f"t-{secrets.token_hex(4)}")
        status, _, _ = await http.call("POST", "/api/v1/auth/logout", bearer=False)
        assert status == 204
        return token
    finally:
        await http.close()


class Stream:
    """One stream connection; collects every message."""

    def __init__(self, mock: RunningMock, token: str | None = None, query: str = "") -> None:
        self.mock = mock
        self.token = token
        self.query = query
        self.messages: list[JSON] = []
        self.session = aiohttp.ClientSession()
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.close_frame: int | None = None

    async def open(self) -> Stream:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        url = self.mock.url.replace("http", "ws", 1) + "/api/v1/stream" + self.query
        self.ws = await self.session.ws_connect(url, protocols=("serin.v1",), headers=headers)
        return self

    async def close(self) -> None:
        if self.ws is not None:
            await self.ws.close()
        await self.session.close()

    async def next(self, timeout: float = 3.0) -> JSON | None:
        assert self.ws is not None
        msg = await self.ws.receive(timeout=timeout)
        if msg.type == aiohttp.WSMsgType.CLOSE:
            # The code of the close frame; ws.close_code can read 1006 when the
            # server has dropped the connection before the client's reply.
            self.close_frame = int(msg.data)
        if msg.type != aiohttp.WSMsgType.TEXT:
            return None
        parsed: JSON = json.loads(msg.data)
        self.messages.append(parsed)
        return parsed

    async def until(self, predicate: Callable[[JSON], bool], timeout: float = 3.0) -> JSON:
        async def loop() -> JSON:
            while True:
                msg = await self.next(timeout)
                if msg is None:
                    raise AssertionError(f"stream closed: {self.close_code}")
                if predicate(msg):
                    return msg

        return await asyncio.wait_for(loop(), timeout)

    async def replay(self) -> list[JSON]:
        await self.until(lambda m: m["t"] == "boundary" and m["phase"] == "replay_end")
        return list(self.messages)

    @property
    def close_code(self) -> int | None:
        if self.close_frame is not None:
            return self.close_frame
        return self.ws.close_code if self.ws else None


def rid(adm: str) -> str:
    return adm + secrets.token_hex(8)


def is_t(t: str, **members: Any) -> Callable[[JSON], bool]:
    return lambda m: m.get("t") == t and all(m.get(k) == v for k, v in members.items())
