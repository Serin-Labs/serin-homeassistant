"""Finding a controller and learning its mode (contract section 4)."""

from __future__ import annotations

import socket
import time
from typing import Any

import pytest

from serin_conformance.checks import check_common, check_txt, report
from serin_conformance.client import Answer, Target


def test_probe_answers_200_or_401_bearer(probe: Answer, findings: list[str]) -> None:
    """Section 4.3: `200` with the document in mode none, `401` Bearer in mode token."""
    if probe.status == 200:
        findings += check_common(probe.body)
    elif probe.status == 401:
        challenge = probe.headers.get("WWW-Authenticate", "")
        if challenge.strip().lower() != "bearer":
            findings.append(f"probe: 401 carries WWW-Authenticate {challenge!r}, not 'Bearer'")
    else:
        findings.append(
            f"probe: GET /api/v1/common without a credential answered {probe.status}; "
            "a Common API controller answers 200 (mode none) or 401 (mode token)"
        )
    report(findings)


def browse_txt(host: str, timeout: float) -> dict[str, str] | None:
    """The TXT record of the `_http._tcp` instance at `host`, by mDNS."""
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf
    except ImportError:
        pytest.skip("mDNS check needs python-zeroconf: pip install zeroconf")
    address = socket.gethostbyname(host.split(":")[0])
    if address.startswith("127."):
        pytest.skip("a loopback host announces nothing over mDNS")
    found: dict[str, str] = {}

    class Listener(ServiceListener):
        def add_service(self, zc: Any, type_: str, name: str) -> None:
            info = zc.get_service_info(type_, name, timeout=2000)
            if info is None or address not in info.parsed_addresses():
                return
            props = {
                k.decode(): (v or b"").decode()
                for k, v in info.properties.items()
                if isinstance(k, bytes)
            }
            if props.get("vendor") == "serin" or "api" in props:
                found.update(props)

        def update_service(self, zc: Any, type_: str, name: str) -> None:
            self.add_service(zc, type_, name)

        def remove_service(self, zc: Any, type_: str, name: str) -> None:
            pass

    zc = Zeroconf()
    try:
        ServiceBrowser(zc, "_http._tcp.local.", Listener())
        deadline = time.monotonic() + timeout
        while not found and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        zc.close()
    return found or None


def test_txt_record(
    target: Target, probe: Answer, mode: str | None, request: pytest.FixtureRequest,
    findings: list[str],
) -> None:  # fmt: skip
    """Section 4.1: the TXT keys, and that they agree with what the host serves."""
    txt = target.txt
    if txt is None:
        host = request.config.getoption("--host")
        txt = browse_txt(host, request.config.getoption("--discovery-timeout"))
        if txt is None:
            pytest.skip(
                "no _http._tcp record found for this host; a firmware that relies on DHCP "
                "discovery (section 4.2) has none"
            )
    # The static document, when the probe returned it (mode none); otherwise
    # test_static compares device_id and version.
    common = probe.body if probe.status == 200 else None
    findings += check_txt(txt, common, mode)
    report(findings)
