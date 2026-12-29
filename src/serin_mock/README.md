# Mock controller

Serves the Common API, version 1 ([`contract/common-api-v1.md`](../../contract/common-api-v1.md)),
from a fixture over real HTTP and WebSocket. For the integration's tests, the
conformance suite, and trying a client by hand.

```sh
python -m serin_mock serve --fixture hub            # http://127.0.0.1:8080, mode token
python -m serin_mock serve --fixture single         # mode none
python -m serin_mock serve --fixture hub --heartbeat 2 --command-delay 1
python -m serin_mock dump                           # rewrite fixtures/wire/
```

From Python:

```python
from serin_mock import start_mock

mock = await start_mock("hub", heartbeat_s=1, command_delay_s=0.05)  # port 0: a free port
...  # mock.url, mock.controller
await mock.close()
```

`start_mock` options: `auth` (`"token"` or `"none"`, default: the fixture's),
`password` (`None` for a password-free controller in mode `token`),
`heartbeat_s`, `generation_s` (request-id generation life, 300),
`command_delay_s` (time from admission to outcome), `token_places` (stream
places for tokens, 2), `request_delay_s` (time each request holds the
device), `host`, `port`. `serin_mock.thread.MockThread` runs one on a
background thread for synchronous callers.

## What it does

- Both modes. In mode `token`: password sign-in with the device-wide limit
  (5 failures in 60 s), four sessions, CSRF on every write, token minting
  (eight at most), sign-out, `DELETE /api/v1/tokens/{name}` for a session
  (the flow's leftover token, owner ruling R4), `DELETE /api/v1/token` for a
  token (`403 token-required` for a session), `401` with
  `WWW-Authenticate: Bearer`, stream close `4002` and `4003`.
- The static read as a static view (contract S31): a reading never changes
  the bytes of `GET /api/v1/common`; a constraint change, an update offer,
  a unit's first filter sign, or a zone that shows another unit (S32) does,
  and moves `crev`, which the at-once boundary carries.
- Described readings (contract 7.7) from a fixture's `readings` members:
  the descriptions at the top of the static read, each unit's keys with
  `polled`, and their values as ordinary `obs` messages. A fixture with
  none (the one-unit fixture) sends no `readings` member.
- The controller's health (contract 6.1) from a fixture's `health` member
  on `GET /api/v1/device`, with `uptime_s` counting on; `404` for a fixture
  with none (the one-unit fixture), `503 device-unavailable` on request. A
  test in the mock's own process stops the count with
  `controller.hold_uptime()`, so that what it asserts does not depend on
  how long it ran.
- The stream: replay in contract order, then changes, then a heartbeat every
  `heartbeat_s`; `n` from 1 with no gap; closes `1008`, `1013`, `4002`,
  `4003`.
- Commands: admission checks (`400`, `404`, `409` stale or busy, `422`
  reused), `202` then a `command` or `refused` message, then the readings
  that change; zone members that lack a kind are skipped; an unreachable unit
  is refused `unreachable`; values off the grid or out of range are refused
  `bad_arg`; a mode sent to an off zone powers it on first; `setpoint_band`
  takes `{"heat", "cool"}` as decimal text and writes both readings.
- The filter reset on `POST /api/v1/units/{addr}/commands` as serin-multi
  built it: `202` `{"request_id","pending":true}`, the read-back
  `GET /api/v1/commands/{id}?unit=&kind=&value=`, serin-multi's unit
  `command` message, the gate (a current filter sign, lit or clear, while
  the static read offers the reset for a sign of any age; no `404`), no refusal on reachability (an unreachable unit ends
  `unconfirmed`), and one running command shared with the zone route.
- Choices the contract leaves open (the mock's, not rules): a setpoint in
  `fan` mode, or in a mode with no range, is refused `bad_arg`;
  `setpoint_band` is accepted in any mode; on/off readings keep the case of
  the fixture (`ON` or `on`); Problem types use the namespace
  `tag:serin-mock.invalid,2026:serin`, so a client that matched on more
  than the slug fails against it.
- One request at a time: a lock holds every HTTP request (not the stream and
  not the hooks), and `GET /_mock/stats` reports the most requests seen in
  flight at once.

## Test hooks

`POST /_mock/<hook>` with a JSON body. They are the mock's own and no
controller serves them. All answer `200`, except `400` for a unit or key the
mock does not hold.

| Hook | Body | Effect |
|---|---|---|
| `reach` | `{"unit": 1, "reach": "unreachable"}` | unit, zone and readings change; `unit_unreachable` raised or cleared |
| `bus` | `{"bus": "down"}` | boundary with the new `bus`; `bus_down` raised; every unit unreachable |
| `stream/drop` | `{}` | every stream connection ends with no close frame |
| `stream/skip` | `{}` | the next message's `n` skips one number |
| `tokens/revoke` | `{}` | every token revoked; their streams close `4002` |
| `password` | `{"password": "..."}` or `null` | password set or removed; tokens and sessions end |
| `constraint` | `{"target": "zone", "id": "z4", "element": {...}}` | one constraint element replaced; `crev` moves; a boundary at once and no zone or unit message (contract 7.6) |
| `update` | `{"available_version": "1.6.0"}` (none: current) | `device` message; `crev` moves; boundary |
| `obs` | `{"unit": 1, "key": "intake_temp", "value": "22.0"}` | one reading changes |
| `reading/polled` | `{"unit": 51, "key": "lev1", "polled": true}` | one described key's `polled` changes, as when a person changes detailed polling; `crev` moves; a boundary at once (contract 7.7) |
| `reading/add` | `{"unit": 4, "key": "gas_pipe_temp", "polled": false, "description": {"name": ..., "kind": ..., "unit": ..., "quantity": ...}}` | the unit can carry one more described key; the description joins the top level unless the key is described there (then it may be left out); `crev` moves |
| `reading/remove` | `{"unit": 4, "key": "gas_pipe_temp"}` | the key leaves the unit's list, and its description leaves when no unit carries it (rule 4); `crev` moves |
| `unconfirm-next` | `{}` | the next command ends `unconfirmed` and changes nothing |
| `stream/drop-refused` | `{"count": 1}` | the next `count` `refused` messages are not sent, as when the controller's refusal ring overflows (S23); the outcome stays readable by id |
| `generation/roll` | `{}` | a new request-id generation now; the old one retires |
| `fault` | `{"unit": 8, "code": "6602"}` | `fault` reading, and `unit_fault_recorded` raised for the unit's `addr` (S28) with `fault_code` |
| `health` | `{"health": {"uptime_s": 4, "reset_reason": "sw", "wifi": {"rssi_dbm": -61}}}`, `{"health": null}` or `{"unavailable": true}` | another health document, as after a restart, with `uptime_s` counting on from now; `null`: the route answers `404`; `unavailable`: it answers `503` until set `false` (contract 6.1) |

`GET /_mock/txt` returns the TXT record the controller would announce (the
mock has no mDNS responder). `GET /_mock/stats` returns request counts.
