"""The optional read of the controller's health (contract section 6.1)."""

from __future__ import annotations

from serin_mock import RunningMock

from .helpers import Http, token_for

DEVICE = "/api/v1/device"


async def test_hub_serves_its_health(hub: RunningMock, hub_token: str) -> None:
    http = Http(hub, hub_token)
    status, body, headers = await http.call("GET", DEVICE)
    await http.close()
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert body == {"uptime_s": 86400, "reset_reason": "poweron", "wifi": {"rssi_dbm": -58}}


async def test_health_needs_read_scope(hub: RunningMock) -> None:
    anonymous = Http(hub)
    status, _, headers = await anonymous.call("GET", DEVICE)
    await anonymous.close()
    assert status == 401
    assert headers["WWW-Authenticate"] == "Bearer"
    control_only = Http(hub, await token_for(hub, scopes="control"))
    status, body, _ = await control_only.call("GET", DEVICE)
    await control_only.close()
    assert status == 403
    assert body["type"].endswith(":insufficient-scope")
    assert body["required_scope"] == "read"


async def test_a_controller_without_the_route_answers_404(single: RunningMock) -> None:
    http = Http(single)
    status, body, _ = await http.call("GET", DEVICE)
    await http.close()
    assert status == 404
    assert body["status"] == 404


async def test_uptime_counts_on_and_a_restart_starts_it_again(
    hub: RunningMock, hub_token: str
) -> None:
    http = Http(hub, hub_token)
    hub.controller.health_since -= 90  # ninety seconds pass
    _, body, _ = await http.call("GET", DEVICE)
    assert 86490 <= body["uptime_s"] <= 86492
    restarted = {"uptime_s": 4, "reset_reason": "sw", "wifi": {"rssi_dbm": None}}
    await http.hook("health", {"health": restarted})
    _, body, _ = await http.call("GET", DEVICE)
    assert body == restarted
    # A controller that sends only some members.
    await http.hook("health", {"health": {"reset_reason": "panic"}})
    _, body, _ = await http.call("GET", DEVICE)
    assert body == {"reset_reason": "panic"}
    await http.hook("health", {"health": None})
    status, _, _ = await http.call("GET", DEVICE)
    await http.close()
    assert status == 404


async def test_health_unavailable_is_503_with_retry_after(hub: RunningMock, hub_token: str) -> None:
    http = Http(hub, hub_token)
    await http.hook("health", {"unavailable": True})
    status, body, headers = await http.call("GET", DEVICE)
    assert status == 503
    assert body["type"].endswith(":device-unavailable")
    assert headers["Retry-After"] == "5"
    await http.hook("health", {"unavailable": False})
    status, _, _ = await http.call("GET", DEVICE)
    await http.close()
    assert status == 200
