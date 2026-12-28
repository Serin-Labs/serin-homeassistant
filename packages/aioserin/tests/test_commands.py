"""Commands: zone commands, setpoint_band, the filter reset, outcomes on the
stream, read-back by id, admission, busy and stale retries, validation and
clearing an issue (contract sections 10 and 11)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from aioserin import (
    CondMessage,
    EventType,
    NotSentCategory,
    ObsMessage,
    ObsStatus,
    Outcome,
    SerinApiError,
    SerinClient,
    SerinCommandBusyError,
    SerinCommandNotSentError,
    SerinCommandTimeoutError,
    SerinCommandUnconfirmedError,
    SerinConnectionError,
    SerinController,
    SerinControllerRestartingError,
    SerinNotReadyError,
    SerinStaleRequestIdError,
    SerinValidationError,
)
from serin_mock import RunningMock
from serin_mock.server import problem
from serin_mock.state import CommandRecord
from support import ControllerFactory, MockFactory, client_for, hook


async def test_zone_commands_confirm(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, events = await make_controller(hub_client)
    result = await controller.set_setpoint("z1", 23.5)
    assert result.outcome is Outcome.CONFIRMED
    assert result.source == "stream"
    assert result.value == "23.5"
    assert (result.confirmed, result.targeted) == (3, 3)
    await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "target_temp"
        and e.message.unit == 3
    )  # fmt: skip
    for call in (
        controller.set_power("z1", False),
        controller.set_mode("z1", "cool"),  # S25: powers on first
        controller.set_fan("z1", "high"),
        controller.set_vane("z1", "pos2"),
        controller.set_hvane("z1", "swing"),
    ):
        assert (await call).ok
    assert hub.server.stats.max_parallel == 1


async def test_setpoint_band(
    single: RunningMock, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    controller, events = await make_controller(client_for(session, single))
    result = await controller.set_setpoint_band("z1", 19, "25.5")
    assert result.value == {"heat": "19.0", "cool": "25.5"}
    await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "target_temp_cool"
    )
    cool = controller.state.reading(1, "target_temp_cool")
    assert cool is not None
    assert cool.number is not None
    assert float(cool.number) == 25.5
    with pytest.raises(SerinValidationError, match="above"):
        await controller.set_setpoint_band("z1", 26, 25)
    # heat equal to cool is accepted (S11).
    assert (await controller.set_setpoint_band("z1", 22, 22)).ok
    # Without the library's check the controller answers bad_arg (R2).
    with pytest.raises(SerinCommandNotSentError) as err:
        await controller.zone_command(
            "z1", "setpoint_band", {"heat": "26.0", "cool": "25.0"}, validate=False
        )
    assert err.value.reason == "bad_arg"
    assert err.value.category is NotSentCategory.INVALID


async def test_validation(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, _events = await make_controller(hub_client)
    bad: list[tuple[str, str, Any]] = [
        ("z99", "power", "on"),  # no such zone
        ("z1", "filter_reset", "confirmed"),  # a unit command (R3)
        ("z1", "fan", "turbo"),  # not in the enum
        ("z1", "fan", {"x": "y"}),
        ("z6", "mode", "heat"),  # cooling only
        ("z1", "setpoint_band", {"heat": "20.0", "cool": "24.0"}),  # not offered
        ("z1", "setpoint", "22.25"),  # off the grid
        ("z1", "setpoint", "40.0"),  # out of the heat range
        ("z1", "setpoint", "warm"),
        ("z1", "setpoint", {"heat": "20.0"}),
        ("z16", "setpoint", "22.0"),  # fan mode (R6)
    ]
    for zone_id, kind, value in bad:
        with pytest.raises(SerinValidationError):
            await controller.zone_command(zone_id, kind, value)
    assert not [line for line in hub.server.stats.log if "/commands" in line]
    with pytest.raises(SerinValidationError):
        await controller.filter_reset(51)  # an outdoor unit has no filter sign
    with pytest.raises(ValueError, match="number"):
        await controller.set_setpoint("z1", "warm")
    # z10 runs auto_heat: the auto range applies.
    assert (await controller.set_setpoint("z10", 21)).ok


async def test_preflight_destination_mode(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    """The guest room is off in Heat. Preflight uses the requested mode's own limits."""
    controller, _ = await make_controller(hub_client)
    controller.validate_zone_command("z7", "setpoint", "18.0")
    controller.validate_zone_command("z7", "setpoint", "30.0", mode="cool")
    for zone, mode, value in (
        ("z7", "cool", "18.0"),
        ("z7", "fan", "22.0"),
        ("z7", "cool", "22.25"),
        ("z6", "heat", "22.0"),  # cooling only
    ):
        with pytest.raises(SerinValidationError):
            controller.validate_zone_command(zone, "setpoint", value, mode=mode)
    assert not hub.controller.records


async def test_preflight_band_destination(
    single: RunningMock, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    """A band belongs to Auto, where it takes the place of a single target."""
    single.controller.set_reading(1, "mode", "heat")
    controller, _ = await make_controller(client_for(session, single))
    band = {"heat": "19.0", "cool": "25.5"}
    controller.validate_zone_command("z1", "setpoint_band", band, mode="auto")
    with pytest.raises(SerinValidationError):
        controller.validate_zone_command("z1", "setpoint_band", band, mode="cool")
    with pytest.raises(SerinValidationError):
        controller.validate_zone_command("z1", "setpoint", "21.0", mode="auto")
    assert not single.controller.records


async def test_setpoint_band_checks(
    single: RunningMock, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    controller, events = await make_controller(client_for(session, single))
    for value in (
        "20.0",
        {"heat": "20.0"},
        {"heat": "x", "cool": "24.0"},
        {"heat": "5.0", "cool": "24.0"},  # below the heat range
        {"heat": "20.25", "cool": "24.0"},  # off the grid
    ):
        with pytest.raises(SerinValidationError):
            await controller.zone_command("z1", "setpoint_band", value)
    assert (await controller.set_mode("z1", "heat")).ok
    await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "mode"
        and e.message.value == "heat"
    )  # fmt: skip
    with pytest.raises(SerinValidationError, match="auto"):
        await controller.set_setpoint_band("z1", 20, 24)  # 7.5.2: only in auto


async def test_refusal_at_once_is_the_post_answer(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    result = await controller.zone_command("z1", "ionizer", "on", validate=False, check=False)
    assert result.source == "post"
    assert result.outcome is Outcome.NOT_SENT
    assert result.ns_reason == "unsupported"
    assert result.category is NotSentCategory.INVALID


async def test_bad_value_without_validation_is_bad_arg(
    hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    with pytest.raises(SerinCommandNotSentError) as err:
        await controller.zone_command("z1", "setpoint", "22.25", validate=False)
    assert err.value.reason == "bad_arg"
    assert err.value.result is not None
    assert err.value.result.source == "stream"


async def test_unconfirmed(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, _ = await make_controller(hub_client)
    await hook(session, hub, "unconfirm-next")
    with pytest.raises(SerinCommandUnconfirmedError) as err:
        await controller.set_fan("z4", "low")
    assert err.value.result is not None
    assert err.value.result.outcome is Outcome.UNCONFIRMED


async def test_skipped_refusal_is_read_by_id(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, _ = await make_controller(hub_client, outcome_timeout=0.5)
    await hook(session, hub, "stream/drop-refused", {"count": 1})
    result = await controller.zone_command("z1", "setpoint", "22.25", validate=False, check=False)
    assert result.source == "readback"  # S23: refused may be skipped
    assert result.ns_reason == "bad_arg"
    assert result.zone_id == "z1"


async def test_no_outcome_at_all_times_out_and_attaches_again(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", command_delay_s=3.0)
    controller, events = await make_controller(client_for(session, mock), outcome_timeout=0.3)
    with pytest.raises(SerinCommandTimeoutError):
        await controller.set_fan("z1", "low")
    # A second SYNCED: the stream was attached again (10.6).
    await events.wait_count(EventType.SYNCED, 2)
    assert controller.available


async def test_lost_stream_while_a_command_runs(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", command_delay_s=0.6)
    controller, _ = await make_controller(client_for(session, mock))
    task = asyncio.create_task(controller.set_fan("z1", "low"))
    await asyncio.sleep(0.2)
    await hook(session, mock, "stream/drop")
    result = await asyncio.wait_for(task, 10)
    assert result.ok


async def test_lost_stream_with_an_outcome_already_known(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("single", command_delay_s=0.3)
    controller, _ = await make_controller(client_for(session, mock))
    await hook(session, mock, "stream/drop-refused", {"count": 0})
    original = controller.client.get_zone_command
    reads: list[str] = []

    async def read(zone_id: str, request_id: str, **kw: Any) -> Any:
        reads.append(request_id)
        await asyncio.sleep(0.4)  # the outcome is known by then
        return await original(zone_id, request_id, **kw)

    controller.client.get_zone_command = read  # type: ignore[method-assign]
    task = asyncio.create_task(controller.set_vane("z1", "pos1"))
    await asyncio.sleep(0.1)
    await hook(session, mock, "stream/drop")
    result = await asyncio.wait_for(task, 10)
    assert result.ok
    assert result.source == "readback"
    assert len(reads) == 1


async def test_stale_request_id_takes_the_next_prefix(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    old = controller.boundary
    assert old is not None
    await hook(session, hub, "generation/roll")
    await events.wait_for(lambda e: controller.adm != old.adm)
    controller.boundary = old  # as if the new prefix had not arrived yet
    result = await controller.set_power("z4", True)
    assert result.ok
    assert result.request_id.startswith(hub.controller.adm())


async def test_stale_twice_is_an_error(
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _ = await make_controller(hub_client)

    def always_stale(*args: Any) -> web.Response:
        hub.controller.roll_generation()  # a new prefix, and this id refused
        return problem(409, "stale-request-id", "Request id is no longer admissible")

    monkeypatch.setattr(hub.server, "admission", always_stale)
    with pytest.raises(SerinStaleRequestIdError):
        await controller.set_power("z4", True)


async def test_stale_with_no_new_prefix(
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    controller, _ = await make_controller(hub_client)
    controller.outcome_timeout = 0.2
    stale = problem(409, "stale-request-id", "Request id is no longer admissible")
    monkeypatch.setattr(hub.server, "admission", lambda *args: stale)
    with pytest.raises(SerinStaleRequestIdError, match="no new"):
        await controller.set_power("z4", True)


async def test_expired_prefix_waits_for_the_next_boundary(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    boundary = controller.boundary
    assert boundary is not None
    hub.controller.generation += 1  # the next boundary carries a new prefix
    controller.boundary = type(boundary)(
        **{**{f: getattr(boundary, f) for f in ("t", "n", "raw", "phase", "adm", "bus", "crev")},
           "adm_ms": 0, "received": boundary.received - 1}
    )  # fmt: skip
    assert (await controller.set_power("z4", True)).ok


async def test_command_busy_retries_once(
    make_mock: MockFactory, session: aiohttp.ClientSession, make_controller: ControllerFactory
) -> None:
    mock = await make_mock("hub", command_delay_s=0.3)
    client = client_for(session, mock)
    await client.obtain_token("ha-c0ffee00", "correct-horse-battery")
    controller, _ = await make_controller(client)
    first, second = await asyncio.gather(
        controller.set_power("z4", True), controller.set_power("z6", True)
    )
    assert first.ok
    assert second.ok
    assert sum(1 for line in mock.server.stats.log if "commands" in line) == 3


async def test_command_busy_twice_is_an_error(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client, busy_retry=0.1)
    hub.controller.running = CommandRecord("x", "z1", "power", "on")
    with pytest.raises(SerinCommandBusyError):
        await controller.set_power("z4", True)


async def test_restarting_and_unknown_zone(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    with pytest.raises(SerinApiError) as err:
        await controller.zone_command("z99", "power", "on", validate=False)
    assert err.value.slug == "no-such-zone"
    hub.controller.restarting = True
    with pytest.raises(SerinControllerRestartingError):
        await controller.set_power("z4", True)


async def test_transport_failure_resends_the_same_id(
    hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    original = hub_client.post_zone_command
    ids: list[str] = []

    async def flaky(zone_id: str, request_id: str, kind: str, value: Any) -> Any:
        ids.append(request_id)
        answer = await original(zone_id, request_id, kind, value)
        if len(ids) == 1:
            raise SerinConnectionError("reset after the controller admitted it")
        return answer

    hub_client.post_zone_command = flaky  # type: ignore[method-assign]
    result = await controller.set_power("z4", True)
    assert result.ok
    assert ids[0] == ids[1]  # 10.2: the same id and body


async def test_filter_reset(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    result = await controller.filter_reset(4)
    assert result.ok
    assert result.unit == 4
    assert result.zone_id is None
    await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "filter_sign"
        and e.message.unit == 4
    )  # fmt: skip
    sign = controller.state.reading(4, "filter_sign")
    assert sign is not None
    assert sign.is_on is False
    # Without the check, an outdoor unit's reset is not sent (the gate, 10.8).
    refused = await controller.filter_reset(51, validate=False, check=False)
    assert refused.outcome is Outcome.NOT_SENT
    assert refused.ns_reason == "unsupported"
    # An unreachable unit is not refused on reachability: unconfirmed.
    await hook(session, hub, "reach", {"unit": 2, "reach": "unreachable"})
    with pytest.raises(SerinCommandUnconfirmedError):
        await controller.filter_reset(2, validate=False)


async def test_filter_reset_read_by_id(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, _ = await make_controller(hub_client, outcome_timeout=0.4)
    await hook(session, hub, "stream/drop-refused", {"count": 1})
    result = await controller.filter_reset(51, validate=False, check=False)
    assert result.source == "readback"
    assert result.kind == "filter_reset"
    assert result.ns_reason == "unsupported"


async def test_commands_replacement(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    """New stream evidence cannot authorize commands against an old static read."""
    controller, _ = await make_controller(hub_client)
    state = controller.state
    state.units[4] = replace(state.units[4], equipment_id=256)
    for key in ("mode", "filter_sign"):
        state.readings[4][key] = replace(state.readings[4][key], equipment_id=256)
    with pytest.raises(SerinValidationError):
        await controller.set_mode("z4", "heat")
    with pytest.raises(SerinValidationError):
        await controller.filter_reset(4)
    assert not hub.controller.records


async def test_commands_wait_for_status_recovery(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    readings = controller.state.readings[4]
    for key in ("mode", "filter_sign"):
        readings[key] = replace(readings[key], status=ObsStatus.DOWN)
    assert controller.state.zone_mode("z4") == "cool"  # the raw inspector still works
    with pytest.raises(SerinValidationError):
        await controller.set_setpoint("z4", 21)
    with pytest.raises(SerinValidationError):
        await controller.filter_reset(4)
    assert not hub.controller.records


async def test_filter_reset_needs_a_current_sign(
    hub: RunningMock, hub_client: SerinClient, make_controller: ControllerFactory
) -> None:
    controller, _ = await make_controller(hub_client)
    readings = controller.state.readings[4]
    sign = readings["filter_sign"]
    readings["filter_sign"] = type(sign)(
        **{f: getattr(sign, f) for f in sign.__dataclass_fields__ if f != "freshness"},
        freshness="stale",  # type: ignore[arg-type]
    )
    with pytest.raises(SerinValidationError):
        await controller.filter_reset(4)


async def test_outcomes_of_other_clients_are_ignored(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, _events = await make_controller(hub_client)
    other = SerinController(client_for(session, hub, token=hub_client.token))
    other.boundary = controller.boundary
    other.common = controller.common
    other.state = controller.state
    other.connected = True
    other.outcome_timeout = 0.3
    hub.controller.command_delay_s = 1.0
    # The other client has no stream: its outcome reaches only ours, where its
    # id is not ours and is ignored (S23).
    with pytest.raises(SerinCommandTimeoutError):
        await other.set_power("z4", True)
    assert controller.available


async def test_clear_issue(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    seq = await controller.clear_issue("unit_fault_recorded", 7)
    assert isinstance(seq, int)
    await events.wait_for(
        lambda e: isinstance(e.message, CondMessage) and e.message.subject == 7
        and not e.message.present
    )  # fmt: skip
    assert not controller.state.issue_present("unit_fault_recorded", 7)


async def test_no_prefix_arrives(hub_client: SerinClient) -> None:
    controller = SerinController(hub_client, outcome_timeout=0.2)
    controller.connected = True  # attached, but no boundary yet
    controller.common = await hub_client.get_common()
    with pytest.raises(SerinNotReadyError):
        await controller.set_power("z4", True)
