"""The optional read of the controller's health (contract section 6.1)."""

from __future__ import annotations

from serin_mock import RunningMock

from .helpers import Http, token_for

DEVICE = "/api/v1/device"


async def test_hub_serves_its_health(hub: RunningMock, hub_token: str) -> None:
    hub.controller.hold_uptime()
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
    # The test's own clock, so that no value depends on how long it ran.
    ctrl = hub.controller
    now = ctrl.health_since = 1000.0
    ctrl.uptime_clock = lambda: now
    now += 90.5  # ninety seconds pass, and a part of the next
    _, body, _ = await http.call("GET", DEVICE)
    assert body["uptime_s"] == 86490
    restarted = {"uptime_s": 4, "reset_reason": "sw", "wifi": {"rssi_dbm": None}}
    await http.hook("health", {"health": restarted})
    _, body, _ = await http.call("GET", DEVICE)
    assert body == restarted
    now += 7.25
    _, body, _ = await http.call("GET", DEVICE)
    assert body["uptime_s"] == 11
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


async def test_a_held_uptime_moves_only_when_the_test_moves_it(
    hub: RunningMock, hub_token: str
) -> None:
    """`hold_uptime()` takes the clock away: seconds that pass in the test
    change no answer. A test moves the uptime with `health_since`."""
    http = Http(hub, hub_token)
    ctrl = hub.controller
    now = ctrl.health_since = 1000.0
    ctrl.uptime_clock = lambda: now
    now += 3.5  # a slow start of the test
    ctrl.hold_uptime()
    now += 3600.5  # and a slow test: the held clock does not follow
    _, body, _ = await http.call("GET", DEVICE)
    assert body["uptime_s"] == 86400
    ctrl.health_since -= 60
    _, body, _ = await http.call("GET", DEVICE)
    assert body["uptime_s"] == 86460
    await http.hook("health", {"health": {"uptime_s": 4}})
    _, body, _ = await http.call("GET", DEVICE)
    await http.close()
    assert body == {"uptime_s": 4}
