"""The stream: replay, changes, heartbeats, numbering and closes (section 9)."""

from __future__ import annotations

import json
from typing import Any

import aiohttp
import pytest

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
    # 7.6: the boundary carries the news; no zone message is owed.
    assert not [m for m in stream.messages if m.get("t") == "zone" and m["n"] > replay[-1]["n"]]
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert common["common"]["crev"] == boundary["crev"]
    z4 = next(z for z in common["zones"] if z["id"] == "z4")
    assert next(c for c in z4["constraints"] if c["kind"] == "fan")["enum"] == ["low", "high"]
    await http.close()
    await stream.close()


async def common_bytes(mock: RunningMock, token: str) -> bytes:
    """The static read exactly as served."""
    async with (
        aiohttp.ClientSession() as session,
        session.get(
            mock.url + "/api/v1/common", headers={"Authorization": f"Bearer {token}"}
        ) as resp,
    ):
        assert resp.status == 200
        return await resp.read()


async def test_readings_leave_the_static_read_alone(hub: RunningMock, hub_token: str) -> None:
    """S31: a change in a reading never changes the static read's bytes."""
    before = await common_bytes(hub, hub_token)
    http = Http(hub)
    for unit, key, value in (
        (4, "mode", "heat"),
        (4, "mode", "fan"),  # a mode with no setpoint
        (4, "target_temp", "23.5"),
        (4, "intake_temp", "19.0"),
        (4, "filter_sign", "OFF"),
        (8, "mode", "auto_cool"),
        (6, "fan", "high"),
    ):
        await http.hook("obs", {"unit": unit, "key": key, "value": value})
    await http.hook("reach", {"unit": 2, "reach": "unreachable"})  # not z1's shown unit
    await http.hook("reach", {"unit": 4, "reach": "unreachable"})  # z4 shows no one now
    hub.controller.units[4].obs["filter_sign"].time -= 3600.0  # the sign grows old
    await http.close()
    after = await common_bytes(hub, hub_token)
    assert after == before
    common = json.loads(after)
    sp = next(c for c in common["units"][3]["constraints"] if c["kind"] == "setpoint")
    assert sp["available"] is True  # S10: any mode's range is known
    assert "range" not in sp
    fr = next(c for c in common["units"][3]["constraints"] if c["kind"] == "filter_reset")
    assert fr["available"] is True  # S12: a sign of any age
    assert check_common(common) == []


@pytest.fixture
def mixed_contexts(hub: RunningMock) -> RunningMock:
    """The hub with a shared indoor/outdoor key and two outdoor series."""
    controller = hub.controller
    controller.add_described(51, "pipe_temp", True)
    for addr in (51, 52):
        controller.add_described(
            addr,
            "compressor_temp",
            True,
            {
                "name": "Compressor temperature",
                "unit": "°C",
                "kind": "number",
                "quantity": "temperature",
            },
        )
    controller.set_reading_name(1, "pipe_temp", "Gas pipe temperature")
    controller.set_reading_name(51, "pipe_temp", "Liquid pipe temperature")
    return hub


async def test_unit_metadata_types(mixed_contexts: RunningMock) -> None:
    doc = mixed_contexts.controller.common()
    indoor = doc["units"][0]["readings"]
    assert check_common(doc) == []
    indoor[0]["name"] = 7
    assert check_common(doc)
    del indoor[0]["name"]
    indoor[0]["presentation"] = []
    assert check_common(doc)


async def test_unit_label_override(mixed_contexts: RunningMock, hub_token: str) -> None:
    """S33: a newly identified series changes a unit label once, an observation never does."""
    mock = mixed_contexts
    stream = await Stream(mock, hub_token).open()
    replay = await stream.replay()
    before = await common_bytes(mock, hub_token)
    mock.controller.set_reading(51, "compressor_temp", "42.5")
    await stream.until(is_t("obs", key="compressor_temp"))
    assert await common_bytes(mock, hub_token) == before
    mock.controller.set_reading_name(51, "compressor_temp", "Compressor surface temperature")
    boundary = await stream.until(
        lambda m: m["t"] == "boundary" and m["crev"] != replay[-1]["crev"]
    )
    after = await common_bytes(mock, hub_token)
    doc = json.loads(after)
    assert check_common(doc) == []
    assert doc["common"]["crev"] == boundary["crev"]
    assert doc["readings"] == json.loads(before)["readings"]
    labels = {
        (u["addr"], row["key"]): row.get("name")
        for u in doc["units"]
        for row in u.get("readings", [])
    }
    assert labels[1, "pipe_temp"] == "Gas pipe temperature"
    assert labels[51, "pipe_temp"] == "Liquid pipe temperature"
    assert labels[51, "compressor_temp"] == "Compressor surface temperature"
    assert labels[52, "compressor_temp"] is None
    mock.controller.set_reading_name(51, "compressor_temp", "Compressor surface temperature")
    assert await common_bytes(mock, hub_token) == after
    await stream.close()


async def test_a_configuration_change_changes_the_bytes_and_crev(
    hub: RunningMock, hub_token: str
) -> None:
    before = await common_bytes(hub, hub_token)
    http = Http(hub)
    element = {"kind": "vane", "available": True, "basis": "test", "enum": ["auto", "swing"]}
    await http.hook("constraint", {"target": "unit", "id": 4, "element": element})
    await http.close()
    after = await common_bytes(hub, hub_token)
    assert after != before
    assert json.loads(after)["common"]["crev"] != json.loads(before)["common"]["crev"]


async def test_a_mixed_zone_follows_its_shown_unit(hub: RunningMock, hub_token: str) -> None:
    """S32: z1's lead has a horizontal vane, its other members do not. When the
    lead is unreachable the zone shows unit 2, its constraints change, and
    `crev` with them."""
    stream = await Stream(hub, hub_token).open()
    replay = await stream.replay()
    crev = replay[-1]["crev"]
    common = await common_of(hub, hub_token)

    def z1_hvane(doc: dict[str, Any]) -> tuple[bool, list[str] | None]:
        z1 = next(z for z in doc["zones"] if z["id"] == "z1")
        element = next(c for c in z1["constraints"] if c["kind"] == "hvane")
        return element["available"], element["enum"]

    assert z1_hvane(common) == (True, ["stopped", "swing"])  # unit 1's
    http = Http(hub)
    await http.hook("reach", {"unit": 1, "reach": "unreachable"})
    zone = await stream.until(is_t("zone", id="z1"))
    assert zone["shown"] == 2
    boundary = await stream.until(lambda m: m.get("t") == "boundary" and m["crev"] != crev)
    common = await common_of(hub, hub_token)
    assert common["common"] == {"version": 1, "crev": boundary["crev"]}
    assert z1_hvane(common) == (False, None)  # unit 2's
    await http.hook("reach", {"unit": 1, "reach": "reachable"})
    await http.close()
    await stream.close()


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


def unit_of(common: dict[str, Any], addr: int) -> dict[str, Any]:
    unit: dict[str, Any] = next(u for u in common["units"] if u["addr"] == addr)
    return unit


async def test_described_readings_travel_as_obs(hub: RunningMock, hub_token: str) -> None:
    """7.7: the static read describes keys; their values are ordinary obs
    messages, and a key with no value yet has none."""
    common: dict[str, Any] = await common_of(hub, hub_token)
    described = {d["key"]: d for d in common["readings"]}
    assert described["pressure_high"]["unit"] == "MPa"
    north = unit_of(common, 51)
    assert {"key": "lev1", "polled": False} in north["readings"]
    assert "readings" not in unit_of(common, 6)  # a unit with none
    stream = await Stream(hub, hub_token).open()
    replay = await stream.replay()
    keys = {m["key"] for m in replay if m["t"] == "obs" and m["unit"] == 51}
    assert {"pressure_high", "op_stage", "defrost"} <= keys
    assert "oil_recovery" not in keys  # polled, no value yet
    assert check_capture(replay, len(replay) - 1, common) == [
        "stream: no heartbeat boundary within the wait"
    ]
    await stream.close()


async def test_polled_flip_and_added_key_move_crev(hub: RunningMock, hub_token: str) -> None:
    """7.7 rule 1: detailed polling and a new key change the document and
    crev; the boundary carries the news at once."""
    stream = await Stream(hub, hub_token).open()
    replay = await stream.replay()
    crev = replay[-1]["crev"]
    http = Http(hub, hub_token)

    assert (await http.hook("reading/polled", {"unit": 51, "key": "lev1", "polled": True}))[
        "crev"
    ] != crev
    boundary = await stream.until(is_t("boundary"))
    assert boundary["crev"] != crev
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert {"key": "lev1", "polled": True} in unit_of(common, 51)["readings"]

    description = {
        "name": "Gas pipe temperature",
        "kind": "number",
        "unit": "°C",
        "quantity": "temperature",
    }
    await http.hook(
        "reading/add",
        {"unit": 6, "key": "gas_pipe_temp", "polled": False, "description": description},
    )
    await http.hook("reading/add", {"unit": 4, "key": "gas_pipe_temp"})  # described already
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert unit_of(common, 6)["readings"] == [{"key": "gas_pipe_temp", "polled": False}]
    assert {"key": "gas_pipe_temp", "polled": True} in unit_of(common, 4)["readings"]
    assert [d["key"] for d in common["readings"]].count("gas_pipe_temp") == 1
    assert check_common(common) == []

    # A key leaves a unit; its description goes with the last unit that had it.
    await http.hook("reading/remove", {"unit": 6, "key": "gas_pipe_temp"})
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert "gas_pipe_temp" in [d["key"] for d in common["readings"]]
    await http.hook("reading/remove", {"unit": 4, "key": "gas_pipe_temp"})
    _status, common, _ = await http.call("GET", "/api/v1/common")
    assert "gas_pipe_temp" not in [d["key"] for d in common["readings"]]
    assert unit_of(common, 6)["readings"] == []
    await http.close()
    await stream.close()


async def test_reading_hooks_on_a_controller_without_descriptions(single: RunningMock) -> None:
    """The one-unit fixture sends no `readings`; a hook can still add one."""
    http = Http(single)
    common = await common_of(single, None)
    assert "readings" not in common
    status, _body, _ = await http.call(
        "POST", "/_mock/reading/polled", {"unit": 1, "key": "nothing"}, bearer=False
    )
    assert status == 400
    status, _body, _ = await http.call(
        "POST", "/_mock/reading/add", {"unit": 1, "key": "nothing"}, bearer=False
    )
    assert status == 400  # no description to add
    description = {
        "name": "Pipe temperature",
        "kind": "number",
        "unit": "°C",
        "quantity": "temperature",
    }
    await http.hook("reading/add", {"unit": 1, "key": "pipe_temp", "description": description})
    common = await common_of(single, None)
    assert common["readings"] == [{"key": "pipe_temp", **description}]
    await http.close()
