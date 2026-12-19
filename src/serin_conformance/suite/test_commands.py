"""One harmless command and its outcome (contract section 10). Off unless
--commands is given: it writes to equipment.

The command sets a zone's power to the value it already reads, so the
equipment's state does not change.
"""

from __future__ import annotations

import secrets
from typing import Any

import pytest

from serin_conformance.checks import check_n, check_outcome, report, schema_findings
from serin_conformance.client import JSON, Stream, Target, request, run

OUTCOME_WAIT_S = 25.0  # section 10.6


@pytest.fixture(autouse=True)
def only_when_asked(request: pytest.FixtureRequest) -> None:
    if not request.config.getoption("--commands"):
        pytest.skip("command checks are off; give --commands to send one harmless command")


def pick_zone(messages: list[JSON], common: Any, wanted: str | None) -> tuple[str, str] | None:
    """A zone whose shown unit is reachable and reads `power`; and that value."""
    zones = {z["id"]: z for z in common.get("zones", [])}
    reach = {m["addr"]: m.get("reach") for m in messages if m.get("t") == "unit"}
    power = {
        m["unit"]: str(m.get("value", "")).lower()
        for m in messages
        if m.get("t") == "obs" and m.get("key") == "power"
    }
    for msg in messages:
        if msg.get("t") != "zone" or (wanted and msg.get("id") != wanted):
            continue
        zone = zones.get(msg["id"])
        if zone is None:
            continue
        kinds = {c["kind"]: c for c in zone.get("constraints", [])}
        if not kinds.get("power", {}).get("available"):
            continue
        shown = msg.get("shown")
        if reach.get(shown) == "reachable" and power.get(shown) in ("on", "off"):
            return msg["id"], power[shown]
    return None


async def send_one(
    target: Target, common: Any, wanted: str | None, wait_s: float = OUTCOME_WAIT_S
) -> list[str]:
    found: list[str] = []
    async with Stream(target) as stream:
        end = await stream.until(
            lambda m: m.get("t") == "boundary" and m.get("phase") == "replay_end", timeout=60.0
        )
        if end is None:
            return ["stream: no replay_end before the command"]
        choice = pick_zone(stream.capture.messages, common, wanted)
        if choice is None:
            pytest.skip("no zone with a reachable shown unit and a power reading")
        zone_id, value = choice
        rid = f"{end['adm']}{secrets.token_hex(8)}"
        body = {"request_id": rid, "kind": "power", "value": value}
        answer = await request(target, "POST", f"/api/v1/zones/{zone_id}/commands", body=body)
        if answer.status not in (200, 202):
            return [f"POST command answered {answer.status}: {answer.text[:200]}"]
        found += schema_findings("command", answer.body, f"POST {zone_id} answer")
        outcome = await stream.until(
            lambda m: m.get("t") in ("command", "refused") and m.get("request_id") == rid,
            timeout=wait_s,
        )
        if outcome is not None:
            found += check_outcome(outcome, rid, "power", value)
        back = await request(target, "GET", f"/api/v1/zones/{zone_id}/commands/{rid}")
        if back.status != 200:
            found.append(f"GET command read-back answered {back.status}")
        else:
            found += schema_findings("command", back.body, "GET read-back")
            if outcome is not None and back.body.get("outcome") != outcome.get("outcome"):
                found.append("GET read-back outcome differs from the stream's")
        if outcome is None:
            # S23: a `refused` message may be skipped, a `command` message may not.
            sent = back.status == 200 and back.body.get("outcome") != "not_sent"
            if back.status != 200 or sent:
                found.append(
                    f"no command message for {rid} within {wait_s} s"
                    + (" although a frame was sent (S23: exactly once)" if sent else "")
                )
        found += check_n(stream.capture.messages)
    return found


def test_harmless_command(
    target: Target, common: Any, request: pytest.FixtureRequest, findings: list[str]
) -> None:
    config = request.config
    findings += run(
        send_one(
            target,
            common,
            config.getoption("--command-zone"),
            config.getoption("--outcome-wait"),
        )
    )
    report(findings)
