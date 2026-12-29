# aioserin

The asynchronous Python client library for the Serin Common API, version 1
(`contract/common-api-v1.md` in the repository `Serin-Labs/serin-homeassistant`). It gives an
integration everything the contract offers and nothing device-specific
beyond it. Typed (`py.typed`, strict mypy), fully async, built on `aiohttp`.

Each PyPI version matches a tag `aioserin-v<version>` of that repository.

## Use

```python
import aiohttp
from aioserin import AuthMode, SerinClient, SerinController, TxtRecord, Offer

async with aiohttp.ClientSession() as session:
    # Discovery (4.1): offer only what the TXT record says is a Common API host.
    record = TxtRecord.parse(discovery_info.properties)
    if record.offer() is not Offer.OFFER:
        ...

    client = SerinClient(session, "192.0.2.10")  # host, port 80
    probe = await client.probe()  # mode token or none (4.3)
    if probe.auth is AuthMode.TOKEN:
        # The password is used once and not kept (5.2). Without one, a
        # controller with a password raises SerinPasswordRequiredError.
        minted = await client.obtain_token("ha-0f1e2d3c", password)
        store(minted.value)
    document = await client.get_common(expected_id=record.id)  # 4.4

    controller = SerinController(client, expected_id=record.id)
    controller.add_listener(on_event)  # or: async for e in controller.events()
    await controller.start()
    await controller.wait_ready(timeout=30)

    await controller.set_mode("z1", "heat")  # powers the zone on first (S25)
    await controller.set_setpoint("z1", 22.5)
    await controller.filter_reset(4)  # a unit command (10.8)
    await controller.clear_issue("unit_fault_recorded", 7)

    await controller.stop()
    await client.revoke_token()  # when the user removes it (5.4)
```

## Public surface

| Name | What it is |
|---|---|
| `TxtRecord.parse(properties)`, `.offer()` → `Offer` | the TXT record (text or bytes) and whether to offer the host: `OFFER`, `NOT_SERIN`, `NO_COMMON_API` (Pro tier), `NO_ID`, `UNKNOWN_AUTH`, `VERSION_TOO_LOW` |
| `is_serin_hostname`, `ZEROCONF_MATCHER`, `DHCP_MATCHERS` | section 4.2 and Home Assistant's matchers |
| `SerinClient(session, host, *, port, token, request_timeout, min_version)` | HTTP, one request at a time: `probe()`, `obtain_token(name, password)`, `revoke_token()`, `get_common(expected_id=)`, `post_zone_command` / `get_zone_command`, `post_unit_command` / `get_unit_command`, `clear_issue`, `get_health()` |
| `SerinController(client, *, expected_id, reconnect, …)` | the stream kept attached: `start()`, `stop()`, `run()`, `wait_ready()`, `add_listener()`, `events()`, `refresh_common()`; commands `zone_command()`, `set_power/mode/setpoint/setpoint_band/fan/vane/hvane()`, `filter_reset()`, `clear_issue()`; `validate_zone_command()`, `validate_filter_reset()` |
| `controller.common` | the last `CommonDocument` (units, zones, `Constraints` with `SetpointConstraint.range_for(mode)` and `SetpointBandConstraint`, and the described readings: `readings` by key, `Unit.readings`, `described(addr)`) |
| `controller.state` | the `LiveState`: `units`, `zones`, `readings[addr][key]`, `issues[(def, subject)]`, `device`, `bus_down`, `unit_available()`, `zone_reading()`, `zone_mode()` |
| `controller.boundary`, `.adm`, `.adm_expires`, `.crev`, `.bus_hint`, `.available` | the last `boundary` and the stream's state |
| `Event(type, message, error)`, `EventType` | `CONNECTED`, `SYNCED`, `MESSAGE`, `COMMON`, `DISCONNECTED`, `STOPPED` |
| messages | `DeviceMessage`, `ZoneMessage`, `UnitMessage`, `ObsMessage` (`number`, `is_on`, `word`, `is_current`), `SeenMessage`, `CondMessage`, `BoundaryMessage`, `OutcomeMessage`, `UnknownMessage`; `parse_message()` |
| `CommandResult` | `outcome`, `ns_reason`, `category`, `source` (`post`, `stream`, `readback`); `raise_for_outcome()` |
| described readings | `ReadingDescription` (`key`, `name`, `kind`, `unit`, `quantity`, `quantity_word`), `UnitReading` (`key`, `polled`, `role`, `name`, `presentation`, `poll_controlled`), `DescribedReading`, `ReadingKind`, `Quantity` and `READING_KEYS`, the named keys a client skips in the described lists (contract 7.7 rule 2) |
| the controller's health | `ControllerHealth` (`uptime_s`, `reset_reason`, `reset_reason_word`, `has_wifi_signal`, `wifi_rssi_dbm`), `ResetReason`, `last_start()`, `START_TOLERANCE_S` and `START_DRIFT` (contract 6.1) |
| helpers | `decimal_text`, `parse_decimal`, `problem_slug`, `make_request_id`, `token_name_for`, `not_sent_category` |

### Exceptions

Every exception is a `SerinError`; those from a Problem answer carry
`status`, `slug` (matched after the last `:`, or `#` in an IANA URI) and
`problem`.

```
SerinError
├── SerinConnectionError ── SerinTimeoutError
├── SerinProtocolError                  a document or message breaks the contract
├── SerinNotCommonApiError              not a Common API controller (4.3)
├── SerinIdentityMismatchError          device_id differs (4.4)
├── SerinVersionError ── SerinDraftVersionError   below the minimum; version 0
├── SerinAuthError
│   ├── SerinAuthenticationError ── SerinBadCredentialsError   401 / close 4002; wrong password
│   ├── SerinPasswordRequiredError, SerinRateLimitedError (retry_after),
│   │   SerinHostNotRecognizedError, SerinInsufficientScopeError (required_scope),
│   │   SerinTokenNameInUseError, SerinTokenStoreFullError
├── SerinApiError ── SerinUnavailableError        any other Problem; branch on slug
├── SerinCommandError (result)
│   ├── SerinValidationError, SerinNotReadyError
│   ├── SerinCommandNotSentError (reason, category), SerinCommandUnconfirmedError
│   ├── SerinCommandBusyError, SerinStaleRequestIdError, SerinControllerRestartingError
│   └── SerinCommandTimeoutError
└── SerinStreamError
    ├── SerinStreamClosedError (code, reason), SerinStreamGapError
    └── SerinHeartbeatTimeoutError
```

## Behaviour an integration can rely on

- **One request at a time** per `SerinClient` (section 2). Use one client per
  controller; two clients of one controller can send two at once.
- **Cookies.** The token flow carries `serin_sid` itself and removes it from
  the session's jar when it signs out, so Home Assistant's shared session
  (whose jar refuses cookies of IP hosts) works; no `CookieJar(unsafe=True)`
  is needed.
- **Token flow.** One sign-in with an empty body, one with the password when
  the controller asks for one, never a second password attempt; `409
  token-name-in-use` deletes the token of exactly that name and mints once
  more (R4); sign-out always follows a session (S4).
- **Stream.** Subprotocol `serin.v1`, no query, nothing sent. The replay is
  built into a new `LiveState` that replaces the old one at `replay_end`, so
  nothing stale lingers; listeners get `SYNCED` then one `MESSAGE` per live
  message. `n` is checked; a gap closes and attaches again. 75 s without a
  `boundary` closes and attaches again. The close code is read from the
  CLOSE frame. `4002` and `4003` stop the controller (`STOPPED` with the
  error); every other close attaches again with exponential backoff (1 s to
  60 s, ±20 %, at least 5 s after `1013`, reset after a `replay_end`).
- **Static read.** Read after every `replay_end`, and again when a
  `boundary` shows another `crev`, or a `zone`/`unit` message shows a `crev`
  not seen before. A read that names another `device_id` stops the
  controller with `SerinIdentityMismatchError`.
- **Commands.** A fresh request id from the last `adm` (waiting for the next
  `boundary` when `adm_ms` has run out). Outcomes match on `request_id`
  alone: a `200` answer is the outcome at once, else the first `command` or
  `refused` message; ids of other clients are ignored. With no outcome in
  25 s, or after a lost stream, the outcome is read by id; with none there,
  `SerinCommandTimeoutError` and the stream attaches again. `409
  command-busy`: one retry after the next outcome message or 5 s. `409
  stale-request-id`: one retry with a new id from the next prefix. A
  transport failure on the `POST`: one resend with the same id and body.
- **Validation** (on by default, `validate=False` to skip): the kind must be
  offered; words must be in the constraint's `enum` and known to the Common
  API; a setpoint must be decimal text on the grid inside the range of the
  zone's current mode, never in `fan` (R6); `setpoint_band` only in `auto`,
  `heat` not above `cool`, each on the grid in its range; the filter reset
  only while the unit offers it and its `filter_sign` reading is current and
  valid (7.5.4).
- **Described readings** (contract 7.7, since 0.2.0). Read leniently, element
  by element (N11): a malformed element is skipped, a second element with the
  same key is skipped, a unit's key with no description at the top is left
  out of `described(addr)`, a `polled` that is not a boolean is `False`, an
  unknown `kind` is `ReadingKind.UNKNOWN`, and an unknown `quantity` word is
  `NUMBER` or `TEXT` by kind (`BOOLEAN` for `onoff`; the word stays in
  `quantity_word`). A malformed `readings` never fails the static read. A
  controller that sends none gives empty lists and nothing else changes.
  `described(addr)` includes the unit's optional `role` (`power_report` or
  `running`). Unknown or missing roles give `None`.
  The stream's state holds every reading the controller sends, described or
  not, in `state.readings[addr][key]`; `ObsMessage.known` stays true only for
  the named keys of section 8.
- **The controller's health** (contract 6.1, since 0.4.0). `get_health()`
  reads the optional route `GET /api/v1/device`: `None` when the controller
  does not serve it (`404`), `SerinUnavailableError` on `503`. Every member
  is optional and read leniently: one that is absent or of the wrong JSON
  type is `None`, and `has_wifi_signal` says whether `wifi.rssi_dbm` was
  sent at all, as a number or `null`. A reset reason the library does not
  know is `ResetReason.UNKNOWN`; the controller's word stays in
  `reset_reason_word`. The library does not poll: the caller reads at most
  once a minute, and once when the stream attaches again, and only while
  the stream is attached. `last_start()` gives the time of the last start
  and keeps the value from read to read, so it changes only at a new start:
  a lower `uptime_s`, or a value later than the kept one by more than
  `START_TOLERANCE_S` plus `START_DRIFT` of the uptime (since 0.4.1; 0.4.0
  used a fixed minute, which the drift between the controller's counter and
  the client's clock passed after some weeks with no start). A client clock
  that was set back changes nothing; one set forward by more than the
  allowance gives a new value.
- **Availability.** Use `state.bus_down` (the `bus_down` issue), not
  `boundary.bus` (N1); a unit is available while its `reach` is
  `reachable`; issue entities follow only the controller's availability.

## Development

From the repository root, with the root project installed (`pip install
--no-deps -e .`, for the mock controller):

```sh
pip install --no-deps -e packages/aioserin
cd packages/aioserin
mypy
pytest --cov=aioserin --cov-report=term-missing
```

Lint and format run from the root with `ruff check .` and `ruff format
--check .`. The tests start mock controllers on 127.0.0.1 and never reach
another host.
