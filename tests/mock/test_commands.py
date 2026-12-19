"""Commands, outcomes and issues (contract sections 10 and 11)."""

from __future__ import annotations

import asyncio
from typing import Any

from serin_mock import RunningMock, start_mock

from .helpers import JSON, Http, Stream, is_t, rid


class Session:
    """A stream and a client on one mock, with the latest admission prefix."""

    def __init__(self, mock: RunningMock, token: str | None) -> None:
        self.mock = mock
        self.stream = Stream(mock, token)
        self.http = Http(mock, token)
        self.adm = ""

    async def __aenter__(self) -> Session:
        await self.stream.open()
        replay = await self.stream.replay()
        self.adm = replay[-1]["adm"]
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.close()
        await self.stream.close()

    async def send(self, zone: str, kind: str, value: str) -> tuple[int, Any, str]:
        request_id = rid(self.adm)
        status, body, _ = await self.http.call(
            "POST",
            f"/api/v1/zones/{zone}/commands",
            {"request_id": request_id, "kind": kind, "value": value},
        )
        return status, body, request_id

    async def outcome(self, request_id: str) -> JSON:
        return await self.stream.until(
            lambda m: m["t"] in ("command", "refused") and m["request_id"] == request_id
        )


async def test_setpoint_is_confirmed_then_the_reading_follows(
    hub: RunningMock, hub_token: str
) -> None:
    async with Session(hub, hub_token) as s:
        status, body, request_id = await s.send("z4", "setpoint", "23.5")
        assert status == 202
        assert body == {"request_id": request_id, "zone_id": "z4", "pending": True}
        outcome = await s.outcome(request_id)
        assert outcome["t"] == "command"
        assert (outcome["outcome"], outcome["ns_reason"]) == ("confirmed", "none")
        assert (outcome["confirmed"], outcome["targeted"]) == (1, 1)
        reading = await s.stream.until(is_t("obs", unit=4, key="target_temp"))
        assert reading["value"] == "23.5"
        # Read back (10.7), and a repeat of the same id writes nothing again.
        status, back, _ = await s.http.call("GET", f"/api/v1/zones/z4/commands/{request_id}")
        assert status == 200
        assert back["outcome"] == "confirmed"
        status, again, _ = await s.http.call(
            "POST",
            "/api/v1/zones/z4/commands",
            {"request_id": request_id, "kind": "setpoint", "value": "23.5"},
        )
        assert (status, again["replayed"]) == (200, True)
        status, _, _ = await s.http.call(
            "POST",
            "/api/v1/zones/z4/commands",
            {"request_id": request_id, "kind": "setpoint", "value": "24.0"},
        )
        assert status == 422


async def test_values_the_zone_cannot_take_are_refused_bad_arg(
    hub: RunningMock, hub_token: str
) -> None:
    cases = [
        ("z4", "fan", "turbo"),  # not in the enum: never replaced by another value
        ("z4", "setpoint", "22.3"),  # off the 0.5 grid
        ("z4", "setpoint", "35.0"),  # outside cool's range
        ("z16", "setpoint", "22.0"),  # fan mode: unspecified (R6); the mock refuses it
        ("z6", "mode", "heat"),  # a cooling-only unit
    ]
    async with Session(hub, hub_token) as s:
        for zone, kind, value in cases:
            status, _, request_id = await s.send(zone, kind, value)
            assert status == 202, (zone, kind, value)
            outcome = await s.outcome(request_id)
            assert outcome["t"] == "refused", (zone, kind, value)
            assert (outcome["outcome"], outcome["ns_reason"]) == ("not_sent", "bad_arg")


async def test_unknown_kind_is_answered_at_once_and_streamed(
    hub: RunningMock, hub_token: str
) -> None:
    async with Session(hub, hub_token) as s:
        status, body, request_id = await s.send("z4", "test_run", "on")
        assert status == 200
        assert (body["outcome"], body["ns_reason"]) == ("not_sent", "unsupported")
        outcome = await s.outcome(request_id)  # S23: also on the stream
        assert outcome["t"] == "refused"


async def test_mode_to_an_off_zone_powers_it_on_first(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        _, _, request_id = await s.send("z7", "mode", "cool")
        assert (await s.outcome(request_id))["outcome"] == "confirmed"
        power = await s.stream.until(is_t("obs", unit=7, key="power"))
        mode = await s.stream.until(is_t("obs", unit=7, key="mode"))
        assert (power["value"], mode["value"]) == ("on", "cool")


async def test_zone_members_skip_a_kind_they_lack(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        _, _, request_id = await s.send("z1", "hvane", "stopped")  # only unit 2 has hvane
        outcome = await s.outcome(request_id)
        assert (outcome["outcome"], outcome["confirmed"], outcome["targeted"]) == (
            "confirmed", 1, 1,
        )  # fmt: skip
        _, back, _ = await s.http.call("GET", f"/api/v1/zones/z1/commands/{request_id}")
        assert [m["outcome"] for m in back["members"]] == ["confirmed", "skipped", "skipped"]


async def test_unreachable_zone_is_refused_unreachable(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        _, _, request_id = await s.send("z5", "power", "off")
        outcome = await s.outcome(request_id)
        assert (outcome["t"], outcome["ns_reason"], outcome["targeted"]) == (
            "refused", "unreachable", 1,
        )  # fmt: skip


async def test_unconfirmed_changes_no_reading(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        await s.http.hook("unconfirm-next")
        _, _, request_id = await s.send("z4", "fan", "high")
        outcome = await s.outcome(request_id)
        assert (outcome["t"], outcome["outcome"]) == ("command", "unconfirmed")
        await asyncio.sleep(0.2)
        assert not [m for m in s.stream.messages[-3:] if m.get("key") == "fan"]


async def test_second_command_while_one_runs_is_busy(hub_token: str, hub: RunningMock) -> None:
    hub.controller.command_delay_s = 0.5
    async with Session(hub, hub_token) as s:
        status, _, first = await s.send("z4", "power", "off")
        assert status == 202
        status, body, second = await s.send("z8", "power", "on")
        assert status == 409
        assert body["type"].endswith(":command-busy")
        status, _, _ = await s.http.call("GET", f"/api/v1/zones/z8/commands/{second}")
        assert status == 404  # never admitted
        await s.outcome(first)
        status, _, _ = await s.send("z8", "power", "on")
        assert status == 202


async def test_retired_generation_is_stale(single: RunningMock) -> None:
    async with Session(single, None) as s:
        old = s.adm
        await s.http.hook("generation/roll")
        status, body, _ = await s.http.call(
            "POST",
            "/api/v1/zones/z1/commands",
            {"request_id": rid(old), "kind": "power", "value": "on"},
        )
        assert status == 409
        assert body["type"].endswith(":stale-request-id")


async def test_malformed_and_unknown(single: RunningMock) -> None:
    http = Http(single)
    status, _, _ = await http.call("POST", "/api/v1/zones/z1/commands", {"kind": "power"})
    assert status == 400
    status, _, _ = await http.call(
        "POST",
        "/api/v1/zones/z1/commands",
        {"request_id": "not-an-id", "kind": "power", "value": "on"},
    )
    assert status == 400
    status, body, _ = await http.call(
        "POST",
        "/api/v1/zones/z9/commands",
        {"request_id": "0" * 16 + "-00000001-" + "0" * 16, "kind": "power", "value": "on"},
    )
    assert status == 404
    assert body["type"].endswith(":no-such-zone")
    await http.close()


async def post_band(s: Session, heat: object, cool: object) -> tuple[int, Any, str]:
    request_id = rid(s.adm)
    status, body, _ = await s.http.call(
        "POST",
        "/api/v1/zones/z1/commands",
        {"request_id": request_id, "kind": "setpoint_band", "value": {"heat": heat, "cool": cool}},
    )
    return status, body, request_id


async def test_setpoint_band_writes_both_in_one_command(single: RunningMock) -> None:
    """Owner ruling R2: one command, one outcome, both readings."""
    async with Session(single, None) as s:
        status, _, request_id = await post_band(s, "19.5", "25")
        assert status == 202
        outcome = await s.outcome(request_id)
        assert (outcome["outcome"], outcome["value"]) == (
            "confirmed",
            {"heat": "19.5", "cool": "25"},
        )
        heat = await s.stream.until(is_t("obs", key="target_temp_heat"))
        cool = await s.stream.until(is_t("obs", key="target_temp_cool"))
        assert (heat["value"], cool["value"]) == ("19.5", "25.0")
        # S29: the same two numbers repeat the request; others reuse its id.
        status, again, _ = await s.http.call(
            "POST",
            "/api/v1/zones/z1/commands",
            {"request_id": request_id, "kind": "setpoint_band",
             "value": {"heat": "19.50", "cool": "25.0"}},
        )  # fmt: skip
        assert (status, again["replayed"]) == (200, True)
        status, _, _ = await s.http.call(
            "POST",
            "/api/v1/zones/z1/commands",
            {"request_id": request_id, "kind": "setpoint_band",
             "value": {"heat": "20.0", "cool": "25.0"}},
        )  # fmt: skip
        assert status == 422


async def test_setpoint_band_refusals(single: RunningMock) -> None:
    async with Session(single, None) as s:
        for heat, cool in (("25.0", "24.0"), ("20.2", "24.0"), ("8.0", "24.0"), ("20.0", "32.0")):
            status, _, request_id = await post_band(s, heat, cool)
            assert status == 202
            outcome = await s.outcome(request_id)
            assert (outcome["outcome"], outcome["ns_reason"]) == ("not_sent", "bad_arg"), (
                heat,
                cool,
            )
        _, _, equal = await post_band(s, "22.0", "22.0")  # heat equal to cool is accepted
        assert (await s.outcome(equal))["outcome"] == "confirmed"
        malformed: list[object] = [
            "20.0",
            {"heat": 20.0, "cool": 24.0},  # numbers, not text (R8)
            {"heat": "20.0"},
            {"heat": "20,0", "cool": "24.0"},
            {"heat": "2e1", "cool": "24.0"},
        ]
        for value in malformed:
            status, body, _ = await s.http.call(
                "POST",
                "/api/v1/zones/z1/commands",
                {"request_id": rid(s.adm), "kind": "setpoint_band", "value": value},
            )
            assert status == 400, value
            assert body["type"].endswith(":malformed-body")


async def test_retired_kinds_are_unsupported(single: RunningMock) -> None:
    async with Session(single, None) as s:
        status, body, _ = await s.send("z1", "setpoint_heat", "21.0")
        assert (status, body["ns_reason"]) == (200, "unsupported")


async def unit_command(s: Session, addr: int, kind: str, value: str) -> tuple[int, Any, str]:
    request_id = rid(s.adm)
    status, body, _ = await s.http.call(
        "POST",
        f"/api/v1/units/{addr}/commands",
        {"request_id": request_id, "kind": kind, "value": value},
    )
    return status, body, request_id


async def read_back(s: Session, request_id: str, query: str) -> tuple[int, Any]:
    status, body, _ = await s.http.call("GET", f"/api/v1/commands/{request_id}?{query}")
    return status, body


async def test_filter_reset_is_a_unit_command(hub: RunningMock, hub_token: str) -> None:
    """Owner ruling R3, and the route as serin-multi built it (10.8)."""
    s_hub = hub
    s_hub.controller.command_delay_s = 0.3
    async with Session(hub, hub_token) as s:
        _, common, _ = await s.http.call("GET", "/api/v1/common")
        z4 = next(z for z in common["zones"] if z["id"] == "z4")
        assert "filter_reset" not in {c["kind"] for c in z4["constraints"]}
        units = {u["addr"]: u for u in common["units"]}
        for addr in (1, 4):  # a clear sign and a lit one: both reported, both available
            element = next(c for c in units[addr]["constraints"] if c["kind"] == "filter_reset")
            assert element["available"] is True

        status, body, _ = await s.send("z4", "filter_reset", "confirmed")
        assert (status, body["ns_reason"]) == (200, "unsupported")  # not a zone kind

        status, body, request_id = await unit_command(s, 4, "filter_reset", "confirmed")
        assert (status, body) == (202, {"request_id": request_id, "pending": True})
        query = "unit=4&kind=filter_reset&value=confirmed"
        status, body = await read_back(s, request_id, query)
        assert (status, body) == (202, {"request_id": request_id, "pending": True})
        outcome = await s.outcome(request_id)
        assert (outcome["t"], outcome["outcome"], outcome["unit"], outcome["kind"]) == (
            "command", "confirmed", 4, "filter_reset",
        )  # fmt: skip
        assert not {"zone_id", "confirmed", "targeted"} & set(outcome)  # 9.9
        sign = await s.stream.until(is_t("obs", unit=4, key="filter_sign"))
        assert sign["value"].lower() == "off"
        status, body = await read_back(s, request_id, query)
        assert status == 200
        assert (body["outcome"], body["ns_reason"], body["replayed"]) == ("confirmed", "none", True)
        assert not {"zone_id", "kind", "value", "confirmed", "targeted"} & set(body)
        status, body = await read_back(s, request_id, "unit=5&kind=filter_reset&value=confirmed")
        assert (status, body["type"].rsplit(":", 1)[1]) == (422, "request-id-reused")
        status, _ = await read_back(s, request_id, "unit=4&kind=filter_reset")
        assert status == 400
        _, after, _ = await s.http.call("GET", "/api/v1/common")
        assert after["common"]["crev"] == common["common"]["crev"]  # S12

        # The sign is clear now and still current: the gate lets a reset through.
        _, _, again = await unit_command(s, 4, "filter_reset", "confirmed")
        assert (await s.outcome(again))["outcome"] == "confirmed"


async def test_unit_route_gate_and_refusals(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        # Unit 5 is unreachable with old readings: the static read offers the
        # reset (it reports a sign, S12), but no current sign, so the gate refuses.
        _, common, _ = await s.http.call("GET", "/api/v1/common")
        unit5 = next(u for u in common["units"] if u["addr"] == 5)
        element = next(c for c in unit5["constraints"] if c["kind"] == "filter_reset")
        assert element["available"] is True
        _, _, stale = await unit_command(s, 5, "filter_reset", "confirmed")
        assert (await s.outcome(stale))["ns_reason"] == "unsupported"
        # Not refused on reachability: a current sign on an unreachable unit is sent,
        # and no re-read confirms it.
        await s.http.hook("reach", {"unit": 1, "reach": "unreachable"})
        _, _, unreachable = await unit_command(s, 1, "filter_reset", "confirmed")
        assert (await s.outcome(unreachable))["outcome"] == "unconfirmed"
        await s.http.hook("reach", {"unit": 1, "reach": "reachable"})
        _, _, bad = await unit_command(s, 2, "filter_reset", "yes")
        assert (await s.outcome(bad))["outcome"] == "not_sent"
        status, body, other = await unit_command(s, 1, "power", "on")
        assert (status, body["outcome"], body["ns_reason"]) == (200, "not_sent", "unsupported")
        assert (await s.outcome(other))["outcome"] == "not_sent"  # S23
        for addr in (51, 99):  # an outdoor unit, no unit: no 404, the gate answers
            status, _, request_id = await unit_command(s, addr, "filter_reset", "confirmed")
            assert status == 202
            assert (await s.outcome(request_id))["ns_reason"] == "unsupported"
        status, _, _ = await unit_command(s, 300, "filter_reset", "confirmed")
        assert status == 400


async def test_unit_and_zone_commands_share_one_slot(hub: RunningMock, hub_token: str) -> None:
    hub.controller.command_delay_s = 0.5
    async with Session(hub, hub_token) as s:
        status, _, first = await unit_command(s, 4, "filter_reset", "confirmed")
        assert status == 202
        status, body, _ = await s.send("z8", "power", "on")
        assert (status, body["type"].rsplit(":", 1)[1]) == (409, "command-busy")
        await s.outcome(first)


async def test_clearing_a_fault(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        # The fault on unit 7 (equipment identity 107): the subject is the addr (S28).
        status, body, _ = await s.http.call(
            "POST", "/api/v1/conditions/unit_fault_recorded/107/clear"
        )
        assert (status, body["type"].rsplit(":", 1)[1]) == (404, "no-such-condition")
        status, body, _ = await s.http.call(
            "POST", "/api/v1/conditions/unit_fault_recorded/7/clear"
        )
        assert (status, body["cleared"]) == (200, True)
        cond = await s.stream.until(is_t("cond", subject=7))
        assert cond["state"] == "cleared"
        status, body, _ = await s.http.call(
            "POST", "/api/v1/conditions/unit_fault_recorded/7/clear"
        )
        assert (status, body["type"].rsplit(":", 1)[1]) == (409, "wrong-state")
        status, body, _ = await s.http.call("POST", "/api/v1/conditions/unit_unreachable/5/clear")
        assert (status, body["type"].rsplit(":", 1)[1]) == (409, "verb-not-legal")


async def test_mock_counts_parallel_requests() -> None:
    """The mock serves one request at a time and records a client that overlaps."""
    mock = await start_mock("single", request_delay_s=0.1)
    clients = [Http(mock) for _ in range(3)]
    await asyncio.gather(*(c.call("GET", "/api/v1/common") for c in clients))
    stats = await clients[0].call("GET", "/_mock/stats", bearer=False)
    for c in clients:
        await c.close()
    await mock.close()
    assert stats[1]["max_parallel"] >= 2


async def outcome_or_read_back(
    s: Session, request_id: str, read_back_path: str, wait_s: float
) -> JSON:
    """What a client does (S23, 10.6): wait for the stream, then read by id."""
    try:
        return await s.stream.until(
            lambda m: m["t"] in ("command", "refused") and m["request_id"] == request_id,
            timeout=wait_s,
        )
    except TimeoutError, AssertionError:
        status, body, _ = await s.http.call("GET", read_back_path)
        assert status == 200, body
        result: JSON = body
        return result


async def test_a_skipped_refusal_is_recovered_by_id(hub: RunningMock, hub_token: str) -> None:
    """`refused` is at most once; the read-back still has the outcome (S23)."""
    async with Session(hub, hub_token) as s:
        await s.http.hook("stream/drop-refused", {"count": 2})
        _, _, zone_rid = await s.send("z4", "fan", "turbo")  # ends bad_arg, no frame
        zone = await outcome_or_read_back(
            s, zone_rid, f"/api/v1/zones/z4/commands/{zone_rid}", wait_s=1.0
        )
        assert (zone["outcome"], zone["ns_reason"]) == ("not_sent", "bad_arg")
        assert "t" not in zone  # it came from the read-back, not the stream

        _, body, unit_rid = await unit_command(s, 4, "power", "on")  # refused at once
        assert body["ns_reason"] == "unsupported"
        unit = await outcome_or_read_back(
            s, unit_rid, f"/api/v1/commands/{unit_rid}?unit=4&kind=power&value=on", wait_s=1.0
        )
        assert (unit["outcome"], unit["ns_reason"]) == ("not_sent", "unsupported")
        assert "t" not in unit

        # The ring has room again: the next refusal reaches the stream, with no ctr.
        _, _, third = await s.send("z4", "fan", "turbo")
        message = await s.outcome(third)
        assert message["t"] == "refused"
        assert "ctr" not in message


async def test_command_messages_carry_ctr(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        _, _, first = await s.send("z4", "power", "on")
        a = await s.outcome(first)
        _, _, second = await s.send("z4", "power", "on")
        b = await s.outcome(second)
        assert (a["t"], b["t"]) == ("command", "command")
        assert b["ctr"] == a["ctr"] + 1
