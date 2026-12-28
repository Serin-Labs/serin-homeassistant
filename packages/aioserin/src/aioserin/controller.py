"""A controller as an integration uses it: the stream kept attached, the live
state it builds, the static read kept current, and commands with their
outcomes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

import aiohttp

from .client import SerinClient, make_request_id
from .const import (
    BUSY_RETRY_S,
    CLOSE_ABNORMAL,
    CLOSE_AUTHENTICATION_REQUIRED,
    CLOSE_INSUFFICIENT_SCOPE,
    CLOSE_TRY_AGAIN_LATER,
    HEARTBEAT_TIMEOUT_S,
    OUTCOME_TIMEOUT_S,
    Kind,
    ObsStatus,
    Outcome,
)
from .exceptions import (
    SerinAuthenticationError,
    SerinAuthError,
    SerinCommandBusyError,
    SerinCommandError,
    SerinCommandNotSentError,
    SerinCommandTimeoutError,
    SerinCommandUnconfirmedError,
    SerinConnectionError,
    SerinError,
    SerinHeartbeatTimeoutError,
    SerinIdentityMismatchError,
    SerinInsufficientScopeError,
    SerinNotReadyError,
    SerinProtocolError,
    SerinStaleRequestIdError,
    SerinStreamClosedError,
    SerinStreamGapError,
    SerinValidationError,
    SerinVersionError,
)
from .models import (
    BoundaryMessage,
    CommandResult,
    CommandValue,
    CommonDocument,
    OutcomeMessage,
    StreamMessage,
    UnitMessage,
    ZoneMessage,
    decimal_text,
    on_grid,
    parse_decimal,
    parse_message,
)
from .state import LiveState

_LOGGER = logging.getLogger(__name__)

#: Errors after which reconnecting cannot help: the caller acts first.
FATAL_ERRORS: tuple[type[SerinError], ...] = (
    SerinAuthError,
    SerinVersionError,
    SerinIdentityMismatchError,
)


class EventType(StrEnum):
    #: The WebSocket is open; the replay follows.
    CONNECTED = "connected"
    #: ``replay_end`` arrived: :attr:`SerinController.state` is complete.
    SYNCED = "synced"
    #: A live message after ``replay_end`` was applied.
    MESSAGE = "message"
    #: A new static read is in :attr:`SerinController.common`.
    COMMON = "common"
    #: The stream ended. ``error`` says why; it attaches again unless stopped.
    DISCONNECTED = "disconnected"
    #: The controller stopped: :meth:`SerinController.stop`, or a fatal
    #: ``error`` (authentication, version, identity) that needs the caller.
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class Event:
    type: EventType
    message: StreamMessage | None = None
    error: BaseException | None = None


type Listener = Callable[[Event], None]


class _Waiter:
    """A command waiting for its outcome. Its future resolves with the
    outcome, or with ``None`` when the stream was lost."""

    __slots__ = ("future",)

    def __init__(self) -> None:
        self.future: asyncio.Future[CommandResult | None] = (
            asyncio.get_running_loop().create_future()
        )

    def reset(self) -> None:
        self.future = asyncio.get_running_loop().create_future()

    def resolve(self, value: CommandResult | None) -> None:
        if not self.future.done():
            self.future.set_result(value)


def raise_for_outcome(result: CommandResult) -> CommandResult:
    """Return a ``confirmed`` result; raise for any other outcome."""
    if result.outcome is Outcome.CONFIRMED:
        return result
    if result.outcome is Outcome.UNCONFIRMED:
        raise SerinCommandUnconfirmedError(
            f"{result.kind} {result.value!r}: a member did not confirm", result=result
        )
    if result.outcome is Outcome.NOT_SENT:
        category = result.category
        assert category is not None
        raise SerinCommandNotSentError(
            f"{result.kind} {result.value!r}: not sent ({result.ns_reason})",
            reason=result.ns_reason,
            category=category,
            result=result,
        )
    raise SerinCommandError(f"{result.kind}: unknown outcome", result=result)


class SerinController:
    """One controller: the stream, the live state, the static read, commands.

    ``client`` is a :class:`SerinClient` with its token set (mode ``token``)
    or none (mode ``none``). ``expected_id`` is the controller's identifier
    (the TXT ``id``); a static read of another controller stops it with
    :class:`SerinIdentityMismatchError` (4.4).

    Run it with :meth:`start` and :meth:`stop`, or await :meth:`run` in a
    task of your own. Follow it with :meth:`add_listener` (a callback run in
    the stream's reader; it must not block) or ``async for event in
    controller.events()``.
    """

    def __init__(
        self,
        client: SerinClient,
        *,
        expected_id: str | None = None,
        reconnect: bool = True,
        heartbeat_timeout: float = HEARTBEAT_TIMEOUT_S,
        outcome_timeout: float = OUTCOME_TIMEOUT_S,
        busy_retry: float = BUSY_RETRY_S,
        backoff_min: float = 1.0,
        backoff_max: float = 60.0,
        backoff_capacity: float = 5.0,
    ) -> None:
        self.client = client
        self.expected_id = expected_id
        self.reconnect = reconnect
        self.heartbeat_timeout = heartbeat_timeout
        self.outcome_timeout = outcome_timeout
        self.busy_retry = busy_retry
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max
        self.backoff_capacity = backoff_capacity

        #: The static read; ``None`` until the first one.
        self.common: CommonDocument | None = None
        #: The live state; empty until the first ``replay_end``.
        self.state = LiveState()
        #: The last ``boundary``; ``adm``, ``bus`` and ``crev`` come from it.
        self.boundary: BoundaryMessage | None = None
        self.connected = False
        self.synced = False
        #: The error that stopped the controller, when one did.
        self.error: BaseException | None = None

        self._listeners: list[Listener] = []
        self._waiters: dict[str, _Waiter] = {}
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._task: asyncio.Task[None] | None = None
        self._common_task: asyncio.Task[None] | None = None
        self._common_again = False
        self._requested_crev: int | None = None
        self._stream_crev: int | None = None
        self._retry_common = False
        self._stopping = False
        self._reattach = False
        self._boundary_event = asyncio.Event()
        self._outcome_event = asyncio.Event()
        self._synced_event = asyncio.Event()
        self._common_event = asyncio.Event()
        self._stopped_event = asyncio.Event()
        self._fatal_pending: SerinError | None = None
        self._reached_sync = False

    # ----- properties -------------------------------------------------------

    @property
    def adm(self) -> str | None:
        """The request-admission prefix of the last ``boundary`` (10.2)."""
        return self.boundary.adm if self.boundary is not None else None

    @property
    def adm_expires(self) -> float | None:
        """``time.monotonic()`` when ``adm``'s generation retires; ``None`` when
        it does not expire or is not known."""
        b = self.boundary
        if b is None or b.adm_ms is None:
            return None
        return b.received + b.adm_ms / 1000.0

    @property
    def bus_hint(self) -> str | None:
        """``boundary.bus``: a hint only (N1). Use :attr:`LiveState.bus_down`."""
        return self.boundary.bus if self.boundary is not None else None

    @property
    def crev(self) -> int | None:
        """The ``crev`` of the last ``boundary``."""
        return self.boundary.crev if self.boundary is not None else None

    @property
    def available(self) -> bool:
        """The stream is attached and its replay complete."""
        return self.connected and self.synced

    # ----- listeners ---------------------------------------------------------

    def add_listener(self, listener: Listener) -> Callable[[], None]:
        """Call ``listener`` with every :class:`Event`; returns a remover."""
        self._listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return remove

    async def events(self) -> AsyncIterator[Event]:
        """Every :class:`Event` from now on, until ``STOPPED``."""
        queue: asyncio.Queue[Event] = asyncio.Queue()
        remove = self.add_listener(queue.put_nowait)
        try:
            while True:
                event = await queue.get()
                yield event
                if event.type is EventType.STOPPED:
                    return
        finally:
            remove()

    def _emit(self, event: Event) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                _LOGGER.exception("listener failed on %s", event.type)

    # ----- running -----------------------------------------------------------

    async def start(self) -> None:
        """Run the stream in a task of the controller's own."""
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run_quietly(), name="aioserin-stream")

    async def _run_quietly(self) -> None:
        with contextlib.suppress(SerinError):
            await self.run()

    async def wait_ready(self, timeout: float | None = None) -> None:
        """Wait for the first ``replay_end`` and static read. Raises the
        controller's error when it stopped first."""

        async def ready() -> None:
            waits: list[asyncio.Future[bool]] = [
                asyncio.ensure_future(self._synced_event.wait()),
                asyncio.ensure_future(self._common_event.wait()),
            ]
            stopped: asyncio.Future[bool] = asyncio.ensure_future(self._stopped_event.wait())
            try:
                pending: set[asyncio.Future[bool]] = {*waits, stopped}
                while not all(w.done() for w in waits):
                    _, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    if stopped.done():
                        raise self.error or SerinNotReadyError("the controller stopped")
            finally:
                for future in (*waits, stopped):
                    future.cancel()

        await asyncio.wait_for(ready(), timeout)

    async def stop(self) -> None:
        """Close the stream and stop attaching again."""
        self._stopping = True
        ws = self._ws
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, SerinError):
                await task
        common = self._common_task
        if common is not None:
            common.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await common
        self._lose_waiters()

    async def run(self) -> None:
        """Keep the stream attached until :meth:`stop` or a fatal error, which
        this raises after a ``STOPPED`` event. With ``reconnect=False`` any
        lost stream ends it."""
        self.error = None
        self._fatal_pending = None
        self._stopped_event.clear()
        backoff = self.backoff_min
        try:
            while not self._stopping:
                self._reached_sync = False
                try:
                    await self._attach()
                    break  # only when stopping
                except SerinError as err:
                    if self._stopping:
                        break
                    self._emit(Event(EventType.DISCONNECTED, error=err))
                    if isinstance(err, FATAL_ERRORS) or not self.reconnect:
                        self.error = err
                        raise
                    if self._reached_sync:
                        backoff = self.backoff_min
                    delay = backoff
                    if (
                        isinstance(err, SerinStreamClosedError)
                        and err.code == CLOSE_TRY_AGAIN_LATER
                    ):
                        delay = max(delay, self.backoff_capacity)
                    if self._reattach:
                        delay = 0.0
                    self._reattach = False
                    _LOGGER.debug("stream lost (%s); attaching again in %.1f s", err, delay)
                    await asyncio.sleep(delay * (0.8 + 0.4 * random.random()))
                    backoff = min(backoff * 2, self.backoff_max)
        finally:
            self._stopped_event.set()
            self._emit(Event(EventType.STOPPED, error=self.error))

    async def _attach(self) -> None:
        """One attach: the replay, then changes, until the stream ends. Raises
        why it ended; returns only when stopping."""
        if self._fatal_pending is not None:
            raise self._fatal_pending
        ws = await self.client.ws_connect()
        self._ws = ws
        self.connected = True
        self._emit(Event(EventType.CONNECTED))
        staging = LiveState()
        expected = 1
        deadline = time.monotonic() + self.heartbeat_timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SerinHeartbeatTimeoutError("no boundary within the heartbeat timeout")
                try:
                    frame = await ws.receive(timeout=remaining)
                except TimeoutError:
                    continue
                if self._fatal_pending is not None:
                    raise self._fatal_pending
                if self._stopping:
                    return
                if frame.type is aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(frame.data)
                    except ValueError as err:
                        raise SerinProtocolError("stream frame is not JSON") from err
                    message = parse_message(data)
                    if message.n != expected:
                        raise SerinStreamGapError(expected, message.n)
                    expected += 1
                    if isinstance(message, BoundaryMessage):
                        deadline = message.received + self.heartbeat_timeout
                    self._handle(message, staging)
                elif frame.type is aiohttp.WSMsgType.CLOSE:
                    raise self._closed(int(frame.data), str(frame.extra or ""))
                elif frame.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    raise self._closed(ws.close_code or CLOSE_ABNORMAL, "")
                elif frame.type is aiohttp.WSMsgType.ERROR:
                    raise SerinStreamClosedError(CLOSE_ABNORMAL, str(ws.exception() or ""))
                else:
                    raise SerinProtocolError(f"unexpected stream frame {frame.type!r}")
        finally:
            self._ws = None
            self.connected = False
            self.synced = False
            self._synced_event.clear()
            if not ws.closed:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(ws.close(), self.client.request_timeout)
            self._lose_waiters()

    def _closed(self, code: int, reason: str) -> SerinError:
        """The error a close code stands for (9.2)."""
        if code == CLOSE_AUTHENTICATION_REQUIRED:
            return SerinAuthenticationError(f"stream closed {code} {reason}".strip())
        if code == CLOSE_INSUFFICIENT_SCOPE:
            return SerinInsufficientScopeError(f"stream closed {code} {reason}".strip(),
                                               required_scope="read")  # fmt: skip
        return SerinStreamClosedError(code, reason)

    # ----- messages ----------------------------------------------------------

    def _handle(self, message: StreamMessage, staging: LiveState) -> None:
        """Apply one message to the staging state during the replay, to the
        live state after it."""
        if isinstance(message, OutcomeMessage):
            self._outcome(message)
        if isinstance(message, BoundaryMessage):
            self.boundary = message
            self._stream_crev = message.crev
            self._boundary_event.set()
            self._boundary_event = asyncio.Event()
            if not self.synced and message.replay_end:
                self.state = staging
                self.synced = True
                self._synced_event.set()
                self._reached_sync = True
                self._emit(Event(EventType.SYNCED, message))
                self._read_common()  # read after every attach (7)
                return
            if self._retry_common or (self.common is not None and message.crev != self.common.crev):
                self._read_common()
        if not self.synced:
            staging.apply(message)
            return
        self.state.apply(message)
        if isinstance(message, (ZoneMessage, UnitMessage)):
            self._stream_crev = message.crev
            self._check_crev(message.crev)
        self._emit(Event(EventType.MESSAGE, message))

    def _check_crev(self, crev: int) -> None:
        """A ``crev`` that differs from the document's asks for a new read
        (7.6), once per value seen."""
        if self.common is None or crev == self.common.crev or crev == self._requested_crev:
            return
        self._requested_crev = crev
        self._read_common()

    def _outcome(self, message: OutcomeMessage) -> None:
        self._outcome_event.set()
        self._outcome_event = asyncio.Event()
        waiter = self._waiters.get(message.request_id)
        if waiter is not None:  # an id this client did not send is ignored (S23)
            waiter.resolve(CommandResult.from_message(message))

    # ----- the static read ---------------------------------------------------

    def _read_common(self) -> None:
        if self._common_task is not None and not self._common_task.done():
            self._common_again = True
            return
        self._common_task = asyncio.create_task(self._common_loop(), name="aioserin-common")

    async def _common_loop(self) -> None:
        while True:
            self._common_again = False
            try:
                await self.refresh_common()
            except FATAL_ERRORS as err:
                _LOGGER.debug("static read stopped the controller: %s", err)
                self._fatal_pending = err
                ws = self._ws
                if ws is not None:
                    await ws.close()
                return
            except SerinError as err:
                # Even an unchanged crev needs a successful post-replay read (7.6).
                self._retry_common = True
                _LOGGER.debug("static read failed: %s", err)
                return
            if not self._common_again:
                return

    async def refresh_common(self) -> CommonDocument:
        """Read ``GET /api/v1/common`` now and keep it."""
        expected = self.expected_id
        if expected is None and self.common is not None:
            expected = self.common.device.device_id
        state, revision = self.state, self._stream_crev
        document = await self.client.get_common(expected_id=expected)
        if state is not self.state or (
            revision != self._stream_crev and document.crev != self._stream_crev
        ):
            # Another replay or revision overtook this response (7.6). Never
            # apply obsolete entity policy while waiting for the next read.
            self._retry_common = True
            return document
        self._retry_common = False
        self.common = document
        self._common_event.set()
        self._emit(Event(EventType.COMMON))
        return document

    # ----- commands ----------------------------------------------------------

    async def zone_command(
        self,
        zone_id: str,
        kind: str,
        value: CommandValue,
        *,
        validate: bool = True,
        check: bool = True,
    ) -> CommandResult:
        """Send a zone command (section 10) and wait for its outcome.

        With ``validate``, the library checks the command against the zone's
        constraints and current mode first and raises
        :class:`SerinValidationError` without sending. With ``check``, any
        outcome but ``confirmed`` raises (see :func:`raise_for_outcome`).
        """
        kind = str(kind)
        if validate:
            self.validate_zone_command(zone_id, kind, value)

        async def post(rid: str) -> CommandResult | None:
            return await self.client.post_zone_command(zone_id, rid, kind, value)

        async def read(rid: str) -> CommandResult | None:
            return await self.client.get_zone_command(zone_id, rid, kind=kind, value=value)

        result = await self._command(post, read)
        return raise_for_outcome(result) if check else result

    async def set_power(self, zone_id: str, on: bool) -> CommandResult:
        return await self.zone_command(zone_id, Kind.POWER, "on" if on else "off")

    async def set_mode(self, zone_id: str, mode: str) -> CommandResult:
        """Set the mode; a member that is off is powered on first (S25)."""
        return await self.zone_command(zone_id, Kind.MODE, mode)

    async def set_setpoint(self, zone_id: str, temperature: Decimal | float | str) -> CommandResult:
        return await self.zone_command(zone_id, Kind.SETPOINT, decimal_text(temperature))

    async def set_setpoint_band(
        self, zone_id: str, heat: Decimal | float | str, cool: Decimal | float | str
    ) -> CommandResult:
        value = {"heat": decimal_text(heat), "cool": decimal_text(cool)}
        return await self.zone_command(zone_id, Kind.SETPOINT_BAND, value)

    async def set_fan(self, zone_id: str, fan: str) -> CommandResult:
        return await self.zone_command(zone_id, Kind.FAN, fan)

    async def set_vane(self, zone_id: str, vane: str) -> CommandResult:
        return await self.zone_command(zone_id, Kind.VANE, vane)

    async def set_hvane(self, zone_id: str, hvane: str) -> CommandResult:
        return await self.zone_command(zone_id, Kind.HVANE, hvane)

    async def filter_reset(
        self, addr: int, *, validate: bool = True, check: bool = True
    ) -> CommandResult:
        """Reset one unit's filter sign (10.8). With ``validate``, only while
        the unit offers it and its ``filter_sign`` reading is current and
        valid (7.5.4)."""
        if validate:
            self.validate_filter_reset(addr)

        async def post(rid: str) -> CommandResult | None:
            return await self.client.post_unit_command(addr, rid)

        async def read(rid: str) -> CommandResult | None:
            return await self.client.get_unit_command(addr, rid)

        result = await self._command(post, read)
        return raise_for_outcome(result) if check else result

    async def clear_issue(self, definition: str, subject: int) -> int | None:
        """Clear a ``unit_fault_recorded`` issue (11.3); returns ``seq``."""
        return await self.client.clear_issue(definition, subject)

    async def _command(
        self,
        post: Callable[[str], Awaitable[CommandResult | None]],
        read: Callable[[str], Awaitable[CommandResult | None]],
    ) -> CommandResult:
        adm = await self._admission()
        rid = make_request_id(adm)
        busy_retried = stale_retried = False
        while True:
            waiter = _Waiter()
            self._waiters[rid] = waiter
            try:
                try:
                    result = await self._post(post, rid)
                except SerinCommandBusyError:
                    if busy_retried:
                        raise
                    busy_retried = True
                    # 10.6: one retry after the next outcome message, or 5 s.
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._outcome_event.wait(), self.busy_retry)
                    continue
                except SerinStaleRequestIdError:
                    if stale_retried:
                        raise
                    stale_retried = True
                    adm = await self._next_admission(adm)
                    rid = make_request_id(adm)
                    continue
                if result is None:
                    result = await self._await_outcome(rid, waiter, read)
                return result
            finally:
                if self._waiters.get(rid) is waiter:
                    del self._waiters[rid]

    async def _post(
        self, post: Callable[[str], Awaitable[CommandResult | None]], rid: str
    ) -> CommandResult | None:
        """The POST, sent once more with the same id and body after a
        transport failure (10.2)."""
        try:
            return await post(rid)
        except SerinConnectionError as err:
            _LOGGER.debug("command POST failed (%s); sending it once more", err)
            return await post(rid)

    async def _await_outcome(
        self,
        rid: str,
        waiter: _Waiter,
        read: Callable[[str], Awaitable[CommandResult | None]],
    ) -> CommandResult:
        deadline = time.monotonic() + self.outcome_timeout
        while (remaining := deadline - time.monotonic()) > 0:
            done, _ = await asyncio.wait({waiter.future}, timeout=remaining)
            if not done:
                break
            outcome = waiter.future.result()
            if outcome is not None:
                return outcome
            # The stream was lost while the command ran: read it by id (10.7).
            with contextlib.suppress(SerinError):
                outcome = await read(rid)
            if outcome is not None:
                return outcome
            if self._stopping:
                break
            waiter.reset()
            if not self.connected:
                await self._wait_connected(deadline)
        # No outcome within the wait: read it by id once (10.6, S23).
        error: SerinError | None = None
        try:
            outcome = await read(rid)
        except SerinError as err:
            error = err
            outcome = None
        if outcome is not None:
            return outcome
        self._request_reattach()
        raise SerinCommandTimeoutError(f"no outcome for {rid}") from error

    async def _wait_connected(self, deadline: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._synced_event.wait(), max(0.0, deadline - time.monotonic()))

    def _request_reattach(self) -> None:
        """Close the stream so it attaches again at once (10.6)."""
        ws = self._ws
        if ws is not None and not ws.closed:
            self._reattach = True
            task = asyncio.ensure_future(ws.close())
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    def _lose_waiters(self) -> None:
        for waiter in self._waiters.values():
            waiter.resolve(None)

    async def _admission(self) -> str:
        """A current admission prefix, waiting for a boundary when the last
        one's generation has run out."""
        adm = self.adm
        expires = self.adm_expires
        if adm is not None and (expires is None or time.monotonic() < expires):
            return adm
        if adm is None and not self.connected and (self._task is None or self._task.done()):
            raise SerinNotReadyError("the stream is not attached: no admission prefix")
        return await self._next_admission(adm)

    async def _next_admission(self, used: str | None) -> str:
        """Wait for a boundary whose ``adm`` differs from ``used`` (10.2). A
        controller sends one within about a second of a change (S18)."""
        deadline = time.monotonic() + self.outcome_timeout
        while self.adm is None or self.adm == used:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if used is None:
                    raise SerinNotReadyError("no admission prefix arrived")
                raise SerinStaleRequestIdError("no new admission prefix arrived")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._boundary_event.wait(), remaining)
        return self.adm

    # ----- validation --------------------------------------------------------

    def validate_zone_command(
        self, zone_id: str, kind: str, value: CommandValue, *, mode: str | None = None
    ) -> None:
        """Raise :class:`SerinValidationError` if a command is invalid (7.5, 10.3, R6).

        Supply a requested mode to check a target before changing modes. The
        actual write always validates against the mode the zone reports.
        """
        if self.common is None:
            raise SerinNotReadyError("the static read is not loaded")
        zone = self.common.zone(zone_id)
        if zone is None:
            raise SerinValidationError(f"no zone {zone_id}")
        # Only a conflicting report proves replacement. Before the first
        # unit report, admission still owns the wait for a command prefix.
        if any(
            addr in self.state.units and not self.state.same_equipment(self.common, addr)
            for addr in zone.member_addrs
        ):
            raise SerinValidationError(f"zone {zone_id} equipment has changed")
        if kind == Kind.FILTER_RESET:
            raise SerinValidationError("filter_reset is a unit command (filter_reset())")
        element = zone.constraints.offered(kind)
        if element is None:
            raise SerinValidationError(f"zone {zone_id} does not offer {kind} now")
        if kind in (Kind.SETPOINT, Kind.SETPOINT_BAND):
            if mode is None:
                # The unit can recover before the observation's down status
                # changes. A retained mode alone cannot authorize a target.
                reading = self.state.zone_reading(zone_id, "mode")
                if (
                    reading is None
                    or not self.state.unit_available(reading.unit)
                    or not reading.is_current
                    or reading.status is not ObsStatus.OK
                ):
                    raise SerinValidationError(f"zone {zone_id} has no current mode")
                mode = reading.word
            else:
                modes = zone.constraints.offered(Kind.MODE)
                if modes is None or mode not in modes.options:
                    raise SerinValidationError(f"mode {mode!r} is not offered by zone {zone_id}")
            auto = mode in ("auto", "auto_heat", "auto_cool")
            if kind == Kind.SETPOINT_BAND and not auto:
                raise SerinValidationError("setpoint_band is sent in mode auto (7.5.2)")
            if kind == Kind.SETPOINT and auto and zone.constraints.offered(Kind.SETPOINT_BAND):
                raise SerinValidationError("zone takes a setpoint_band in mode auto (7.5.2)")
        if kind == Kind.SETPOINT:
            setpoint = zone.constraints.setpoint
            assert setpoint is not None
            number = parse_decimal(value) if isinstance(value, str) else None
            if number is None:
                raise SerinValidationError(f"setpoint {value!r} is not decimal text")
            rng = setpoint.range_for(mode)
            if rng is None:
                raise SerinValidationError(f"zone {zone_id} takes no setpoint in mode {mode}")
            if number not in rng or not on_grid(number, setpoint.step):
                raise SerinValidationError(
                    f"setpoint {value} is outside {rng.min}..{rng.max} or off the "
                    f"{setpoint.step} grid"
                )
            return
        if kind == Kind.SETPOINT_BAND:
            band = zone.constraints.setpoint_band
            assert band is not None
            if not isinstance(value, dict) or set(value) != {"heat", "cool"}:
                raise SerinValidationError("setpoint_band takes {heat, cool}")
            heat, cool = parse_decimal(value["heat"]), parse_decimal(value["cool"])
            if heat is None or cool is None:
                raise SerinValidationError("setpoint_band values are not decimal text")
            if heat > cool:
                raise SerinValidationError("setpoint_band heat is above cool")
            for side, number, rng in (("heat", heat, band.heat), ("cool", cool, band.cool)):
                if rng is None or number not in rng or not on_grid(number, band.step):
                    raise SerinValidationError(f"setpoint_band {side} {number} is not allowed")
            return
        if not isinstance(value, str) or value not in element.options:
            raise SerinValidationError(f"{kind} {value!r} is not offered by zone {zone_id}")

    def validate_filter_reset(self, addr: int) -> None:
        """Raise unless the unit offers the reset and its ``filter_sign``
        reading is current and valid (7.5.4)."""
        if self.common is None:
            raise SerinNotReadyError("the static read is not loaded")
        unit = self.common.unit(addr)
        if unit is None or unit.constraints.offered(Kind.FILTER_RESET) is None:
            raise SerinValidationError(f"unit {addr} does not offer filter_reset")
        reading = self.state.reading(addr, "filter_sign")
        if (
            reading is None
            or not self.state.unit_available(addr)
            or not self.state.same_equipment(self.common, addr)
            or not reading.is_current
            or reading.status is not ObsStatus.OK
        ):
            raise SerinValidationError(f"unit {addr} has no current filter sign reading")
