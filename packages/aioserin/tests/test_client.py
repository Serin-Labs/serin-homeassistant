"""The HTTP side: probe, token flow, static read, revocation, issue clear and
error answers (contract sections 4, 5, 7, 11)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp
import pytest
from aiohttp import web

import serin_mock.state
from aioserin import (
    AuthMode,
    SerinApiError,
    SerinAuthenticationError,
    SerinBadCredentialsError,
    SerinClient,
    SerinConnectionError,
    SerinDraftVersionError,
    SerinHostNotRecognizedError,
    SerinIdentityMismatchError,
    SerinInsufficientScopeError,
    SerinNotCommonApiError,
    SerinPasswordRequiredError,
    SerinProtocolError,
    SerinRateLimitedError,
    SerinTimeoutError,
    SerinTokenNameInUseError,
    SerinTokenStoreFullError,
    SerinUnavailableError,
    SerinVersionError,
)
from serin_mock import RunningMock
from support import HUB_ID, HUB_PASSWORD, SINGLE_ID, MockFactory, Server, client_for, free_port

TOKEN_NAME = "ha-c0ffee00"


def login_posts(mock: RunningMock) -> int:
    return sum(1 for line in mock.server.stats.log if line == "POST /api/v1/auth/login")


# ----- the probe (4.3) ----------------------------------------------------------


async def test_probe_token_mode(session: aiohttp.ClientSession, hub: RunningMock) -> None:
    probe = await client_for(session, hub).probe()
    assert probe.auth is AuthMode.TOKEN
    assert probe.common is None


async def test_probe_none_mode_reads_the_document(
    session: aiohttp.ClientSession, single: RunningMock
) -> None:
    probe = await client_for(session, single).probe()
    assert probe.auth is AuthMode.NONE
    assert probe.common is not None
    assert probe.common.device.device_id == SINGLE_ID


async def test_probe_a_host_that_is_not_a_controller(session: aiohttp.ClientSession) -> None:
    async def not_found(request: web.Request) -> web.Response:
        return web.Response(status=404, text="no")

    async def no_bearer(request: web.Request) -> web.Response:
        return web.Response(status=401, headers={"WWW-Authenticate": "Basic"})

    async def junk(request: web.Request) -> web.Response:
        return web.json_response({"hello": "world"})

    for handler in (not_found, no_bearer, junk):
        app = web.Application()
        app.router.add_get("/api/v1/common", handler)
        async with Server(app) as server:
            with pytest.raises(SerinNotCommonApiError):
                await server.client(session).probe()


async def test_probe_with_nothing_listening(session: aiohttp.ClientSession) -> None:
    client = SerinClient(session, "127.0.0.1", port=free_port())
    with pytest.raises(SerinConnectionError):
        await client.probe()


async def test_probe_of_a_draft(
    session: aiohttp.ClientSession, make_mock: MockFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serin_mock.state, "COMMON_VERSION", 0)
    mock = await make_mock("single")
    with pytest.raises(SerinDraftVersionError):
        await client_for(session, mock).probe()


# ----- the token flow (5.2) -----------------------------------------------------


async def test_token_flow_with_a_password(session: aiohttp.ClientSession, hub: RunningMock) -> None:
    client = client_for(session, hub)
    with pytest.raises(SerinPasswordRequiredError):
        await client.obtain_token(TOKEN_NAME)
    minted = await client.obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert minted.name == TOKEN_NAME
    assert minted.scopes == "read respond control"
    assert client.token == minted.value
    assert minted.value not in repr(minted)
    token = hub.server.auth.tokens[TOKEN_NAME]
    assert token.scopes == frozenset({"read", "respond", "control"})
    assert not hub.server.auth.sessions  # step 4: signed out
    document = await client.get_common(expected_id=HUB_ID)
    assert document.name == "Example House"


async def test_wrong_password_is_tried_once(
    session: aiohttp.ClientSession, hub: RunningMock
) -> None:
    client = client_for(session, hub)
    with pytest.raises(SerinBadCredentialsError) as err:
        await client.obtain_token(TOKEN_NAME, "wrong")
    assert err.value.status == 401
    assert login_posts(hub) == 2  # the empty probe and one password
    assert client.token is None
    assert not hub.server.auth.sessions


async def test_rate_limit(session: aiohttp.ClientSession, hub: RunningMock) -> None:
    client = client_for(session, hub)
    for _ in range(5):
        with pytest.raises(SerinBadCredentialsError):
            await client.obtain_token(TOKEN_NAME, "wrong")
    with pytest.raises(SerinRateLimitedError) as err:
        await client.obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert err.value.retry_after is not None
    assert err.value.retry_after > 0
    assert err.value.slug == "rate-limited"


async def test_name_in_use_deletes_exactly_that_token(
    session: aiohttp.ClientSession, hub: RunningMock
) -> None:
    auth = hub.server.auth
    auth.mint(TOKEN_NAME, frozenset({"read"}), 0)
    other = auth.mint("ha-other000", frozenset({"read"}), 0)
    client = client_for(session, hub)
    minted = await client.obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert auth.tokens[TOKEN_NAME].value == minted.value
    assert auth.tokens["ha-other000"] is other  # R4: no other token deleted
    assert not auth.sessions


async def test_name_in_use_twice_is_an_error(
    session: aiohttp.ClientSession, hub: RunningMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = hub.server.auth
    auth.mint(TOKEN_NAME, frozenset({"read"}), 0)
    monkeypatch.setattr(auth, "revoke", lambda name: None)  # the delete leaves it in place
    with pytest.raises(SerinTokenNameInUseError):
        await client_for(session, hub).obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert not auth.sessions  # S4: signed out after a failed mint


async def test_token_flow_branches_on_a_scripted_server(session: aiohttp.ClientSession) -> None:
    """409, then 404 on the delete, then 201; and a sign-out that fails."""
    seen: list[str] = []
    mints = 0

    async def login(request: web.Request) -> web.Response:
        seen.append("login")
        response = web.json_response({"csrf": "c", "client": "x", "password_set": False})
        response.set_cookie("serin_sid", "s1")
        return response

    async def tokens(request: web.Request) -> web.Response:
        nonlocal mints
        assert request.cookies.get("serin_sid") == "s1"
        assert request.headers["X-Serin-CSRF"] == "c"
        assert "Authorization" not in request.headers
        mints += 1
        seen.append("mint")
        if mints == 1:
            return problem(409, "token-name-in-use")
        return web.json_response({"value": "v" * 64}, status=201)

    async def delete(request: web.Request) -> web.Response:
        seen.append(f"delete {request.match_info['name']}")
        return problem(404, "no-such-token")

    async def logout(request: web.Request) -> web.Response:
        seen.append("logout")
        return problem(500, None)

    app = web.Application()
    app.router.add_post("/api/v1/auth/login", login)
    app.router.add_post("/api/v1/tokens", tokens)
    app.router.add_delete("/api/v1/tokens/{name}", delete)
    app.router.add_post("/api/v1/auth/logout", logout)
    async with Server(app) as server:
        client = server.client(session, token="stale")
        minted = await client.obtain_token(TOKEN_NAME)
    assert minted.value == "v" * 64
    assert minted.name == TOKEN_NAME
    assert minted.scopes == "read respond control"
    assert seen == ["login", "mint", f"delete {TOKEN_NAME}", "mint", "logout"]


def problem(status: int, slug: str | None, **extra: Any) -> web.Response:
    body = {"type": f"tag:example.invalid,2026:x:{slug}" if slug else "about:blank",
            "title": "t", "status": status, **extra}  # fmt: skip
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return web.Response(
        status=status,
        text=json.dumps(body),
        content_type="application/problem+json",
        headers=headers,
    )


async def test_token_flow_errors_on_a_scripted_server(session: aiohttp.ClientSession) -> None:
    script: dict[str, web.Response] = {}

    async def login(request: web.Request) -> web.Response:
        return script.get("login") or web.Response(status=400)

    async def tokens(request: web.Request) -> web.Response:
        return script["tokens"]

    async def delete(request: web.Request) -> web.Response:
        return script["delete"]

    async def logout(request: web.Request) -> web.Response:
        raise ConnectionResetError

    def session_ok() -> web.Response:
        response = web.json_response({"csrf": "c"})
        response.set_cookie("serin_sid", "s1")
        return response

    app = web.Application()
    app.router.add_post("/api/v1/auth/login", login)
    app.router.add_post("/api/v1/tokens", tokens)
    app.router.add_delete("/api/v1/tokens/{name}", delete)
    app.router.add_post("/api/v1/auth/logout", logout)
    async with Server(app) as server:
        client = server.client(session)
        with pytest.raises(ValueError, match="token name"):
            await client.obtain_token("bad name")

        script["login"] = problem(421, "host-not-recognized")
        with pytest.raises(SerinHostNotRecognizedError):
            await client.obtain_token(TOKEN_NAME)

        script["login"] = problem(503, "temporary-reduced-capacity")
        with pytest.raises(SerinUnavailableError):
            await client.obtain_token(TOKEN_NAME)

        script["login"] = web.json_response({"csrf": "c"})  # no cookie
        with pytest.raises(SerinProtocolError):
            await client.obtain_token(TOKEN_NAME)

        script["login"] = session_ok()
        script["tokens"] = problem(409, "token-name-in-use")
        script["delete"] = problem(403, "insufficient-scope", required_scope="admin")
        with pytest.raises(SerinInsufficientScopeError) as scope:
            await client.obtain_token(TOKEN_NAME)
        assert scope.value.required_scope == "admin"

        script["login"] = session_ok()
        script["tokens"] = problem(507, "token-store-full")
        with pytest.raises(SerinTokenStoreFullError):
            await client.obtain_token(TOKEN_NAME)

        script["login"] = session_ok()
        script["tokens"] = web.json_response({"name": TOKEN_NAME}, status=201)
        with pytest.raises(SerinProtocolError):
            await client.obtain_token(TOKEN_NAME)

        script["login"] = session_ok()
        script["tokens"] = problem(400, "invalid-token-scopes", why="x")
        with pytest.raises(SerinApiError) as api:
            await client.obtain_token(TOKEN_NAME)
        assert api.value.slug == "invalid-token-scopes"
        assert api.value.problem is not None
        assert api.value.problem["why"] == "x"


async def test_token_store_full_on_the_mock(
    session: aiohttp.ClientSession, hub: RunningMock
) -> None:
    for i in range(8):
        hub.server.auth.mint(f"t{i}", frozenset({"read"}), 0)
    with pytest.raises(SerinTokenStoreFullError):
        await client_for(session, hub).obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert not hub.server.auth.sessions  # S4


async def test_password_free_controller_in_mode_token(
    session: aiohttp.ClientSession, make_mock: MockFactory
) -> None:
    mock = await make_mock("hub", password=None)
    client = client_for(session, mock)
    minted = await client.obtain_token(TOKEN_NAME, "ignored")
    assert minted.value
    assert login_posts(mock) == 1  # 200 on the empty sign-in: no password sent


async def test_host_not_recognized(make_mock: MockFactory) -> None:
    mock = await make_mock("hub", password=None)
    async with aiohttp.ClientSession() as session:
        client = SerinClient(session, "localhost", port=mock.port)
        with pytest.raises(SerinHostNotRecognizedError):
            await client.obtain_token(TOKEN_NAME)


async def test_unsafe_cookie_jar_is_left_clean(hub: RunningMock) -> None:
    jar = aiohttp.CookieJar(unsafe=True)
    async with aiohttp.ClientSession(cookie_jar=jar) as session:
        await client_for(session, hub).obtain_token(TOKEN_NAME, HUB_PASSWORD)
        assert all(cookie.key != "serin_sid" for cookie in jar)


# ----- the static read, revocation, errors --------------------------------------


async def test_identity_and_version_checks(
    session: aiohttp.ClientSession, hub: RunningMock, hub_client: SerinClient
) -> None:
    with pytest.raises(SerinIdentityMismatchError) as err:
        await hub_client.get_common(expected_id="02c0ffee9999")
    assert err.value.actual == HUB_ID
    strict = client_for(session, hub, token=hub_client.token, min_version=2)
    with pytest.raises(SerinVersionError) as version:
        await strict.get_common()
    assert not isinstance(version.value, SerinDraftVersionError)
    assert version.value.version == 1
    assert version.value.minimum == 2


async def test_draft_version_after_the_token(
    hub_client: SerinClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serin_mock.state, "COMMON_VERSION", 0)
    with pytest.raises(SerinDraftVersionError):
        await hub_client.get_common()


async def test_bad_token_and_missing_scope(
    session: aiohttp.ClientSession, hub: RunningMock
) -> None:
    with pytest.raises(SerinAuthenticationError) as err:
        await client_for(session, hub, token="nope").get_common()
    assert err.value.status == 401
    read_only = hub.server.auth.mint("ro", frozenset({"read"}), 0)
    client = client_for(session, hub, token=read_only.value)
    with pytest.raises(SerinInsufficientScopeError) as scope:
        await client.clear_issue("unit_fault_recorded", 7)
    assert scope.value.required_scope == "respond"


async def test_revoke_own_token(session: aiohttp.ClientSession, hub: RunningMock) -> None:
    client = client_for(session, hub)
    minted = await client.obtain_token(TOKEN_NAME, HUB_PASSWORD)
    assert await client.revoke_token() is True
    assert client.token is None
    assert TOKEN_NAME not in hub.server.auth.tokens
    assert await client.revoke_token() is False  # nothing to revoke
    client.token = minted.value
    assert await client.revoke_token() is False  # 401: no longer held
    assert client.token is None


async def test_revoke_errors_on_a_scripted_server(session: aiohttp.ClientSession) -> None:
    async def revoke(request: web.Request) -> web.Response:
        return problem(403, "token-required")

    app = web.Application()
    app.router.add_delete("/api/v1/token", revoke)
    async with Server(app) as server:
        with pytest.raises(SerinApiError) as err:
            await server.client(session, token="t").revoke_token()
    assert err.value.slug == "token-required"


async def test_mode_none_needs_no_token(
    session: aiohttp.ClientSession, single: RunningMock
) -> None:
    client = client_for(session, single)
    assert await client.revoke_token() is False
    document = await client.get_common(expected_id=SINGLE_ID)
    assert document.zones["z1"].lead == 1


async def test_clear_issue(session: aiohttp.ClientSession, hub_client: SerinClient) -> None:
    seq = await hub_client.clear_issue("unit_fault_recorded", 7)
    assert isinstance(seq, int)
    with pytest.raises(SerinApiError) as wrong:
        await hub_client.clear_issue("unit_fault_recorded", 7)
    assert wrong.value.slug == "wrong-state"
    with pytest.raises(SerinApiError) as illegal:
        await hub_client.clear_issue("unit_unreachable", 5)
    assert illegal.value.slug == "verb-not-legal"
    with pytest.raises(SerinApiError) as missing:
        await hub_client.clear_issue("no_such_def", 1)
    assert missing.value.slug == "no-such-condition"
    assert missing.value.status == 404


async def test_request_timeout(session: aiohttp.ClientSession) -> None:
    async def slow(request: web.Request) -> web.Response:
        await asyncio.sleep(2)
        return web.Response()

    app = web.Application()
    app.router.add_get("/api/v1/common", slow)
    async with Server(app) as server:
        with pytest.raises(SerinTimeoutError):
            await server.client(session, request_timeout=0.2).probe()


async def test_one_request_at_a_time(
    session: aiohttp.ClientSession, make_mock: MockFactory
) -> None:
    mock = await make_mock("single", request_delay_s=0.05)
    client = client_for(session, mock)
    await asyncio.gather(*(client.get_common() for _ in range(5)))
    assert mock.server.stats.max_parallel == 1  # section 2
