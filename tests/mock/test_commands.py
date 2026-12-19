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
        ("z16", "setpoint", "22.0"),  # fan mode takes no setpoint (S10)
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
        _, _, request_id = await s.send("z1", "hvane", "stopped")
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


async def test_dual_setpoints(single: RunningMock) -> None:
    async with Session(single, None) as s:
        _, _, ok_id = await s.send("z1", "setpoint_heat", "21.0")
        assert (await s.outcome(ok_id))["outcome"] == "confirmed"
        _, _, crossing = await s.send("z1", "setpoint_heat", "25.0")  # above cool's 24.0
        outcome = await s.outcome(crossing)
        assert (outcome["outcome"], outcome["ns_reason"]) == ("not_sent", "bad_arg")


async def test_filter_reset_and_clearing_a_fault(hub: RunningMock, hub_token: str) -> None:
    async with Session(hub, hub_token) as s:
        _, _, request_id = await s.send("z4", "filter_reset", "confirmed")
        assert (await s.outcome(request_id))["outcome"] == "confirmed"
        sign = await s.stream.until(is_t("obs", unit=4, key="filter_sign"))
        assert sign["value"].lower() == "off"
        # The fault on unit 7 has equipment identity 107 (S28).
        status, body, _ = await s.http.call(
            "POST", "/api/v1/conditions/unit_fault_recorded/107/clear"
        )
        assert (status, body["cleared"]) == (200, True)
        cond = await s.stream.until(is_t("cond", subject=107))
        assert cond["state"] == "cleared"
        status, body, _ = await s.http.call(
            "POST", "/api/v1/conditions/unit_fault_recorded/107/clear"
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
