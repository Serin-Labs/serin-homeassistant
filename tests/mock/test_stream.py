"""The stream: replay, changes, heartbeats, numbering and closes (section 9)."""

from __future__ import annotations

import aiohttp

from serin_conformance.checks import check_capture, check_common
from serin_mock import RunningMock, start_mock

from .helpers import Http, Stream, is_t, token_for


async def common_of(mock: RunningMock, token: str | None) -> dict[str, object]:
    http = Http(mock, token)
    status, body, _ = await http.call("GET", "/api/v1/common")
    await http.close()
    assert status == 200
    result: dict[str, object] = body
    return result


async def test_replay_then_heartbeats_conform(hub: RunningMock, hub_token: str) -> None:
    common = await common_of(hub, hub_token)
    assert check_common(common) == []
    stream = await Stream(hub, hub_token).open()
    replay = await stream.replay()
    await stream.until(is_t("boundary", phase="heartbeat"))
    await stream.until(is_t("boundary", phase="heartbeat"))
    await stream.close()
    assert stream.ws is not None
    assert stream.ws.protocol == "serin.v1"
    assert check_capture(stream.messages, len(replay) - 1, common) == []
    kinds = [m["t"] for m in replay]
    assert kinds[0] == "device"
    assert kinds.count("unit") == 20
    assert kinds.count("zone") == 12
    end = replay[-1]
    assert end["adm"].count("-") == 2
    assert end["bus"] == "up"


async def test_one_unit_replay_conforms(single: RunningMock) -> None:
    common = await common_of(single, None)
    assert check_common(common) == []
    stream = await Stream(single).open()
    replay = await stream.replay()
    await stream.until(is_t("boundary", phase="heartbeat"))
    await stream.close()
    assert check_capture(stream.messages, len(replay) - 1, common) == []
    keys = {m["key"] for m in replay if m["t"] == "obs"}
    assert {"ambient_temp", "compressor_hz", "target_temp_heat", "power_w"} <= keys


async def test_a_reading_change_follows_the_replay(single: RunningMock) -> None:
    stream = await Stream(single).open()
    await stream.replay()
    http = Http(single)
    await http.hook("obs", {"unit": 1, "key": "intake_temp", "value": "22.0"})
    msg = await stream.until(is_t("obs", key="intake_temp"))
    assert msg["value"] == "22.0"
    await http.close()
    await stream.close()


async def test_unreachable_unit(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub)
    await http.hook("reach", {"unit": 1, "reach": "unreachable"})
    unit = await stream.until(is_t("unit", addr=1))
    assert unit["reach"] == "unreachable"
    assert unit["climate_action"] is None
    obs = await stream.until(is_t("obs", unit=1))
    assert obs["status"] == "down"
    zone = await stream.until(is_t("zone", id="z1"))
    assert zone["shown"] == 2  # the lead is unreachable: the lowest reachable member
    cond = await stream.until(is_t("cond", subject=1))
    assert (cond["def"], cond["state"]) == ("unit_unreachable", "present")
    await http.hook("reach", {"unit": 1, "reach": "reachable"})
    cond = await stream.until(is_t("cond", subject=1))
    assert cond["state"] == "cleared"
    await http.close()
    await stream.close()


async def test_constraint_change_moves_crev_at_once(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    replay = await stream.replay()
    before = replay[-1]["crev"]
    http = Http(hub, hub_token)
    element = {"kind": "fan", "available": True, "basis": "test", "enum": ["low", "high"]}
    await http.hook("constraint", {"target": "zone", "id": "z4", "element": element})
    boundary = await stream.until(is_t("boundary"))
    assert boundary["crev"] != before
    zone = await stream.until(is_t("zone", id="z4"))
    assert zone["crev"] == boundary["crev"]
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert common["common"]["crev"] == boundary["crev"]
    z4 = next(z for z in common["zones"] if z["id"] == "z4")
    assert next(c for c in z4["constraints"] if c["kind"] == "fan")["enum"] == ["low", "high"]
    await http.close()
    await stream.close()


async def test_mode_change_does_not_move_crev(hub: RunningMock, hub_token: str) -> None:
    """S12: members that follow the current mode do not move crev."""
    http = Http(hub, hub_token)
    _, before, _ = await http.call("GET", "/api/v1/common")
    await http.hook("obs", {"unit": 4, "key": "mode", "value": "heat"})
    _, after, _ = await http.call("GET", "/api/v1/common")
    await http.close()
    assert before["common"]["crev"] == after["common"]["crev"]
    sp = next(
        c
        for z in after["zones"]
        if z["id"] == "z4"
        for c in z["constraints"]
        if c["kind"] == "setpoint"
    )
    assert sp["range"] == {"min": 17.0, "max": 28.0, "step": 0.5}  # heat's range now
    assert sp["available"] is True


async def test_setpoint_available_follows_the_current_mode(hub: RunningMock) -> None:
    """S10: `available` means the current mode's range is known; `ranges` stays."""
    http = Http(hub)
    await http.hook("obs", {"unit": 4, "key": "mode", "value": "fan"})
    token = await token_for(hub)
    reader = Http(hub, token)
    _, common, _ = await reader.call("GET", "/api/v1/common")
    await reader.close()
    await http.close()
    z4 = next(z for z in common["zones"] if z["id"] == "z4")
    sp = next(c for c in z4["constraints"] if c["kind"] == "setpoint")
    assert (sp["available"], sp["range"]) == (False, None)
    assert sp["ranges"]["heat"] == {"min": 17.0, "max": 28.0}
    assert check_common(common) == []


async def test_update_offer_sends_device_and_crev(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub)
    await http.hook("update", {"available_version": "1.6.0"})
    device = await stream.until(is_t("device"))
    assert device["update"] == {"state": "available", "available_version": "1.6.0"}
    await stream.until(is_t("boundary"))
    await http.close()
    await stream.close()


async def test_generation_roll_sends_a_boundary_with_the_new_prefix(single: RunningMock) -> None:
    stream = await Stream(single).open()
    replay = await stream.replay()
    http = Http(single)
    rolled = await http.hook("generation/roll")
    boundary = await stream.until(is_t("boundary"))
    assert boundary["adm"] == rolled["adm"] != replay[-1]["adm"]
    await http.close()
    await stream.close()


async def test_bus_down(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub)
    await http.hook("bus", {"bus": "down"})
    boundary = await stream.until(is_t("boundary"))
    assert boundary["bus"] == "down"
    cond = await stream.until(is_t("cond", subject=0))
    assert cond["def"] == "bus_down"
    await stream.until(is_t("unit", addr=52, reach="unreachable"))
    await http.close()
    await stream.close()


async def test_drop_is_a_close_without_a_frame(single: RunningMock) -> None:
    stream = await Stream(single).open()
    await stream.replay()
    http = Http(single)
    await http.hook("stream/drop")
    assert stream.ws is not None
    msg = await stream.ws.receive(timeout=3)
    assert msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE)
    assert stream.close_code in (None, 1006)
    await http.close()
    await stream.close()


async def test_skip_hook_leaves_a_gap_in_n(single: RunningMock) -> None:
    stream = await Stream(single).open()
    replay = await stream.replay()
    http = Http(single)
    await http.hook("stream/skip")
    await http.hook("obs", {"unit": 1, "key": "intake_temp", "value": "23.0"})
    msg = await stream.until(is_t("obs", key="intake_temp"))
    assert msg["n"] == replay[-1]["n"] + 2
    await http.close()
    await stream.close()


async def test_closes_for_misuse_and_capacity(hub: RunningMock, hub_token: str) -> None:
    query = await Stream(hub, hub_token, query="?epoch=1").open()
    assert await query.next() is None
    assert query.close_code == 1008  # S14
    await query.close()

    talk = await Stream(hub, hub_token).open()
    await talk.replay()
    assert talk.ws is not None
    await talk.ws.send_str('{"bus_activity":true}')  # accepted and ignored (S15)
    await talk.ws.send_str('{"view":"home"}')
    while await talk.next(2.0) is not None:
        pass
    assert talk.close_code == 1008
    await talk.close()

    second = await token_for(hub)
    held = [await Stream(hub, hub_token).open(), await Stream(hub, second).open()]
    for s in held:
        await s.replay()
    third = await Stream(hub, hub_token).open()
    assert await third.next() is None
    assert third.close_code == 1013
    for s in [*held, third]:
        await s.close()


async def test_plain_get_of_the_stream_is_426() -> None:
    mock = await start_mock("single")
    http = Http(mock)
    status, _, _ = await http.call("GET", "/api/v1/stream")
    await http.close()
    await mock.close()
    assert status == 426


async def test_fault_hook_raises_the_issue_with_its_code(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub)
    await http.hook("fault", {"unit": 8, "code": "6602"})
    reading = await stream.until(is_t("obs", unit=8, key="fault"))
    cond = await stream.until(is_t("cond", subject=8))
    assert reading["value"] == "6602"
    assert (cond["def"], cond["state"], cond["fault_code"]) == (
        "unit_fault_recorded",
        "present",
        "6602",
    )
    await http.close()
    await stream.close()


async def test_password_hook_ends_token_streams(hub: RunningMock, hub_token: str) -> None:
    stream = await Stream(hub, hub_token).open()
    await stream.replay()
    http = Http(hub)
    await http.hook("password", {"password": "another-long-phrase"})
    while await stream.next(2.0) is not None:
        pass
    assert stream.close_code == 4002
    assert await http.login("another-long-phrase") == 200
    await http.close()
    await stream.close()
