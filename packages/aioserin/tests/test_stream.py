"""The stream: replay, live changes, gaps, closes, reconnects, heartbeats and
the static read kept current (contract sections 7.6 and 9)."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web

from aioserin import (
    BoundaryMessage,
    CommonDocument,
    CondMessage,
    DeviceMessage,
    EventType,
    ObsMessage,
    Reach,
    SerinAuthenticationError,
    SerinClient,
    SerinConnectionError,
    SerinController,
    SerinHeartbeatTimeoutError,
    SerinIdentityMismatchError,
    SerinInsufficientScopeError,
    SerinNotCommonApiError,
    SerinNotReadyError,
    SerinProtocolError,
    SerinStreamClosedError,
    SerinStreamGapError,
    UnitMessage,
    UnknownMessage,
    UpdateState,
)
from serin_mock import RunningMock
from support import (
    HUB_ID,
    ControllerFactory,
    MockFactory,
    Server,
    client_for,
    hook,
)


async def test_replay_builds_the_state(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, events = await make_controller(hub_client, expected_id=HUB_ID)
    assert controller.available
    assert controller.common is not None
    assert controller.common.crev == controller.crev
    assert set(controller.state.units) == set(controller.common.units)
    assert controller.state.reading(1, "intake_temp") is not None
    assert controller.adm is not None
    assert controller.adm.endswith("-")
    assert controller.adm_expires is not None
    assert controller.bus_hint == "up"
    assert not controller.state.bus_down
    kinds = [e.type for e in events.events]
    assert kinds[:2] == [EventType.CONNECTED, EventType.SYNCED]
    assert EventType.COMMON in kinds
    # The replay is applied in one step: no MESSAGE event before SYNCED.
    assert EventType.MESSAGE not in kinds[: kinds.index(EventType.SYNCED)]
    # The client sends nothing and no query (S14, S15): the mock would close 1008.
    await events.wait_for(lambda e: isinstance(e.message, BoundaryMessage))


async def test_mode_none(single: RunningMock, session: aiohttp.ClientSession,
                         make_controller: ControllerFactory) -> None:  # fmt: skip
    controller, _ = await make_controller(client_for(session, single))
    assert controller.common is not None
    assert controller.common.name == "Den heat pump"
    assert controller.adm_expires is not None


async def test_live_changes(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    await hook(session, hub, "obs", {"unit": 1, "key": "intake_temp", "value": "19.5"})
    event = await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "intake_temp"
    )
    assert isinstance(event.message, ObsMessage)
    assert str(event.message.number) == "19.5"
    reading = controller.state.reading(1, "intake_temp")
    assert reading is not None
    assert reading.value == "19.5"

    await hook(session, hub, "reach", {"unit": 2, "reach": "unreachable"})
    await events.wait_for(
        lambda e: isinstance(e.message, CondMessage) and e.message.def_ == "unit_unreachable"
    )
    assert controller.state.unit_reach(2) is Reach.UNREACHABLE
    assert controller.state.issue_present("unit_unreachable", 2)  # S28: subject is the addr

    await hook(session, hub, "fault", {"unit": 8, "code": "6602"})
    fault = await events.wait_for(
        lambda e: isinstance(e.message, CondMessage) and e.message.subject == 8
    )
    assert isinstance(fault.message, CondMessage)
    assert fault.message.fault_code == "6602"

    hub.controller.publish({"t": "transition", "x": 1})  # outside the Common API
    other = await events.wait_for(lambda e: isinstance(e.message, UnknownMessage))
    assert other.message is not None
    assert other.message.t == "transition"


async def test_bus_down_is_the_issue_not_the_hint(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    await hook(session, hub, "bus", {"bus": "down"})
    await events.wait_for(
        lambda e: isinstance(e.message, CondMessage) and e.message.def_ == "bus_down"
    )
    assert controller.state.bus_down
    await events.wait_for(
        lambda e: isinstance(e.message, BoundaryMessage) and e.message.bus == "down"
    )
    assert controller.bus_hint == "down"
    await events.wait_for(
        lambda e: isinstance(e.message, UnitMessage) and e.message.addr == 1
        and e.message.reach is Reach.UNREACHABLE
    )  # fmt: skip
    assert not controller.state.unit_available(1)
    await hook(session, hub, "bus", {"bus": "up"})
    await events.wait_for(
        lambda e: isinstance(e.message, CondMessage) and e.message.def_ == "bus_down"
        and not e.message.present
    )  # fmt: skip
    assert not controller.state.bus_down


async def test_crev_change_reads_the_document_again(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    assert controller.common is not None
    first = controller.common.crev
    element = {"kind": "fan", "available": True, "basis": "owner-configured",
               "enum": ["low", "high"]}  # fmt: skip
    start = len(events.events)
    await hook(session, hub, "constraint", {"target": "zone", "id": "z4", "element": element})
    await events.wait_for(lambda e: e.type is EventType.COMMON, start=start)
    assert controller.common.crev != first
    assert controller.common.zones["z4"].constraints["fan"].options == ("low", "high")

    start = len(events.events)
    await hook(session, hub, "update", {"available_version": "1.6.0"})
    await events.wait_for(lambda e: isinstance(e.message, DeviceMessage), start=start)
    await events.wait_for(lambda e: e.type is EventType.COMMON, start=start)
    assert controller.common.device.update.available_version == "1.6.0"
    assert controller.state.device is not None
    assert controller.state.device.update.state is UpdateState.AVAILABLE

    # A zone's shown unit changes the document (S32): a unit or zone crev asks too.
    start = len(events.events)
    await hook(session, hub, "reach", {"unit": 1, "reach": "unreachable"})
    await events.wait_for(lambda e: e.type is EventType.COMMON, start=start)
    assert controller.state.zone_shown("z1") == 2


async def test_wait_ready_needs_common_from_the_current_replay(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    """A delayed static response from a lost stream cannot complete setup."""
    read = hub_client.get_common
    first = asyncio.Event()
    second = asyncio.Event()
    release = asyncio.Event()

    async def delayed(**kwargs: Any) -> CommonDocument:
        document = await read(**kwargs)
        if not first.is_set():
            first.set()
            await events.wait_count(EventType.DISCONNECTED, 1)
        else:
            second.set()
            await release.wait()
        return document

    with patch.object(hub_client, "get_common", delayed):
        controller, events = await make_controller(hub_client, ready=False)
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            waiter = tasks.create_task(controller.wait_ready())
            await first.wait()
            await hook(session, hub, "stream/drop")
            await second.wait()
            assert events.count(EventType.SYNCED) == 2
            assert not waiter.done()
            assert events.count(EventType.COMMON) == 0
            release.set()
        assert controller.available
        assert events.count(EventType.COMMON) == 1


@pytest.mark.parametrize("reconnect", [False, True])
async def test_wait_ready_does_not_reuse_previous_common(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    reconnect: bool,
) -> None:
    """Neither a standalone read nor a successful previous replay counts."""
    controller = SerinController(hub_client, backoff_min=0)
    read = hub_client.get_common
    pending = asyncio.Event()
    release = asyncio.Event()

    async def delayed(**kwargs: Any) -> CommonDocument:
        pending.set()
        await release.wait()
        return await read(**kwargs)

    try:
        if reconnect:
            await controller.start()
            await controller.wait_ready(timeout=5)
        else:
            assert await controller.refresh_common() is controller.common
        previous = controller.common
        with patch.object(hub_client, "get_common", delayed):
            if reconnect:
                await hook(session, hub, "stream/drop")
            else:
                await controller.start()
            await asyncio.wait_for(pending.wait(), timeout=5)
            assert controller.available
            with pytest.raises(TimeoutError):
                await controller.wait_ready(timeout=0.05)
            release.set()
            await controller.wait_ready(timeout=5)
            assert controller.common is not previous
    finally:
        await controller.stop()
    with pytest.raises(SerinNotReadyError):
        await controller.wait_ready(timeout=1)


async def test_replay_refresh_retries_after_failure(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    """The mandatory replay refresh must succeed even if the revision number repeats."""
    controller, events = await make_controller(hub_client)
    assert controller.common is not None
    failed = asyncio.Event()

    async def fail(**_kwargs: Any) -> CommonDocument:
        failed.set()
        raise SerinConnectionError("test refresh failure")

    with patch.object(hub_client, "get_common", fail):
        await hook(session, hub, "stream/drop")
        async with asyncio.timeout(5):
            await failed.wait()
    hub.controller.publish_boundary("heartbeat")
    await events.wait_count(EventType.COMMON, 2, timeout=2)


async def test_revision_refresh_skips_outdated_result(
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    """A second revision arrives while the response for the first is in flight."""
    controller, events = await make_controller(hub_client)
    client_read = hub_client.get_common
    waiting = asyncio.Event()
    release = asyncio.Event()
    current = asyncio.Event()

    async def delayed(**kwargs: Any) -> CommonDocument:
        document = await client_read(**kwargs)
        if not waiting.is_set():
            waiting.set()
            await release.wait()
        else:
            current.set()
        return document

    with patch.object(hub_client, "get_common", delayed):
        hub.controller.readings_changed()
        async with asyncio.timeout(5):
            await waiting.wait()
        hub.controller.readings_changed()
        await events.wait_for(
            lambda event: (
                isinstance(event.message, BoundaryMessage)
                and event.message.crev == hub.controller.crev
            )
        )
        release.set()
        async with asyncio.timeout(5):
            await current.wait()
    assert controller.common is not None
    assert controller.common.crev == hub.controller.crev
    assert events.count(EventType.COMMON) == 2  # setup, then the current revision only


async def test_gap_closes_and_attaches_again(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    await hook(session, hub, "stream/skip")
    lost = await events.wait_for(lambda e: e.type is EventType.DISCONNECTED)
    assert isinstance(lost.error, SerinStreamGapError)
    await events.wait_count(EventType.SYNCED, 2)
    assert controller.available


async def test_drop_attaches_again(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    await hook(session, hub, "stream/drop")
    lost = await events.wait_for(lambda e: e.type is EventType.DISCONNECTED)
    assert isinstance(lost.error, SerinStreamClosedError)
    assert lost.error.code == 1006
    await events.wait_count(EventType.SYNCED, 2)
    assert controller.available


async def test_malformed_message_attaches_again(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    _, events = await make_controller(hub_client)
    hub.controller.publish({"t": "obs", "unit": 1})
    lost = await events.wait_for(lambda e: e.type is EventType.DISCONNECTED)
    assert isinstance(lost.error, SerinProtocolError)
    await events.wait_count(EventType.SYNCED, 2)


async def test_revocation_closes_4002_and_stops(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    await hook(session, hub, "tokens/revoke")
    stopped = await events.wait_for(lambda e: e.type is EventType.STOPPED)
    assert isinstance(stopped.error, SerinAuthenticationError)
    assert isinstance(controller.error, SerinAuthenticationError)
    assert not controller.available
    with pytest.raises(SerinAuthenticationError):
        await controller.wait_ready(timeout=1)


async def test_insufficient_scope_closes_4003(
    session: aiohttp.ClientSession, hub: RunningMock, make_controller: ControllerFactory
) -> None:
    token = hub.server.auth.mint("ctl", frozenset({"control"}), 0)
    client = client_for(session, hub, token=token.value)
    _, events = await make_controller(client, ready=False)
    stopped = await events.wait_for(lambda e: e.type is EventType.STOPPED)
    assert isinstance(stopped.error, SerinInsufficientScopeError)


async def test_no_place_closes_1013_then_attaches(
    session: aiohttp.ClientSession,
    make_mock: MockFactory,
    make_controller: ControllerFactory,
) -> None:
    mock = await make_mock("single", token_places=1)
    holder = await session.ws_connect(
        mock.url.replace("http", "ws", 1) + "/api/v1/stream", protocols=("serin.v1",)
    )
    _, events = await make_controller(client_for(session, mock), ready=False)
    lost = await events.wait_for(lambda e: e.type is EventType.DISCONNECTED)
    assert isinstance(lost.error, SerinStreamClosedError)
    assert lost.error.code == 1013
    assert lost.error.reason == "temporary-reduced-capacity"
    await holder.close()
    await events.wait_count(EventType.SYNCED, 1)


async def test_without_reconnect_a_lost_stream_ends_run(
    session: aiohttp.ClientSession, hub: RunningMock, hub_client: SerinClient
) -> None:
    controller = SerinController(hub_client, reconnect=False)
    task = asyncio.create_task(controller.run())
    await controller.wait_ready(timeout=5)
    await hook(session, hub, "stream/drop")
    with pytest.raises(SerinStreamClosedError):
        await task
    assert controller.error is not None


async def test_heartbeat_timeout(
    session: aiohttp.ClientSession, make_mock: MockFactory, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", heartbeat_s=60)
    controller, events = await make_controller(client_for(session, mock), heartbeat_timeout=0.3)
    lost = await events.wait_for(lambda e: e.type is EventType.DISCONNECTED)
    assert isinstance(lost.error, SerinHeartbeatTimeoutError)
    await events.wait_count(EventType.SYNCED, 2)
    assert controller.common is not None


async def test_identity_mismatch_stops(
    hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, events = await make_controller(hub_client, expected_id="02c0ffee9999", ready=False)
    stopped = await events.wait_for(lambda e: e.type is EventType.STOPPED)
    assert isinstance(stopped.error, SerinIdentityMismatchError)
    with pytest.raises(SerinIdentityMismatchError):
        await controller.wait_ready(timeout=1)


async def test_stop_before_stream_task_starts(hub_client: SerinClient) -> None:
    controller = SerinController(hub_client)
    await controller.start()
    await controller.stop()
    with pytest.raises(SerinNotReadyError):
        await controller.wait_ready(timeout=1)


async def test_start_twice_stop_twice_and_events_iterator(
    hub_client: SerinClient,
) -> None:
    controller = SerinController(hub_client)
    seen: list[EventType] = []

    async def consume() -> None:
        async for event in controller.events():
            seen.append(event.type)

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0)
    await controller.start()
    await controller.start()  # already running: no second task
    await controller.wait_ready(timeout=5)
    await controller.stop()
    await asyncio.wait_for(consumer, 5)
    await controller.stop()
    assert seen[0] is EventType.CONNECTED
    assert seen[-1] is EventType.STOPPED
    assert EventType.DISCONNECTED not in seen  # a stop is not a lost stream


async def test_listener_errors_are_contained(
    hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    calls: list[EventType] = []

    def broken(event: Any) -> None:
        calls.append(event.type)
        raise RuntimeError("listener bug")

    controller = SerinController(hub_client)
    remove = controller.add_listener(broken)
    await controller.start()
    try:
        await controller.wait_ready(timeout=5)
        assert controller.available
        remove()
        remove()  # removing twice is harmless
        count = len(calls)
        await controller.refresh_common()
        assert len(calls) == count
    finally:
        await controller.stop()


async def test_wait_ready_times_out(session: aiohttp.ClientSession) -> None:
    async def stream(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(protocols=("serin.v1",))
        await ws.prepare(request)
        await asyncio.sleep(5)
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/stream", stream)
    async with Server(app) as server:
        controller = SerinController(server.client(session), heartbeat_timeout=10)
        await controller.start()
        with pytest.raises(TimeoutError):
            await controller.wait_ready(timeout=0.2)
        await controller.stop()


async def scripted_stream(
    session: aiohttp.ClientSession, frames: list[Any], *, protocol: str | None = "serin.v1",
    status: int | None = None,
) -> BaseException | None:  # fmt: skip
    """Run a controller against a server that sends ``frames`` and return the
    error of its first DISCONNECTED or STOPPED event."""

    async def stream(request: web.Request) -> web.StreamResponse:
        if status is not None:
            return web.Response(status=status, headers={"WWW-Authenticate": "Bearer"})
        ws = web.WebSocketResponse(protocols=(protocol,) if protocol else ())
        await ws.prepare(request)
        for frame in frames:
            if isinstance(frame, bytes):
                await ws.send_bytes(frame)
            elif isinstance(frame, str):
                await ws.send_str(frame)
            else:
                await ws.send_str(json.dumps(frame))
        await ws.receive()  # until the client closes
        return ws

    app = web.Application()
    app.router.add_get("/api/v1/stream", stream)
    async with Server(app) as server:
        controller = SerinController(server.client(session), reconnect=False)
        try:
            await asyncio.wait_for(controller.run(), 5)
        except Exception as err:
            return err
        return None


async def test_scripted_stream_failures(session: aiohttp.ClientSession) -> None:
    assert isinstance(await scripted_stream(session, ["not json"]), SerinProtocolError)
    assert isinstance(await scripted_stream(session, [b"\x00"]), SerinProtocolError)
    assert isinstance(await scripted_stream(session, [], protocol=None), SerinProtocolError)
    assert isinstance(await scripted_stream(session, [], status=401), SerinAuthenticationError)
    assert isinstance(await scripted_stream(session, [], status=404), SerinNotCommonApiError)
    gap = await scripted_stream(session, [{"t": "seen", "n": 2, "seen_seq": 0}])
    assert isinstance(gap, SerinStreamGapError)
    assert gap.expected == 1


async def test_commands_need_an_attached_stream(hub_client: SerinClient) -> None:
    controller = SerinController(hub_client)
    with pytest.raises(SerinNotReadyError):
        await controller.set_power("z1", True)
    with pytest.raises(SerinNotReadyError):
        await controller.filter_reset(4)
