"""The static read, version and mode, and the optional read of the
controller's health (contract sections 3, 5, 6.1 and 7)."""

from __future__ import annotations

from typing import Any

import pytest

from serin_conformance.checks import (
    COMMON_VERSION,
    check_common,
    check_device,
    draft_finding,
    report,
)
from serin_conformance.client import Answer, Target, request, run


def test_common_document(common: Any, findings: list[str]) -> None:
    """Every member of GET /api/v1/common, and the constraint rules."""
    findings += check_common(common)
    report(findings)


def test_version_and_mode(
    target: Target, common: Any, mode: str | None, findings: list[str]
) -> None:
    """Section 3: the version is at least 1 and the TXT record says the same."""
    version = (common.get("common") or {}).get("version") if isinstance(common, dict) else None
    if isinstance(version, int) and version < COMMON_VERSION:
        findings.append(draft_finding(version))  # 7.1: a draft, said once and plainly
    elif not isinstance(version, int):
        findings.append(f"common.version is {version!r}; this suite checks version 1")
    if target.txt is not None and isinstance(common, dict):
        device = common.get("device") or {}
        if target.txt.get("common") != str(version):
            findings.append(f"txt common={target.txt.get('common')} but common.version={version}")
        if target.txt.get("id") != device.get("device_id"):
            findings.append(
                f"txt id={target.txt.get('id')} but device_id={device.get('device_id')}"
            )
        if target.txt.get("auth") != mode:
            findings.append(f"txt auth={target.txt.get('auth')} but the probe shows mode {mode}")
    report(findings)


def test_device_health(target: Target, common: Any, findings: list[str]) -> None:
    """Section 6.1: the controller's health, where the host serves it. The
    route is optional, and so is each of its members."""
    del common  # read first: it skips a host this suite cannot read
    answer: Answer = run(request(target, "GET", "/api/v1/device"))
    if answer.status == 404:
        pytest.skip("the host does not serve GET /api/v1/device, an optional route (6.1)")
    if answer.status != 200:
        findings.append(
            f"GET /api/v1/device answered {answer.status}; 200, or 404 when it is not served (6.1)"
        )
    else:
        findings += check_device(answer.body)
    report(findings)
