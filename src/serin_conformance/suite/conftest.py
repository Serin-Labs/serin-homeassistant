"""Options, the target under test, and the findings report.

Without --host the suite runs against four mock controllers: the hub and
the one-unit fixture, each in mode token and mode none.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from serin_conformance.client import Answer, Capture, Target, attach_and_capture, request, run

FINDINGS = pytest.StashKey[dict[str, list[str]]]()
MOCK_TARGETS = [("hub", "token"), ("hub", "none"), ("single", "token"), ("single", "none")]


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("serin", "Serin Common API conformance")
    group.addoption("--host", help="a real controller, host or host:port; default: the mock")
    group.addoption(
        "--token",
        default=os.environ.get("SERIN_TOKEN"),
        help="an API token with read scope (control for --commands); or SERIN_TOKEN",
    )
    group.addoption(
        "--commands",
        action="store_true",
        help="also send one harmless command and check its outcome (off by default)",
    )
    group.addoption("--command-zone", help="the zone for --commands; default: the first usable")
    group.addoption(
        "--outcome-wait",
        type=float,
        default=25.0,
        help="seconds to wait for a command's outcome on the stream (default 25, section 10.6)",
    )
    group.addoption(
        "--heartbeat-timeout",
        type=float,
        default=35.0,
        help="seconds to wait for a heartbeat after replay_end (default 35)",
    )
    group.addoption(
        "--discovery-timeout", type=float, default=5.0, help="seconds to browse mDNS (default 5)"
    )
    group.addoption("--report", type=Path, help="write the findings as JSON to this file")


def pytest_configure(config: pytest.Config) -> None:
    config.stash[FINDINGS] = {}


def mock_params(config: pytest.Config) -> list[Any]:
    if config.getoption("--host"):
        return [pytest.param(None, id="host")]
    return [pytest.param(t, id=f"mock-{t[0]}-{t[1]}") for t in MOCK_TARGETS]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "target" in metafunc.fixturenames:
        metafunc.parametrize("target_spec", mock_params(metafunc.config), scope="session")


def mint_on_mock(target: Target, password: str | None) -> str:
    """The token steps of section 5.2, against the mock only."""
    import aiohttp

    async def flow() -> str:
        jar = aiohttp.CookieJar(unsafe=True)  # the mock is addressed by IP
        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            body = None if password is None else json.dumps({"password": password})
            async with session.post(f"{target.base_url}/api/v1/auth/login", data=body) as r:
                assert r.status == 200, await r.text()
                csrf = (await r.json())["csrf"]
            async with session.post(
                f"{target.base_url}/api/v1/tokens",
                headers={"X-Serin-CSRF": csrf},
                data=json.dumps({"name": "ha-c0ffee00", "scopes": "read respond control"}),
            ) as r:
                assert r.status == 201, await r.text()
                value: str = (await r.json())["value"]
            async with session.post(
                f"{target.base_url}/api/v1/auth/logout", headers={"X-Serin-CSRF": csrf}
            ) as r:
                assert r.status == 204
            return value

    result: str = run(flow())
    return result


@pytest.fixture(scope="session")
def target(request: pytest.FixtureRequest, target_spec: Any) -> Iterator[Target]:
    config = request.config
    host = config.getoption("--host")
    if host:
        yield Target(
            label=f"host {host}", base_url=f"http://{host}", token=config.getoption("--token")
        )
        return
    from serin_mock.thread import MockThread

    shape, mode = target_spec
    mock = MockThread(shape, auth=mode, heartbeat_s=1.0, command_delay_s=0.05)
    try:
        t = Target(label=f"mock {shape} {mode}", base_url=mock.url, is_mock=True)
        if mode == "token":
            t.token = mint_on_mock(t, mock.mock.server.auth.password)
        t.txt = run(request_txt(t))
        yield t
    finally:
        mock.stop()


async def request_txt(t: Target) -> dict[str, str]:
    # A mock hook, not a contract route: the mock has no mDNS responder.
    answer = await request(t, "GET", "/_mock/txt", credential=False)
    txt: dict[str, str] = answer.body["txt"]
    return txt


@pytest.fixture(scope="session")
def probe(target: Target) -> Answer:
    """GET /api/v1/common with no credential (section 4.3)."""
    answer: Answer = run(request(target, "GET", "/api/v1/common", credential=False))
    return answer


@pytest.fixture(scope="session")
def mode(probe: Answer) -> str | None:
    """The mode the probe shows: `none`, `token`, or None when neither."""
    if probe.status == 200:
        return "none"
    if probe.status == 401:
        return "token"
    return None


@pytest.fixture(scope="session")
def common(target: Target, mode: str | None) -> Any:
    """GET /api/v1/common with the credential, read once per target."""
    if mode is None:
        pytest.skip("the host does not answer the probe as a Common API controller")
    if mode == "token" and not target.token:
        pytest.skip("the host is in mode token and no --token was given")
    answer: Answer = run(request(target, "GET", "/api/v1/common"))
    if answer.status != 200:
        pytest.fail(f"GET /api/v1/common answered {answer.status}: {answer.text[:200]}")
    return answer.body


@pytest.fixture(scope="session")
def capture(target: Target, common: Any, request: pytest.FixtureRequest) -> Capture:
    """One fresh attach per target, read to replay_end and one heartbeat."""
    timeout = request.config.getoption("--heartbeat-timeout")
    result: Capture = run(attach_and_capture(target, timeout))
    return result


@pytest.fixture
def findings(request: pytest.FixtureRequest, target: Target) -> Iterator[list[str]]:
    """Collects a test's findings; the test asserts it is empty at its end."""
    found: list[str] = []
    yield found
    if found:
        store = request.config.stash[FINDINGS]
        items = store.setdefault(target.label, [])
        items += [f for f in found if f not in items]  # the probe and the static read overlap


def pytest_terminal_summary(terminalreporter: Any, config: pytest.Config) -> None:
    store = config.stash.get(FINDINGS, {})
    path = config.getoption("--report", None)
    if path:
        Path(path).write_text(json.dumps(store, indent=2) + "\n", encoding="utf-8")
    if not store:
        return
    terminalreporter.section("Common API findings")
    for label, items in store.items():
        terminalreporter.write_line(f"{label}: {len(items)} finding(s)")
        for item in items:
            terminalreporter.write_line(f"  - {item}")
