"""Authentication modes, the token steps and their refusals (contract section 5)."""

from __future__ import annotations

import asyncio
import json

from serin_mock import RunningMock, start_mock

from .helpers import HUB_PASSWORD, Http, Stream, token_for


async def test_probe_without_credential_is_401_bearer_in_token_mode(hub: RunningMock) -> None:
    http = Http(hub)
    status, body, headers = await http.call("GET", "/api/v1/common")
    await http.close()
    assert status == 401
    assert headers["WWW-Authenticate"] == "Bearer"
    assert headers["Content-Type"].startswith("application/problem+json")
    assert "device" not in body  # the 401 names nothing (section 4.3)


async def test_probe_without_credential_is_200_in_mode_none(single: RunningMock) -> None:
    http = Http(single)
    status, body, _ = await http.call("GET", "/api/v1/common")
    status_login, _, _ = await http.call("POST", "/api/v1/auth/login", raw=b"")
    await http.close()
    assert status == 200
    assert body["device"]["device_id"] == "02c0ffee0002"
    assert status_login == 404  # no sign-in routes in mode none (5.5)


async def test_token_steps_with_a_password(hub: RunningMock) -> None:
    http = Http(hub)
    # Step 1: an empty attempt answers 400 and does not count toward the limit.
    for _ in range(6):
        status, _, _ = await http.call("POST", "/api/v1/auth/login", raw=b"")
        assert status == 400
    # Step 2.
    assert await http.login(HUB_PASSWORD) == 200
    # Step 3, without CSRF: refused.
    status, _, _ = await http.call(
        "POST", "/api/v1/tokens", {"name": "ha-1", "scopes": "read"},
        headers={"X-Serin-CSRF": "wrong"},
    )  # fmt: skip
    assert status == 403
    token = await http.mint()
    assert len(token) == 64
    status, body, _ = await http.call(
        "POST", "/api/v1/tokens", {"name": "ha-c0ffee00", "scopes": "read"}
    )
    assert status == 409
    assert body["type"].endswith(":token-name-in-use")
    # Step 4.
    status, _, _ = await http.call("POST", "/api/v1/auth/logout")
    assert status == 204
    status, _, _ = await http.call("POST", "/api/v1/auth/logout")
    assert status == 401
    await http.close()
    # The token reads.
    reader = Http(hub, token)
    status, body, _ = await reader.call("GET", "/api/v1/common")
    await reader.close()
    assert status == 200
    assert body["common"]["version"] == 1


async def test_wrong_password_then_the_device_wide_limit(hub: RunningMock) -> None:
    http = Http(hub)
    for _ in range(5):
        assert await http.login("wrong") == 401
    status, body, headers = await http.call(
        "POST", "/api/v1/auth/login", raw=json.dumps({"password": HUB_PASSWORD}).encode()
    )
    await http.close()
    assert status == 429
    assert body["type"].endswith(":rate-limited")
    assert int(headers["Retry-After"]) > 0


async def test_password_free_login_and_host_check() -> None:
    mock = await start_mock("hub", password=None)
    http = Http(mock)
    try:
        assert await http.login(None) == 200
        status, body, _ = await http.call(
            "POST", "/api/v1/auth/login", raw=b"", headers={"Host": "heat-pump.example"}
        )
        assert status == 421
        assert body["type"].endswith(":host-not-recognized")
    finally:
        await http.close()
        await mock.close()


async def test_self_revocation_closes_the_stream(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub, hub_token)
    status, _, _ = await http.call("DELETE", "/api/v1/token")
    assert status == 204
    status, _, headers = await http.call("GET", "/api/v1/common")
    assert status == 401
    assert headers["WWW-Authenticate"] == "Bearer"
    assert await asyncio.wait_for(_closed(stream), 3) == 4002
    await http.close()
    await stream.close()


async def _closed(stream: Stream) -> int | None:
    while await stream.next(2.0) is not None:
        pass
    return stream.close_code


async def test_self_revocation_without_a_credential_is_401(hub: RunningMock) -> None:
    http = Http(hub)
    status, _, headers = await http.call("DELETE", "/api/v1/token")
    await http.close()
    assert status == 401
    assert headers["WWW-Authenticate"] == "Bearer"


async def test_password_change_revokes_tokens_and_streams(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub, hub_token)
    await http.hook("tokens/revoke")
    assert await asyncio.wait_for(_closed(stream), 3) == 4002
    status, _, _ = await http.call("GET", "/api/v1/common")
    assert status == 401
    await http.close()
    await stream.close()


async def test_stream_without_credential_closes_4002(hub: RunningMock) -> None:
    stream = await Stream(hub).open()
    assert await stream.next() is None
    assert stream.close_code == 4002
    await stream.close()


async def test_scope_refusals(hub: RunningMock) -> None:
    token = await token_for(hub, scopes="control")
    http = Http(hub, token)
    status, body, _ = await http.call("GET", "/api/v1/common")
    await http.close()
    assert status == 403
    assert body["required_scope"] == "read"
    stream = await Stream(hub, token).open()
    assert await stream.next() is None
    assert stream.close_code == 4003
    await stream.close()


async def test_token_store_is_full_at_eight(hub: RunningMock) -> None:
    http = Http(hub)
    assert await http.login(HUB_PASSWORD) == 200
    for i in range(8):
        await http.mint(name=f"t{i}")
    status, body, _ = await http.call("POST", "/api/v1/tokens", {"name": "t9", "scopes": "read"})
    await http.close()
    assert status == 507
    assert body["type"].endswith(":token-store-full")


async def test_leftover_token_of_its_own_name_is_deleted_then_minted(
    hub: RunningMock,
) -> None:
    """Owner ruling R4: on 409 delete exactly that name with the session, mint again."""
    first = Http(hub)
    assert await first.login(HUB_PASSWORD) == 200
    old = await first.mint(name="ha-c0ffee00")
    other = await first.mint(name="phone")
    await first.close()
    stream = await Stream(hub, old).open()
    await stream.replay()

    flow = Http(hub)
    assert await flow.login(HUB_PASSWORD) == 200
    status, body, _ = await flow.call(
        "POST", "/api/v1/tokens", {"name": "ha-c0ffee00", "scopes": "read respond control"}
    )
    assert (status, body["type"].rsplit(":", 1)[1]) == (409, "token-name-in-use")
    status, _, _ = await flow.call("DELETE", "/api/v1/tokens/ha-c0ffee00")
    assert status == 204
    new = await flow.mint(name="ha-c0ffee00")
    status, body, _ = await flow.call("DELETE", "/api/v1/tokens/ha-c0ffee00x")
    assert (status, body["type"].rsplit(":", 1)[1]) == (404, "no-such-token")
    assert (await flow.call("POST", "/api/v1/auth/logout"))[0] == 204
    await flow.close()

    assert await asyncio.wait_for(_closed(stream), 3) == 4002
    await stream.close()
    for token, expected in ((old, 401), (new, 200), (other, 200)):
        reader = Http(hub, token)
        assert (await reader.call("GET", "/api/v1/common"))[0] == expected
        await reader.close()


async def test_deleting_a_token_by_name_needs_a_session(hub: RunningMock, hub_token: str) -> None:
    http = Http(hub, hub_token)  # read respond control: no admin
    status, body, _ = await http.call("DELETE", f"/api/v1/tokens/{'x'}")
    await http.close()
    assert status == 403
    assert body["required_scope"] == "admin"


async def test_self_revocation_with_a_session_is_403_token_required(hub: RunningMock) -> None:
    http = Http(hub)
    assert await http.login(HUB_PASSWORD) == 200
    status, body, headers = await http.call("DELETE", "/api/v1/token")
    await http.close()
    assert status == 403
    assert body["type"].endswith(":token-required")
    assert "WWW-Authenticate" not in headers
