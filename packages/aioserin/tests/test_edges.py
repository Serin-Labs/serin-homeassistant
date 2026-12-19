"""Edge cases: answers and failures the mock does not give on its own."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

import aioserin
from aioserin import (
    CommonDocument,
    SerinClient,
    SerinCommandTimeoutError,
    SerinConnectionError,
    SerinProtocolError,
    SerinRateLimitedError,
)
from support import ControllerFactory, MockFactory, Server, client_for, free_port, hook

PACKAGE = Path(__file__).resolve().parents[1]


def test_package_metadata() -> None:
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]
    assert project["name"] == "aioserin"
    assert project["version"] == aioserin.__version__ == "0.1.0"
    assert project["license"] == "Apache-2.0"
    assert (PACKAGE / "src" / "aioserin" / "py.typed").exists()
    assert "Apache License" in (PACKAGE / "LICENSE").read_text()
    assert len(set(aioserin.__all__)) == len(aioserin.__all__)
    assert all(hasattr(aioserin, name) for name in aioserin.__all__)


async def test_stream_handshake_with_nothing_listening(session: aiohttp.ClientSession) -> None:
    client = SerinClient(session, "127.0.0.1", port=free_port())
    with pytest.raises(SerinConnectionError):
        await client.ws_connect()


def test_outdoor_constraints_absent_or_wrong() -> None:
    base: dict[str, Any] = {
        "common": {"version": 1, "crev": 1},
        "device": {
            "device_id": "02c0ffee00aa",
            "model": "m",
            "fw_version": None,
            "update": {"state": "unknown", "available_version": None},
        },
        "name": "n",
        "units": [{"addr": 51, "equipment_id": 51, "cls": "O", "zone_id": None}],
        "zones": [],
    }
    document = CommonDocument.parse(base)
    assert len(document.units[51].constraints) == 0  # S8: absent is []
    assert document.device.fw_version is None
    base["units"][0]["constraints"] = {}
    with pytest.raises(SerinProtocolError):
        CommonDocument.parse(base)


async def test_rate_limit_without_a_readable_retry_after(session: aiohttp.ClientSession) -> None:
    headers: list[dict[str, str]] = [{}, {"Retry-After": "soon"}]

    async def login(request: web.Request) -> web.Response:
        body = await request.read()
        if not body:
            return web.Response(status=400)
        return web.Response(status=429, headers=headers.pop(0), text="busy")

    app = web.Application()
    app.router.add_post("/api/v1/auth/login", login)
    async with Server(app) as server:
        client = server.client(session)
        for _ in range(2):
            with pytest.raises(SerinRateLimitedError) as err:
                await client.obtain_token("ha-c0ffee00", "pw")
            assert err.value.retry_after is None
            assert err.value.slug is None


async def test_failed_read_back_at_the_deadline(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", command_delay_s=2.0)
    controller, _ = await make_controller(client_for(session, mock), outcome_timeout=0.2)

    async def broken(*args: Any, **kw: Any) -> Any:
        raise SerinConnectionError("read-back failed")

    controller.client.get_zone_command = broken  # type: ignore[method-assign]
    with pytest.raises(SerinCommandTimeoutError) as err:
        await controller.set_fan("z1", "low")
    assert isinstance(err.value.__cause__, SerinConnectionError)


async def test_stop_while_a_command_waits(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", command_delay_s=2.0)
    controller, _ = await make_controller(client_for(session, mock))
    task = asyncio.create_task(controller.set_fan("z1", "low"))
    await asyncio.sleep(0.2)
    await controller.stop()
    with pytest.raises(SerinCommandTimeoutError):
        await asyncio.wait_for(task, 5)  # not the 25 s wait


async def test_problem_without_json(session: aiohttp.ClientSession) -> None:
    async def common(request: web.Request) -> web.Response:
        return web.Response(status=500, text="<html>oops</html>")

    app = web.Application()
    app.router.add_get("/api/v1/common", common)
    async with Server(app) as server:
        with pytest.raises(aioserin.SerinApiError) as err:
            await server.client(session).get_common()
    assert err.value.status == 500
    assert err.value.slug is None
    assert err.value.problem is None


async def test_unparsable_common_after_the_token(session: aiohttp.ClientSession) -> None:
    async def common(request: web.Request) -> web.Response:
        return web.Response(text=json.dumps({"common": {"version": 1}}))

    app = web.Application()
    app.router.add_get("/api/v1/common", common)
    async with Server(app) as server:
        with pytest.raises(SerinProtocolError):
            await server.client(session).get_common()


async def test_stream_ws_url_carries_no_query(
    session: aiohttp.ClientSession, single: Any, make_controller: ControllerFactory
) -> None:
    client = client_for(session, single)
    assert client.stream_url.query_string == ""
    assert str(client.stream_url).startswith("ws://127.0.0.1:")
    assert client.session is session
    controller, events = await make_controller(client)
    await hook(session, single, "obs", {"unit": 1, "key": "fault", "value": "E6"})
    await events.wait_for(lambda e: e.message is not None and e.message.raw.get("key") == "fault")
    fault = controller.state.reading(1, "fault")
    assert fault is not None
    assert fault.value == "E6"
