# Conformance suite

Checks a host against the Common API, version 1
([`contract/common-api-v1.md`](../../contract/common-api-v1.md)).

```sh
# Against the mock: the hub and the one-unit fixture, each in mode token and
# mode none. This is what CI runs.
python -m serin_conformance --commands

# Against a real controller. Read-only.
python -m serin_conformance --host 192.0.2.10 --token "$SERIN_TOKEN"

# The same, and one harmless command.
python -m serin_conformance --host 192.0.2.10 --token "$SERIN_TOKEN" --commands
```

It is pytest: every pytest option works, and `pytest src/serin_conformance/suite`
runs the same tests.

## What it checks

| Group | Test | Contract |
|---|---|---|
| Discovery | `GET /api/v1/common` with no credential answers `200` (mode `none`) or `401` with `WWW-Authenticate: Bearer` (mode `token`) | 4.3 |
| Discovery | the mDNS TXT record: every key, and `id`, `auth` and `common` agreeing with what the host serves. Needs `pip install zeroconf`; skipped with a reason for a host that has no record | 4.1 |
| Static read | every member of `GET /api/v1/common`, zone and unit consistency, the constraint rules (the six kinds always listed, the one vocabulary of fan and vane words in its order, mode order, `setpoint_band` in place of the two retired kinds, no `filter_reset` on a zone, setpoint ranges on the grid with a key for each mode offered, setpoint `available` while any range is known), the described readings (every key on a unit described at the top, each key once in each list, a known `kind`; named keys may be listed), and the static view: no member that follows the bus or the current mode (S31). A host at `common.version` 0 is reported once as serving a draft | 7 |
| Version and mode | `common.version` at least 1; TXT `common`, `id` and `auth` equal to the document and the probe | 3, 5 |
| Controller's health | `GET /api/v1/device`, an optional route: the type of each member the host sends and the `reset_reason` word. Skipped with a reason for a host that answers `404` | 6.1 |
| Stream | the handshake echoes `serin.v1`; one fresh attach read to `replay_end` and the first heartbeat; replay order; every message's members; `n` with no gap; every unit and zone of the static document in the replay; readings' words and numbers, also of described `number` and `onoff` readings; issue subjects; `crev` equal to the document's | 9, 8, 11 |
| Commands, with `--commands` | one `power` command carrying the value the zone already reads; its `202`/`200` answer, its `command` message within 25 s (a `refused` one may be skipped, S23), and the read-back | 10 |

## Safe against a real controller

- **Read-only by default.** Without `--commands` it sends only `GET` requests
  and one stream attach. It never signs in, mints a token or changes
  anything. In mode `token`, give it a token with `read` scope (`control`
  for `--commands`) made in the controller's settings.
- **One request at a time.** Its HTTP client allows one connection, and the
  tests run one after another. It holds at most one stream place, and only
  while a stream test runs.
- **`--commands` changes nothing it can avoid changing.** It sets a zone's
  power to the value the zone already reads. The unit still receives a
  write. Choose the zone with `--command-zone z<N>`.

## Findings, not first failures

Each test collects every difference it finds before it fails, and the run
ends with a "Common API findings" section listing them per host, for
example:

```
host 192.0.2.10: 3 finding(s)
  - common/device: lacks member 'update'
  - stream boundary n=88: lacks member 'adm'
  - stream replay: 0 'device' messages, expected exactly 1
```

`--report findings.json` writes the same list as JSON.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--host HOST[:PORT]` | the mock | the controller to check |
| `--token VALUE` | `$SERIN_TOKEN` | an API token, for mode `token` |
| `--commands` | off | also send one harmless command |
| `--command-zone z<N>` | the first usable | the zone for `--commands` |
| `--outcome-wait S` | 25 | how long to wait for the command's outcome on the stream before reading it by id |
| `--heartbeat-timeout S` | 35 | how long to wait for a heartbeat after `replay_end` |
| `--discovery-timeout S` | 5 | how long to browse mDNS |
| `--report PATH` | none | write the findings as JSON |
