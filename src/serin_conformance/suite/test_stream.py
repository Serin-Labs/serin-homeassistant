"""A fresh attach to the stream (contract section 9)."""

from __future__ import annotations

from typing import Any

from serin_conformance.checks import check_capture, report
from serin_conformance.client import Capture, Target, request, run


def test_attach(capture: Capture, findings: list[str]) -> None:
    """The handshake takes `serin.v1` and the controller does not close."""
    if capture.error:
        findings.append(f"stream: {capture.error}")
    if capture.close_code is not None:
        findings.append(
            f"stream: closed {capture.close_code} {capture.close_reason!r} "
            f"after {len(capture.messages)} message(s)"
        )
    if capture.subprotocol not in (None, "serin.v1"):
        findings.append(f"stream: subprotocol {capture.subprotocol!r}, expected 'serin.v1'")
    elif capture.subprotocol is None and not capture.error:
        findings.append("stream: the handshake did not echo the subprotocol 'serin.v1'")
    report(findings)


def test_replay_heartbeat_and_numbering(
    target: Target, capture: Capture, common: Any, findings: list[str]
) -> None:
    """Replay order and members, a heartbeat, and gap-free `n`."""
    if not capture.messages:
        findings.append("stream: no message received")
        report(findings)
    doc = common
    end = capture.replay_end_index
    if end is not None and isinstance(common, dict):
        stream_crev = capture.messages[end].get("crev")
        if stream_crev != (common.get("common") or {}).get("crev"):
            # Something changed between the two reads: read again once (7.6).
            doc = run(request(target, "GET", "/api/v1/common")).body
    findings += check_capture(capture.messages, end, doc)
    report(findings)
