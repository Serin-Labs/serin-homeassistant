# Fixtures

Two invented controllers. Nothing here was captured from a real device:
the identifiers use a locally administered MAC prefix (`02...`), and the
names, model codes and fault codes are made up. A fixture captured from a
real controller must be redacted before it is committed here: MAC
addresses, serial numbers and Wi-Fi network names.

| File | Shape | Mode | What it shows |
|---|---|---|---|
| `hub.json` | twenty units in twelve zones | `token` | a one-unit zone (`z4`), a three-unit zone (`z1`), a four-unit zone (`z10`), two outdoor units (`51`, `52`), an unreachable unit (`5`), a recorded fault (unit `7`, whose equipment identity `107` differs from its address; the issue's subject is the address, `7`), a recorded fault with no `fault_code` (unit `14`, evidence no longer held), a lit filter sign (unit `4`), a cooling-only unit (`6`), a three-speed fan without auto (`7`), a defrosting and a preheating unit, a horizontal vane on one member of a zone, a reading neither named nor described (`service_counter` on unit `1`), a cleared issue, and described readings (contract 7.7): 28 descriptions at the top, among them every `quantity` word (`room_temperature`, `temperature`, `temperature_delta`, `frequency`, `voltage`, `current`, `pressure` in MPa, `percent`, `pulse`, `step`, `number`, `boolean`, `text`), a word a client does not know (`duty_cycle`), all four kinds, a name in capitals (`BUS BAR VOLTAGE`), and eight named keys a client skips (`intake_temp`, `compressor_hz`, and the command kinds' `power`, `mode`, `target_temp`, `fan`, `vane`, `hvane`; contract 7.7 rule 2); each indoor unit lists the named `power`, `mode`, `target_temp`, `fan` and `vane` and three described keys, one of them not polled (unit `1` also lists the named `hvane` and `intake_temp`), except unit `6`, which has no `readings` member; outdoor unit `51` lists 18 keys (one of them the named `compressor_hz`), four of them not polled and one polled key with no value yet (`oil_recovery`); outdoor unit `52` lists five; and the controller's health (contract 6.1), with every member |
| `single.json` | one unit, zone `z1` | `none` | outdoor readings on the one unit, `setpoint_band` in `auto`, a CN105 unit's fan and vane choices in the Common API's words (including `quiet` and `split`), horizontal vane positions, measured power and energy, no described readings (a firmware that sends no `readings` member), and no health route (`GET /api/v1/device` answers `404`) |

`wire/` holds what the mock serves from each fixture: `common.json` (the
answer to `GET /api/v1/common`) and `replay.jsonl` (the stream's replay up
to `replay_end`, one message per line). They are generated, and a test
fails when they are out of date:

```sh
python -m serin_mock dump --out fixtures/wire
```

## Format

A fixture is the mock's input, not a wire document. Its members:

| Member | Meaning |
|---|---|
| `shape` | `hub` or `single`; informative |
| `auth` | `token` or `none` |
| `password` | the controller password in mode `token`, or `null` for a password-free controller |
| `dhcp_hostname` | the DHCP host name the controller would send |
| `txt` | TXT keys beyond the ones the mock derives (for example `tier`) |
| `device`, `name` | as in `GET /api/v1/common` |
| `health` | optional: the answer to `GET /api/v1/device`, the controller's health (contract 6.1); the mock counts `uptime_s` on from the value written. Left out, the route answers `404` |
| `bus` | `up` or `down` at start |
| `constraint_sets` | named lists of constraint elements, so units can share one |
| `readings` | optional: the top-level descriptions of described readings, as in `GET /api/v1/common` (contract 7.7). Left out, the document has no `readings` member |
| `zones` | `id` and `name`; optional `constraints` (a set name, held fixed), otherwise those of the unit the zone shows, without `filter_reset` (contract S32). Members are the indoor units whose `zone_id` names the zone, the lowest address leading |
| `units` | `addr`, optional `equipment_id` (default `addr`), `cls`, optional `model` (left out where the firmware has no name for the unit, as on the hub), `zone_id`, optional `name`, `constraints` (a set name), `obs` (key to value text), optional `reach` (default `reachable`), optional `climate_action` (default derived from the readings), optional `obs_age_s` (how old its readings are at start), optional `readings` (`[{"key", "polled"}]`, each key described at the top; left out, the unit object has no `readings` member) |
| `controller_issue_defs` | Optional list of controller issue definitions, including `bus_down`. Omit to exercise an older producer. Controller issues have subject zero. |
| `issues` | `cond` members: `def`, `subject` (`0`, or a unit's `addr`), `state`, `occurrence_id`, and `fault_code` where the controller still holds it |

The mock fills in `available` on `filter_reset` (true while the unit has a
`filter_sign` reading of any age; the value in the fixture is ignored) and
everything the stream needs (`crev`, `adm`, ages, sequence numbers). The
setpoint element is served as the fixture writes it, with no `range`: the
static read is a static view (contract S31).
