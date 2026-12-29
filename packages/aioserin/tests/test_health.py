"""The controller's health: the optional read, its lenient model, and the
time of the last start (contract section 6.1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from aioserin import (
    START_DRIFT,
    START_TOLERANCE_S,
    ControllerHealth,
    ResetReason,
    SerinAuthenticationError,
    SerinClient,
    SerinProtocolError,
    SerinUnavailableError,
    last_start,
)
from serin_mock import RunningMock
from support import Server, client_for, hook

# ----- the read -----------------------------------------------------------------


async def test_health_of_a_controller_that_serves_it(
    hub: RunningMock, hub_client: SerinClient
) -> None:
    hub.controller.hold_uptime()  # the fixture's uptime, however long this took
    health = await hub_client.get_health()
    assert health == ControllerHealth(
        uptime_s=86400, reset_reason_word="poweron", has_wifi_signal=True, wifi_rssi_dbm=-58
    )
    assert health.reset_reason is ResetReason.POWER_ON
    assert hub.server.stats.log[-1] == "GET /api/v1/device"


async def test_no_health_from_a_controller_without_the_route(
    session: aiohttp.ClientSession, single: RunningMock
) -> None:
    """404: the controller does not serve the route, and nothing is raised."""
    assert await client_for(session, single).get_health() is None


async def test_health_follows_the_controller(
    session: aiohttp.ClientSession, hub: RunningMock, hub_client: SerinClient
) -> None:
    await hook(
        session,
        hub,
        "health",
        {"health": {"uptime_s": 4, "reset_reason": "task_wdt", "wifi": {"rssi_dbm": None}}},
    )
    health = await hub_client.get_health()
    assert health is not None
    assert health.uptime_s == 4
    assert health.reset_reason is ResetReason.TASK_WATCHDOG
    assert health.has_wifi_signal
    assert health.wifi_rssi_dbm is None


async def test_health_refusals(
    session: aiohttp.ClientSession, hub: RunningMock, hub_client: SerinClient
) -> None:
    await hook(session, hub, "health", {"unavailable": True})
    with pytest.raises(SerinUnavailableError) as unavailable:
        await hub_client.get_health()
    assert unavailable.value.slug == "device-unavailable"
    await hook(session, hub, "health", {"unavailable": False})
    assert await hub_client.get_health() is not None
    with pytest.raises(SerinAuthenticationError):
        await client_for(session, hub, token="0" * 64).get_health()


async def test_an_answer_that_is_not_an_object_raises(session: aiohttp.ClientSession) -> None:
    async def junk(request: web.Request) -> web.Response:
        return web.json_response([1, 2, 3])

    app = web.Application()
    app.router.add_get("/api/v1/device", junk)
    async with Server(app) as server:
        with pytest.raises(SerinProtocolError):
            await server.client(session).get_health()


# ----- the model ----------------------------------------------------------------


def test_every_member_is_optional() -> None:
    empty = ControllerHealth.parse({})
    assert empty == ControllerHealth(None, None, False, None)
    assert empty.reset_reason is None
    # A controller's other members are ignored (section 2).
    full = ControllerHealth.parse(
        {
            "device_id": "02c0ffee0001",
            "uptime_s": 0,
            "reset_reason": "brownout",
            "chip": {"cores": 2},
            "wifi": {"connected": True, "rssi_dbm": -71, "channel": 6},
        }
    )
    assert full == ControllerHealth(0, "brownout", True, -71)
    assert full.reset_reason is ResetReason.BROWNOUT


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"uptime_s": "86400"}, ControllerHealth(None, None, False, None)),
        ({"uptime_s": 12.5}, ControllerHealth(None, None, False, None)),
        ({"uptime_s": True}, ControllerHealth(None, None, False, None)),
        ({"uptime_s": -1}, ControllerHealth(None, None, False, None)),
        ({"reset_reason": 3}, ControllerHealth(None, None, False, None)),
        ({"reset_reason": ""}, ControllerHealth(None, None, False, None)),
        ({"wifi": "up"}, ControllerHealth(None, None, False, None)),
        ({"wifi": {}}, ControllerHealth(None, None, False, None)),
        ({"wifi": {"rssi_dbm": "-58"}}, ControllerHealth(None, None, False, None)),
        ({"wifi": {"rssi_dbm": False}}, ControllerHealth(None, None, False, None)),
        ({"wifi": {"rssi_dbm": None}}, ControllerHealth(None, None, True, None)),
    ],
)
def test_a_mistyped_member_counts_as_absent(document: Any, expected: ControllerHealth) -> None:
    assert ControllerHealth.parse(document) == expected


def test_an_unknown_reset_reason_is_unknown() -> None:
    health = ControllerHealth.parse({"reset_reason": "cosmic_ray"})
    assert health.reset_reason_word == "cosmic_ray"
    assert health.reset_reason is ResetReason.UNKNOWN
    assert ControllerHealth.parse({"reset_reason": "unknown"}).reset_reason is ResetReason.UNKNOWN
    assert {reason.value for reason in ResetReason} == {
        "poweron", "ext", "sw", "panic", "int_wdt", "task_wdt", "wdt", "brownout", "pwr_glitch",
        "cpu_lockup", "deepsleep", "sdio", "usb", "jtag", "efuse", "unknown",
    }  # fmt: skip


# ----- the time of the last start -----------------------------------------------

NOON = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def test_last_start_is_the_arrival_minus_the_uptime() -> None:
    assert last_start(NOON, 3600) == NOON - timedelta(hours=1)


def test_last_start_is_kept_from_read_to_read() -> None:
    """A minute later the uptime is 59 s or 61 s more, never exactly 60: the
    value worked out first stays."""
    first = last_start(NOON, 3600)
    kept = first
    uptime = 3600
    for minute, jitter in enumerate((1, -1, 2, 0, -2), start=1):
        new_uptime = 3600 + 60 * minute + jitter
        kept = last_start(
            NOON + timedelta(minutes=minute), new_uptime, kept=kept, kept_uptime_s=uptime
        )
        uptime = new_uptime
        assert kept == first


def test_a_lower_uptime_is_a_new_start() -> None:
    """Also when the two starts are seconds apart."""
    first = last_start(NOON, 20)
    later = NOON + timedelta(seconds=30)
    assert last_start(later, 5, kept=first, kept_uptime_s=20) == later - timedelta(seconds=5)


def test_a_far_value_is_worked_out_again() -> None:
    """A start between two reads far apart, with no lower uptime seen (or
    none known, as after the client itself started again), and a client
    clock that was set forward."""
    first = last_start(NOON, 3600)
    next_day = NOON + timedelta(days=1)
    assert last_start(next_day, 7200, kept=first, kept_uptime_s=3600) == next_day - timedelta(
        hours=2
    )
    assert last_start(next_day, 7200, kept=first) == next_day - timedelta(hours=2)
    set_clock = NOON + timedelta(hours=3)
    assert last_start(set_clock, 3660, kept=first, kept_uptime_s=3600) == first + timedelta(
        hours=2, minutes=59
    )


def test_the_allowance_is_a_minute_and_a_thousandth_of_the_uptime() -> None:
    first = last_start(NOON, 3600)
    edge = timedelta(seconds=START_TOLERANCE_S + START_DRIFT * 3600)
    assert edge == timedelta(seconds=63.6)
    assert last_start(NOON + edge, 3600, kept=first, kept_uptime_s=3600) == first
    over = edge + timedelta(seconds=1)
    assert last_start(NOON + over, 3600, kept=first, kept_uptime_s=3600) == first + over
    # After ten days of uptime the same step is within the allowance.
    first = last_start(NOON, 864000)
    assert last_start(NOON + over, 864000, kept=first, kept_uptime_s=864000) == first


@pytest.mark.parametrize("rate", [50e-6, -50e-6, 500e-6, -500e-6])
def test_a_counter_that_runs_fast_or_slow_is_not_a_new_start(rate: float) -> None:
    """The controller's counter and the client's clock differ in rate, here
    by 50 and by 500 parts in a million. Read once a minute for 120 days,
    the two drift apart by 8 minutes and by 86: the value worked out first
    stays through every read."""
    first = last_start(NOON, 30)
    kept, uptime = first, 30
    for minute in range(1, 120 * 24 * 60 + 1):
        elapsed = 60 * minute
        new_uptime = 30 + int(elapsed * (1 + rate))
        kept = last_start(
            NOON + timedelta(seconds=elapsed), new_uptime, kept=kept, kept_uptime_s=uptime
        )
        uptime = new_uptime
        if kept != first:
            pytest.fail(f"moved after {elapsed / 86400:.1f} days by {kept - first}")
    fresh = NOON + timedelta(seconds=elapsed) - timedelta(seconds=uptime)
    assert abs((fresh - first).total_seconds()) > 8 * START_TOLERANCE_S


def test_a_start_is_seen_after_any_drift() -> None:
    """Forty days of a fast counter have moved the two values 173 s apart.
    A start is a new value all the same: with the lower uptime, and with no
    uptime known, as after the client itself started again."""
    first = last_start(NOON, 3600)
    day_40 = NOON + timedelta(days=40)
    drifted = 3600 + 40 * 86400 + 173
    assert last_start(day_40, drifted, kept=first, kept_uptime_s=drifted - 60) == first
    after = day_40 + timedelta(minutes=5)
    assert last_start(after, 90, kept=first, kept_uptime_s=drifted) == after - timedelta(seconds=90)
    week = day_40 + timedelta(days=7)
    assert last_start(week, 600000, kept=first) == week - timedelta(seconds=600000)


def test_a_client_clock_set_back_is_not_a_start() -> None:
    """A client that starts before its clock is set reads an old time, and
    the right one later. A start only makes the value later, so the earlier
    one is the clock's: the kept value stays through both reads, also with
    no uptime known."""
    first = last_start(NOON, 3600)
    stale = NOON - timedelta(hours=6)
    assert last_start(stale, 3900, kept=first) == first
    assert last_start(stale + timedelta(minutes=1), 3960, kept=first, kept_uptime_s=3900) == first
    right = NOON + timedelta(minutes=7)
    assert last_start(right, 4020, kept=first, kept_uptime_s=3960) == first
