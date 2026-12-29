# The Serin Common API, version 1

This is the contract between a Serin controller and an integration such as
the Home Assistant integration in this repository. A firmware that serves
everything this document marks as required works with every integration
written to it. An integration written to this document holds no code for
one firmware.

It is written so that a firmware author can build from it alone. The JSON
Schemas in [`schema/`](schema/) describe the same documents and messages
for machines; where a schema and this text disagree, this text is right and
the schema is a bug.

**Status:** version 1, draft. Points marked **Settled here** were left open
by the design this document makes concrete and were decided while writing
it; Appendix A lists them. Points marked **Owner ruling** were decided by the
owner on 2026-12-19 and later; Appendix C lists them. Appendix D lists the
questions not ruled yet.

## Contents

1. [Words](#1-words)
2. [General rules](#2-general-rules)
3. [Versions](#3-versions)
4. [Finding a controller](#4-finding-a-controller)
5. [Authentication](#5-authentication)
6. [Routes](#6-routes)
7. [The static read: `GET /api/v1/common`](#7-the-static-read-get-apiv1common)
8. [Readings](#8-readings)
9. [The stream](#9-the-stream)
10. [Commands](#10-commands)
11. [Issues](#11-issues)
12. [A one-unit firmware](#12-a-one-unit-firmware)
13. [Conformance](#13-conformance)
- [Appendix A: points settled here](#appendix-a-points-settled-here)
- [Appendix B: problem types](#appendix-b-problem-types)
- [Appendix C: owner rulings](#appendix-c-owner-rulings)
- [Appendix D: not ruled yet](#appendix-d-not-ruled-yet)

## 1. Words

**MUST**, **MUST NOT**, **SHOULD** and **MAY** have their RFC 2119 meaning.

| Word | Meaning |
|---|---|
| Controller | The Serin device. It serves this API |
| Client | The program that uses this API, such as an integration |
| Unit | One indoor or outdoor unit the controller reads. A unit has a bus address, `addr` (0 to 255), and an equipment identity, `equipment_id` |
| Zone | One or more indoor units that the controller commands together. A zone has an identifier `z<N>` |
| Reading | One current value of one field of one unit, such as room temperature. On the stream, an `obs` message |
| Named reading | A reading whose key section 8 names. A client knows what it means |
| Described reading | A reading whose key the controller describes in `GET /api/v1/common` (7.7): its name, kind, unit and quantity. A client learns it from the document |
| Constraint | What a command of one kind may carry for one unit or zone: whether it is available, and its values or ranges |
| Issue | A present or recently cleared condition: a definition applied to a subject |
| Authentication mode | `token` or `none`. See section 5 |
| Common API version | One integer. See section 3 |
| Hub | A controller with many units in zones |
| One-unit firmware | A controller with exactly one indoor unit. Section 12 says how it presents itself |

## 2. General rules

**Transport.** Plain HTTP/1.1 on TCP port 80 of the controller's IPv4
address, and a WebSocket on the same port. No TLS. Every path in this
document is absolute and starts with `/api/v1`.

**Bodies.** Request and answer bodies are JSON objects in UTF-8, with
`Content-Type: application/json`. A refusal is a Problem Details object
(RFC 9457) with `Content-Type: application/problem+json` and at least the
members `type`, `title` and `status` (Appendix B).

**One request at a time.** A controller MAY serve only one HTTP request at a
time and queue the others. A client MUST NOT have more than one HTTP request
open to one controller at any moment. The stream (section 9) is a separate,
long-lived connection and does not count as an open request.

**Units of measure.** Temperatures are degrees Celsius. Power is watts.
Energy is kilowatt-hours. Frequency is hertz. Times on the wire are
integers: `_us` members are microseconds, `_ms` members are milliseconds,
`_s` members are seconds.

**Numbers as text.** A reading's value (section 8) and a command's value
(section 10) are JSON strings, never JSON numbers; a `setpoint_band`
command's value is an object whose two members are such strings (10.3,
owner ruling R8). A numeric one is a
decimal with `.` as the separator, an optional leading `-`, and no exponent
and no unit: `"22.5"`, `"-3.00"`, `"48"`. A client parses it as a decimal
number and does not depend on the count of decimal places. **Settled here
(S1).**

**Words.** Enumerated values are lowercase ASCII words with `_` as the
separator, except where section 8 says otherwise.

**Additive within a version.** Within one Common API version:

- a member present in a document or message stays, keeps its name, its JSON
  type and its meaning;
- new members, new message kinds, new enumerated words and new routes may
  be added at any time;
- a client MUST ignore a member it does not know, a message kind it does
  not know, and a route it does not use;
- a client MUST treat an enumerated word it does not know as "unknown", not
  as an error.

**Required, optional.** In the tables below, **req** means a controller
MUST send the member, **opt** means it MAY. A required member whose value
can be absent is sent as `null`, never left out.

## 3. Versions

The Common API version is one integer. This document is version `1`.

- A controller states the version it serves in the TXT record (`common`,
  section 4) and in `GET /api/v1/common` (`common.version`, section 7). The
  two MUST be equal.
- The version rises when the Common API gains something a client may rely
  on. A controller that serves version *N* serves everything versions 1 to
  *N* require.
- A controller MAY serve a higher version than a client knows. The client
  uses what it knows.
- A client states the lowest version it needs. Below it, the client does
  not set up and tells the user to update the controller's firmware.
- The Common API version is apart from `/api/v1`. `v1` names the path
  prefix; it does not change with the Common API version.

## 4. Finding a controller

### 4.1 mDNS

A controller SHOULD advertise itself with mDNS and DNS-SD:

| Item | Value |
|---|---|
| Service type | `_http._tcp` |
| Port | 80 |
| Address | the controller's Wi-Fi station IPv4 address |

Its TXT record holds these keys, at most 200 bytes in all:

| Key | Value | | Meaning |
|---|---|---|---|
| `txtvers` | `1` | req | the version of this TXT schema |
| `api` | `1` | req | the HTTP API's path prefix version: `/api/v1` |
| `tier` | `standard` or `pro` | opt | the image's tier. A firmware with no tier leaves the key out |
| `path` | `/` | req | the path of the controller's own web page |
| `id` | 12 lowercase hex characters | req | the controller's identifier, the same value as `device.device_id` in `GET /api/v1/common` |
| `vendor` | `serin` | req | the key a client matches on |
| `auth` | `token` or `none` | req | the authentication mode (section 5) |
| `common` | a decimal integer, `1` | req | the Common API version (section 3) |

**Settled here (S2).** The keys are sent in the order of this table, with
`tier` left out where it does not apply. A client does not depend on the
order. A controller that cannot read its identifier leaves `id` out rather
than sending an empty value, and is not conforming until it can.

The record names nothing else: no firmware version, serial number, host
name or instance name.

A client finds Serin controllers by browsing `_http._tcp` and keeping the
records with `vendor=serin`. Home Assistant's matcher is:

```json
"zeroconf": [{"type": "_http._tcp.local.", "properties": {"vendor": "serin"}}]
```

A record with `vendor=serin` and no `common` key is a Serin controller that
does not serve the Common API (serin-multi's Pro tier is one). A client
does not offer it.

### 4.2 DHCP host name

A controller's DHCP host name starts with `serin-` in any letter case, for
example `serin-3f2a` or `Serin-3F2A`. A firmware whose mDNS responder cannot
carry the service above relies on this and on manual entry of its address.

```json
"dhcp": [{"hostname": "serin-*"}, {"registered_devices": true}]
```

### 4.3 Learning the mode without a TXT record

A client that found a controller by DHCP or was given its address reads
`GET /api/v1/common` with no credential:

| Answer | Meaning |
|---|---|
| `200` with the document of section 7 | the mode is `none` |
| `401` with the header `WWW-Authenticate: Bearer` | the mode is `token` |
| anything else, or no HTTP answer | not a controller that serves the Common API |

The `401` carries no identity of the controller. **Settled here (S3):** the
`401` body is the Problem Details object of Appendix B; a client reads only
the status and the header.

### 4.4 Confirming the controller

After it has a credential, a client reads `GET /api/v1/common` and checks
that `device.device_id` equals the TXT `id` it discovered. The identifier is
stable across renames, address changes, firmware updates and factory
resets, so a client uses it as the controller's unique identity.

## 5. Authentication

A controller declares one authentication mode.

| Mode | Meaning |
|---|---|
| `none` | The controller asks for no credential on any Common API route or on the stream. A request that carries an `Authorization` header is served as if it did not |
| `token` | Every Common API route and the stream need a credential: an API token, or a browser session. A client of this API uses a token |

`none` is not the same as password-free. A password-free controller that
still needs a session or a token declares `token`.

### 5.1 Mode `token`

**Presenting a token.** `Authorization: Bearer <value>` on every request,
and on the WebSocket handshake request of the stream. A token never goes in
a URL.

**Scopes.** A token holds a set of scopes. The Common API uses three:

| Scope | Reaches |
|---|---|
| `read` | every read, and the stream |
| `respond` | clearing an issue (section 11.3) |
| `control` | commands (section 10) |

A client of this API asks for `read respond control`. It does not ask for
`admin`, and it does not accept a token that a person minted and pasted.

**Refusals.**

| Status | When | Client action |
|---|---|---|
| `401` with `WWW-Authenticate: Bearer` | no credential, or an invalid, expired or revoked token | reauthenticate (5.3). Sending the same token again cannot succeed |
| `403`, type `insufficient-scope`, member `required_scope` | the token lacks the route's scope | treat as a setup error; reauthenticating mints a token with the right scopes |

Every `401` under `/api/v1` carries `WWW-Authenticate: Bearer` and no other
status does. The stream refuses with close codes instead (section 9.2).

A controller revokes every token when its password is set or changed, and
erases them on a factory reset.

### 5.2 Getting a token

The client needs the controller's password once, or none on a password-free
controller. It never stores the password.

1. `POST /api/v1/auth/login` with an empty body (no bytes, `Content-Length:
   0`).
   - `200`: the controller is password-free. A session is open. Go to
     step 3.
   - `400`: a password is set. The empty attempt does not count toward the
     sign-in limit.
   - `421`, type `host-not-recognized`: the controller is password-free and
     the request's `Host` header named neither the address the request
     arrived at nor the controller's own host name. Tell the user to enter
     the controller's IP address or its `serin-xxxx.local` name.
2. Ask the user for the password once. `POST /api/v1/auth/login` with
   `{"password":"<password>"}`.
   - `200`: a session is open.
   - `401`, type `bad-credentials`: show the error and stop. Do not try
     again without the user: the sign-in limit is device-wide, and a client
     that retries locks the household's browsers out.
   - `429`, type `rate-limited`, with `Retry-After`: too many wrong
     passwords on this controller in the last 60 seconds. Show it and stop.
   - `503`, type `temporary-reduced-capacity`: the controller could not
     check the password now. This is not a wrong password. The user may try
     again later.

   A `200` answer's body is `{"csrf","client","password_set","prefs"}` and
   it sets the cookie `serin_sid`. Keep the cookie and the value of `csrf`
   for steps 3 and 4.
3. `POST /api/v1/tokens` with the cookie, the header `X-Serin-CSRF: <csrf>`
   and the body
   `{"name":"ha-<8 lowercase hex>","scopes":"read respond control"}`.
   `scopes` is one string of space-separated words. The name is 1 to 32
   characters of `A-Z a-z 0-9 . _ -`; the Home Assistant integration uses
   `ha-` and the first 8 hex digits of its instance identifier.
   - `201`: `{"name","scopes","created_us","created_epoch","value","shown_once":true}`.
     `value` is the token. It is shown this once.
   - `409`, type `token-name-in-use`: a token with this name exists, left
     by an earlier setup of the same client. **Owner ruling (R4):**
     `DELETE /api/v1/tokens/<that name>` with the same cookie and
     `X-Serin-CSRF`, then send step 3 once more. The delete answers `204`,
     or `404` type `no-such-token` when the token went away meanwhile; both
     go on to the second mint. A stream that token held closes `4002`. The
     client deletes no token of any other name. A second `409` is an error
     shown to the user.
   - `507`, type `token-store-full`: the controller holds as many tokens as
     it can (eight on serin-multi). Tell the user to delete one.
4. `POST /api/v1/auth/logout` with the cookie and `X-Serin-CSRF`. `204`. A
   controller holds few sessions (four on serin-multi), and a session left
   open can sign a household browser out.
5. Keep the token. Discard the password, the cookie and the CSRF value.

**Settled here (S4).** Step 4 is sent even when step 3 failed, whenever
step 1 or 2 opened a session.

**A token on a controller the client cannot use.** In mode `token`, the
static read needs a credential, so a client learns `common.version` only
after it minted a token. A client that minted a token in step 3 and then
reads `common.version` `0`, or a version below the lowest it needs
(section 3), revokes that token (5.4) before it stops, and tells the user
to update the controller's firmware. It does not keep the token for a later
attempt: the next setup mints again (R4).

### 5.3 Reauthentication

The steps of 5.2 again. A client starts them when a request answers `401`
or the stream closes `4002`. Because setting a password revokes every
token, a client set up on a password-free controller reauthenticates on the
day the owner sets the first password.

### 5.4 Revoking its own token

`DELETE /api/v1/token` with `Authorization: Bearer <value>` revokes the
token that presents it, at any scope. A client calls it when the user
removes it, so the token does not keep one of the controller's token
places.

**Settled here (S5)**, with the design's `403` for a session:

- No body. `204` with no body when the token was revoked.
- `401` with `WWW-Authenticate: Bearer` when the request carries no
  credential, or a bearer token the controller does not hold.
- `403`, type `token-required`, when the request carries a browser session
  and no bearer token: this route revokes only a token.
- A stream the token holds closes `4002` within about one second, as for
  any revocation.
- In mode `none` the route does not exist (`404`), and a client does not
  call it.

### 5.5 Mode `none`

Every route of section 6 except those of 5.2 to 5.4 answers without a
credential. The stream needs none. `/api/v1/auth/login`, `/api/v1/tokens`,
`/api/v1/auth/logout` and `/api/v1/token` need not exist. A client does not
call them, never reauthenticates, and never sees `401` or close `4002`.

## 6. Routes

The Common API's routes. A controller MAY serve many more; a client of this
API uses only these.

| Method | Path | Scope (mode `token`) | Section |
|---|---|---|---|
| `GET` | `/api/v1/common` | `read` | 7 |
| `GET` | `/api/v1/stream` (WebSocket) | `read` | 9 |
| `POST` | `/api/v1/zones/{zone_id}/commands` | `control` | 10 |
| `GET` | `/api/v1/zones/{zone_id}/commands/{request_id}` | `read` | 10.7 |
| `POST` | `/api/v1/units/{addr}/commands` | `control` | 10.8 |
| `GET` | `/api/v1/commands/{request_id}?unit=&kind=&value=` | `read` | 10.8 |
| `POST` | `/api/v1/conditions/{def}/{subject}/clear` | `respond` | 11.3 |
| `GET` | `/api/v1/device` | `read` | 6.1; optional |
| `POST` | `/api/v1/auth/login` | none | 5.2 |
| `POST` | `/api/v1/tokens` | session | 5.2 |
| `POST` | `/api/v1/auth/logout` | session | 5.2 |
| `DELETE` | `/api/v1/tokens/{name}` | session | 5.2, step 3 |
| `DELETE` | `/api/v1/token` | any token | 5.4 |

The last five exist only in mode `token`. A session holds every scope; on
serin-multi `DELETE /api/v1/tokens/{name}` needs `admin`, which a token of
this API does not hold.

### 6.1 The controller's health: `GET /api/v1/device`

**Settled here (S34).** This route is optional. A controller that does not
serve it answers `404`, and a client then shows nothing of the controller's
health. The route needs `read` scope and starts no bus work.

The answer is not part of the static read: its values change while the
controller runs, they change no `crev`, and the stream carries none of
them. A client that shows them reads the route again from time to time,
and only while its stream is attached. It SHOULD NOT read it more often
than once a minute; one more read each time its stream attaches again is
within this rule, and tells a client at once that the controller started
again.

```json
{
  "uptime_s": 86400,
  "reset_reason": "poweron",
  "wifi": {"rssi_dbm": -58}
}
```

| Member | Type | | Meaning |
|---|---|---|---|
| `uptime_s` | integer | opt | the seconds since the controller started, counted by its own clock; it needs no time of day |
| `reset_reason` | string | opt | why the controller last started: a word of the table below |
| `wifi` | object | opt | the Wi-Fi connection. `rssi_dbm`: its signal in dBm, an integer; `null` while the controller has no connection or no sample of it |

Every member is optional. A controller sends the members it has, and a
client uses a member only when it is present: it makes nothing for a member
the answer lacks, such as `wifi` on a controller with no Wi-Fi. A client
reads the answer leniently, and a member of the wrong JSON type counts as
absent. A controller MAY send other members, and serin-multi sends many (its
chip, memory and processor activity); a client ignores them.

| `reset_reason` | Meaning |
|---|---|
| `poweron` | power was applied |
| `ext` | the reset pin or button |
| `sw` | the firmware restarted the controller: an update, a setting that needs a restart, or a restart the owner asked for |
| `panic` | a software fault |
| `int_wdt`, `task_wdt`, `wdt` | a watchdog: the interrupt watchdog, the task watchdog, or another |
| `brownout` | the supply voltage fell too low |
| `pwr_glitch` | a fault of the supply was detected |
| `cpu_lockup` | the processor stopped responding |
| `deepsleep` | a wake from sleep |
| `sdio`, `usb`, `jtag` | a reset over that interface |
| `efuse` | a fault of the chip's stored configuration |
| `unknown` | the controller cannot tell |

A client treats a word it does not know as `unknown` (section 2).

**The time of the last start.** A client that shows when the controller
last started takes the time the answer arrived minus `uptime_s`. It works
this out once for each start and keeps the value: worked out again on every
read, it would move by a second or two each time. It works it out again
only when a read shows a new start:

- `uptime_s` is lower than in the read before; or
- the new value is later than the kept one by more than a minute plus one
  thousandth of `uptime_s`. This is a start between two reads far apart,
  or a start that the client cannot see in `uptime_s` because it has no
  read before, as after the client itself started again.

The allowance grows with `uptime_s` because the controller's counter and
the client's clock do not run at the same rate. The difference between the
two values grows for as long as the controller runs, and a fixed allowance
would be passed after some weeks with no start. A new value that is earlier
than the kept one is never a start, because a start only makes the value
later: the client's clock was set back, and the kept value stays. A client
clock that was set forward by more than the allowance cannot be told from
a start, and gives the new value.

**Refusals.** `404` in any form means the controller does not serve the
route. `503` means it cannot answer now; serin-multi's slug is
`device-unavailable`, with `Retry-After`. After a `503`, or with no answer,
a client shows no value until a later read succeeds.

## 7. The static read: `GET /api/v1/common`

One document holding what does not change from second to second: the
controller's identity and version, its units and zones, their
constraints, and optionally the readings its units can carry (7.7). It
carries no reading values and no issues; the stream's replay carries
those (section 9).

**The document is a static view (S31).** A change in a reading never
changes its bytes. Only a change of configuration does: a person's
setting, a survey, a unit's reported capability, a unit that appears, or
the update state (7.2). So the document leaves out everything that follows
the bus: on a unit `reach`, the seen times, `climate_action` and the status
words (the stream's `unit` message carries those); on a zone `shown` and
`members_differ` (the stream's `zone` message); and in the constraints the
members that follow the current mode (7.5.1) or the age of a reading
(7.5.4). The one exception is a zone's constraints: they are those of the
unit the zone shows, and can change when that unit changes (7.4). Every
change of the document changes `crev` (7.6).

A client reads it after it attaches to the stream, and again whenever the
stream shows a `crev` other than the document's (section 7.6).

```json
{
  "common": {"version": 1, "crev": 7},
  "device": {
    "device_id": "02c0ffee0001",
    "model": "Serin Multi Zone Controller",
    "fw_version": "1.4.0",
    "update": {"state": "available", "available_version": "1.5.0"}
  },
  "name": "Example House",
  "units": [ ... ],
  "zones": [ ... ]
}
```

### 7.1 Top level

| Member | Type | | Meaning |
|---|---|---|---|
| `common` | object | req | `version`: the Common API version, an integer. `crev`: the document's revision (7.6), an integer |
| `device` | object | req | 7.2 |
| `name` | string | req | the controller's name. **Settled here (S6):** never empty; a controller with no name set sends its default name |
| `units` | array | req | one unit object per unit (7.3) |
| `zones` | array | req | one zone object per zone (7.4) |
| `readings` | array | opt | one description per described key (7.7) |
| `controller_issue_defs` | array of strings | opt | supported controller issue definitions (11.1). When absent, only `bus_down` is implied |

`common.version` `0` means the controller serves a draft: some members of
version 1 are not served yet. A client does not set up with it (section 3),
and revokes a token it minted to read it (5.2). serin-multi sends `0` until
it serves every member of version 1.

`common.crev` is **settled here (S7)**: the design put `crev` only on the
stream, which leaves a client unable to tell whether the document it read is
older or newer than the `crev` it saw. With `crev` in the document, the
order of the read and the stream does not matter.

### 7.2 `device`

| Member | Type | | Meaning |
|---|---|---|---|
| `device_id` | string | req | 12 lowercase hex characters; the TXT `id` |
| `model` | string | req | the product's name, the same on every controller of that product |
| `fw_version` | string or null | req | the running firmware version; `null` when the firmware cannot name it |
| `update` | object | req | `state` and `available_version`, below |

`device_id` and `model` are never `null`; nor is the top-level `name` (S6).

`update.state` is `unknown`, `current` or `available`. A firmware that
cannot check for updates sends `unknown`. `update.available_version` is a
string when the state is `available` and `null` otherwise.

### 7.3 Unit objects

| Member | Type | | Meaning |
|---|---|---|---|
| `addr` | integer | req | the bus address, 0 to 255 |
| `equipment_id` | integer | req | the durable equipment identity behind the address; 0 when none is assigned |
| `cls` | string | req | `"I"` (indoor), `"O"` (outdoor) or `""` (class not known yet) |
| `model` | string | opt | the unit's model name; sent only when the firmware has one |
| `zone_id` | string or null | req | the zone the unit belongs to; `null` for an outdoor unit or a unit in no zone |
| `constraints` | array | req on `I`, opt otherwise | one constraint per command kind (7.5), and `filter_reset` where the unit has a filter sign |
| `name` | string | opt | an outdoor unit's name set by the owner; `""` when not named |
| `readings` | array | opt | the described keys this unit can carry, each with `polled` (7.7) |

**Settled here (S8).**

- `cls` keeps serin-multi's spelling `"I"`, `"O"`, `""`. The design wrote
  `indoor` and `outdoor`; the existing member wins.
- A unit of class `""` is one the controller has not classified yet. A
  client makes no entity for it and waits for a new `crev`.
- `model` is optional: a firmware sends it only when it has a name for the
  unit, and never sends `null` or `""` for it. serin-multi does not send it.
  A client names the device without it.
- An outdoor unit's `constraints`, when present, is `[]`; a client treats an
  absent one as `[]`.
- The document carries only static members (S31). A controller MAY add
  other static members of its own; a client ignores them. serin-multi also
  sends `icon`, `color`, an outdoor unit's `supply`, `circuit_id`,
  `group_id` and `group_number`. `reach`, the seen times,
  `operating_status`, `climate_action` and the fault are never in the
  document; a client reads them from the stream only.

### 7.4 Zone objects

| Member | Type | | Meaning |
|---|---|---|---|
| `id` | string | req | `z<N>` |
| `equipment_id` | integer | req | the lead unit's equipment identity |
| `name` | string | req | the zone's name; `""` when never named |
| `lead` | integer | req | the lead unit's address |
| `members` | array | req | `[{"unit": <addr>, "equipment_id": <id>}, ...]`, ascending by address, 1 to 16 entries, indoor units only |
| `constraints` | array | req | one constraint per command kind (7.5): what a zone command may carry |

A zone's constraints say what a zone command may carry. A unit's own
constraints say what that unit can take; a client reads them to describe
the unit, and commands go to the zone.

**Settled here (S32).** A zone's constraints are those of the unit the
zone shows (the stream's `zone.shown`, 9.6): the lead, or another member
while the lead is unreachable. In a zone whose members offer different
things, they change when the shown unit changes. The document changes
then, and `crev` with it; this is the one place where a reading (a unit's
reach) changes the document. A client reads the document again on the new
`crev`, as it does for any other change.

serin-multi also sends `group_number` and `limits` on a zone object; a
client ignores them. `shown` and `members_differ` follow the bus and are
on the stream only (S31).

### 7.5 Constraints

One element per command kind:

| Member | Type | | Meaning |
|---|---|---|---|
| `kind` | string | req | the command kind |
| `available` | boolean | req | whether a command of this kind can be sent now |
| `basis` | string | req | why: a word for people and logs. A client does not branch on it |
| `enum` | array of strings, or null | req | the values a command may carry, in the order of the table below; `null` for `setpoint`, `setpoint_band` and an unavailable kind |

A client offers a kind when `available` is `true`. It offers only the words
in `enum`. It ignores an element whose `kind` it does not know: a controller
may list kinds outside the Common API.

| Kind | `enum` | Notes |
|---|---|---|
| `power` | `on`, `off` | |
| `mode` | a subset of `cool`, `heat`, `dry`, `fan`, `auto`, in that order | the modes the unit or zone can be set to |
| `setpoint` | `null` | `unit`, `step`, `ranges`: 7.5.1 |
| `setpoint_band` | `null` | the two setpoints in `auto`, written together; present only where offered: 7.5.2 |
| `fan` | a subset of `quiet`, `low`, `mid_low`, `mid_high`, `high`, `auto`, in that order | 7.5.3 |
| `vane` | a subset of `auto`, `pos1`, `pos2`, `pos3`, `pos4`, `pos5`, `swing`, in that order | `pos1` is the highest position. 7.5.3 |
| `hvane` | a subset of `stopped`, `far_left`, `left`, `center`, `right`, `far_right`, `split`, `swing`, in that order | 7.5.3 |
| `filter_reset` | `confirmed` | on a unit object only, never on a zone: 7.5.4 |

**Settled here (S9).** The elements for `power`, `mode`, `setpoint`,
`fan`, `vane` and `hvane` are always listed on a zone and on an indoor
unit, with `available` `false` where the kind is not offered.
`setpoint_band` is listed only where offered. `filter_reset` is listed only
on an indoor unit that has a filter sign, and never on a zone (owner
ruling R3). `basis` words in use: serin-multi's own (for example
`reported-heat-type`, `verified-unit-capability-evidence`,
`family-evidence-unsupported`, `capability-unknown`), and
`owner-configured` for a list a person set in the controller's settings
rather than one the unit reported (the CN105 firmwares' modes). A client
shows no text from `basis`.

#### 7.5.1 `setpoint`

```json
{"kind": "setpoint", "available": true, "basis": "unit-reported-range", "enum": null,
 "unit": "C", "step": 0.5,
 "ranges": {"cool": {"min": 19.0, "max": 30.0},
            "dry":  {"min": 19.0, "max": 30.0},
            "heat": {"min": 17.0, "max": 28.0},
            "auto": {"min": 19.0, "max": 28.0}}}
```

| Member | Type | | Meaning |
|---|---|---|---|
| `unit` | string | req | `"C"` |
| `step` | number | req | the setpoint grid: `0.5` or `1.0` |
| `ranges` | object | req | one key per mode that takes a setpoint, each `{"min","max"}` in °C or `null` when not known |

**Settled here (S10).**

- `step` sits at the top of the element, so a client always knows the
  grid.
- `ranges` follows the subject's own mode list: it has a key for each mode
  in the `mode` constraint's `enum` in which the controller accepts a
  setpoint, from `cool`, `heat`, `dry` and `auto`. So `dry` has a key where
  the unit offers it. `fan` has no key.
- The element carries no member that follows the current mode (S31).
  serin-multi's own routes (`/api/v1/units`, `/api/v1/zones`) add `range`
  and `reported_range` for the mode the unit runs now; the static read
  leaves them out, and a client never reads them.
- `available` is `true` while the range of any mode is known (a key of
  `ranges` is not `null`). A client takes its limits for each mode from
  `ranges` and treats a `null` there as unknown: it offers no setpoint in
  that mode.
- **Owner ruling (R6).** A client never sends a setpoint while the mode is
  `fan`, nor in a mode whose range is `null`. A controller's answer to one
  is not specified: serin-multi admits it today. (The mock in this
  repository refuses it as `not_sent` with `bad_arg`; that is the mock's
  choice, not a rule.)
- A setpoint value is on the grid: a multiple of `step`.

#### 7.5.2 `setpoint_band`

**Owner ruling (R2).** Present only where the unit takes two setpoints in
`auto`, a heating threshold and a cooling threshold. One command writes both
and has one outcome. It replaces the design's `setpoint_heat` and
`setpoint_cool` kinds, which a controller does not list.

```json
{"kind": "setpoint_band", "available": true, "basis": "unit-reported-range", "enum": null,
 "unit": "C", "step": 0.5,
 "heat": {"min": 10.0, "max": 28.0},
 "cool": {"min": 18.0, "max": 31.0}}
```

| Member | Type | | Meaning |
|---|---|---|---|
| `unit` | string | req | `"C"` |
| `step` | number | req | the grid of both setpoints |
| `heat` | object or null | req | `{"min","max"}`: the range of the heating threshold, `null` when not known |
| `cool` | object or null | req | `{"min","max"}`: the range of the cooling threshold, `null` when not known |

**Settled here (S11):** the element's shape above, with the two ranges
named `heat` and `cool` rather than put in `ranges`, whose keys are modes.

- The command's value is `{"heat": "<decimal text>", "cool": "<decimal
  text>"}` (10.3). `heat` above `cool` is `not_sent` with `bad_arg` (owner
  ruling); `heat` equal to `cool` is accepted. Each is on the grid and
  inside its range, or the command is `bad_arg`. Whether a controller needs
  a gap between the two is open (Appendix D, O3).
- A client sends it while the zone's mode is `auto`. A controller's answer
  in another mode is not specified. (The mock accepts it in any mode.)
- The readings stay `target_temp_heat` and `target_temp_cool` (section 8).
  `target_temp` is still sent while the two are in use; a client in `auto`
  with `setpoint_band` offered shows the two.

#### 7.5.3 Fan and vane words

A unit or zone's `fan` constraint may include `stage_count`, a positive
integer giving the verified number of fixed speeds. Automatic speed is
separate. A missing or null value means the count is unknown. A client
may use a known count to label speeds. It takes the actual command words
from `enum` even if some speeds are unavailable. The number of offered
words does not establish the count.

**Owner ruling (R1): one vocabulary.** The words of the table in 7.5 are
the Common API's. Each firmware maps its own words onto them, lists only
the words the unit offers, keeps the table's order, and sends the same
words in readings (section 8). serin-multi's words are already these. The
CN105 firmwares map theirs as follows (informative):

| Kind | CN105 firmware's word | Common API word |
|---|---|---|
| `fan` | `quiet`, `1`, `2`, `3`, `4`, `auto` | `quiet`, `low`, `mid_low`, `mid_high`, `high`, `auto` |
| `vane` | `auto`, `1` to `5`, `swing` | `auto`, `pos1` to `pos5`, `swing` |
| `hvane` | `ll`, `l`, `c`, `r`, `rr`, `split`, `swing` | `far_left`, `left`, `center`, `right`, `far_right`, `split`, `swing` |

A fan with three speeds lists the three words its speeds match (serin-multi
lists `low`, `mid_high`, `high`). A client shows each word through its own
translation and treats a word outside the table as unknown (section 2).

#### 7.5.4 `filter_reset`

**Owner ruling (R3).** On a unit object only, where the unit has a filter
sign; never on a zone. The command goes to the unit route (10.8).

**Settled here (S12).** In this document `available` is `true` while the
unit reports a filter sign at all, of any age. It does not follow the
age of the reading, so it never changes the document's bytes from one
minute to the next (S31). A unit's first report of a filter sign is a
reported capability: it changes the document and `crev`. The route is
stricter: it accepts the reset only
while the unit's filter sign reading is current, lit or clear
(serin-multi's gate, 10.8).

So a client offers the reset from the `filter_sign` reading (9.7): while
the element is listed and `available`, and the reading has `freshness`
`current` and `validity` `valid`, whatever its value. It may show the
reset as most useful while the sign is `on`.

"Current" is the reading's `freshness`. serin-multi also treats a reading
restored from storage after a restart as not current; a client sees that
only as `freshness` and need not know why.

### 7.6 `crev`: knowing when to read again

`crev` is an integer revision of this document. It is sent in
`common.crev`, on every `boundary`, and on every `zone` and `unit` stream
message (section 9).

- It changes whenever the document changes, and only then. Since the
  document is a static view (S31), a reading changes `crev` only through a
  zone's shown unit (S32).
- A client compares values for equality only. It may go up or down, and it
  may start again at any value after a restart.
- When a client sees a `crev` on the stream that differs from the
  `common.crev` of the document it holds, it reads the document again. When
  the document it reads carries a `crev` older than one it has seen since,
  it reads again on the next `boundary`.
- When `crev` changes, the controller sends a `boundary` at once (9.5).
  That `boundary` carries the news. A `zone` or `unit` message carries the
  `crev` of the moment it was made, and a controller need not send one
  because `crev` changed.
- A change made through the API shows on `crev` within about 1 s; a change
  that comes from the bus (a unit joins, a range is read) can take about
  5 s more.

### 7.7 Described readings

**Owner ruling (R9, 2026-12-20).** A controller may describe readings in
this document, so a client can show every reading the firmware decodes
without a list written into the client. The members are optional and
belong to version 1 (section 2, additive): a client that does not know them
ignores them, and a controller that does not send them has only the named
readings of section 8.

**`readings` at the top of the document:** one description for each key
any unit of this controller can carry, each key once.

```json
"readings": [
  {"key": "pipe_temp", "name": "Pipe temperature", "kind": "number", "unit": "°C", "quantity": "temperature"},
  {"key": "lev1", "name": "LEV 1 opening", "kind": "number", "unit": "", "quantity": "pulse"},
  {"key": "defrost", "name": "Defrost", "kind": "onoff", "unit": "", "quantity": "boolean"}
]
```

| Member | Type | | Meaning |
|---|---|---|---|
| `key` | string | req | the reading's key, as in `obs` messages (9.7) |
| `name` | string | req | the reading's name in English. A client uses it as the entity's name and does not translate it |
| `kind` | string | req | `number`, `onoff`, `enum` or `text` |
| `unit` | string | req | the unit of the value on the stream, such as `°C`, `MPa` or `A`; `""` when it has none |
| `quantity` | string | req | what the value measures: one of the words below |

`quantity` words: `room_temperature`, `temperature`, `temperature_delta`,
`frequency`, `voltage`, `current`, `pressure`, `percent`, `pulse`, `step`,
`number`, `boolean`, `text`. A client treats a word it does not know as
`number` when `kind` is `number`, and as `text` otherwise.

**`readings` on each unit object:** the described keys that unit can
carry, each with `polled`.

```json
"readings": [{"key": "pipe_temp", "polled": true}, {"key": "lev1", "polled": false}]
```

| Member | Type | | Meaning |
|---|---|---|---|
| `key` | string | req | a key of the top-level `readings` |
| `polled` | boolean | req | `true` when the controller reads this key from this unit as it is set up now; `false` for a key that only a poll group reads while that group is off |
| `name` | string | opt | English name for this unit alone. A missing, blank or malformed value leaves the top-level name in force. |
| `poll_controlled` | boolean | opt | `true` only if configured detailed polling groups are the sole source for this unit's reading. `polled` then says whether any such group is scheduled. A temporary pause leaves this unchanged. |
| `presentation` | string | opt | `normal`, `conditional` or `service_only`. Absence or an unknown word preserves the original enablement rules. |
| `role` | string | opt | `power_report` marks this unit's `operation_on` as a second report of the power setting (section 8). `running` marks a described `onoff` reading as actual activity of a component. Ignore absent, malformed and unknown roles. |

Rules:

1. The lists come from what a unit's class and series can carry, not from
   what has been observed, so a reading never changes the document (S31).
   They change when the firmware changes, when a unit joins or leaves, or
   when the person changes detailed polling. Identifying a unit's class or
   series may also change a name or presentation. Each change to the
   document changes `crev` (7.6). An ordinary sample leaves it alone.
2. A controller describes readings, not the settings of a unit. A
   setting here is a value stored in the unit to configure it, such as an
   installer setting; a controller leaves such values out of the lists.
   Which values are settings is the firmware's judgement, and a client
   cannot check it from the key. A controller may list any named key of
   section 8, including the keys of the command kinds (`power`, `mode`,
   `target_temp`, `target_temp_heat`, `target_temp_cool`, `fan`, `vane`,
   `hvane`); a client skips a key it has a named entity for, so a listed
   named key makes no second entity.
3. Values travel as ordinary `obs` messages (9.7), as text (section 2). A
   described reading with no value yet has no `obs` message; a client shows
   it as unknown. A `number` value is decimal text (S1); an `onoff` value
   is `on` or `off` in either case (S13); an `enum` or `text` value is text
   of at most 31 characters. The document carries no precision and no list
   of `enum` words.
4. A key never changes meaning. A decode that was wrong gets a new key, and
   the old key leaves the lists.
5. Every key on a unit is described at the top. A unit with no `readings`
   member, or `[]`, has no described readings.

**How the Home Assistant integration shows them (informative).** One
diagnostic entity for each described key of each unit: a binary sensor for
`onoff`, a sensor otherwise; an `enum` or `text` reading is a text sensor.
An `onoff` reading with `role: "running"` gets the running device class.
For example, a controller can report `compressor_running` from its
compressor frequency. The client uses the activity observation itself
and its freshness and validity, even when frequency is also available.
For `normal` readings and older producers, the integration enables a new
entity when `polled` is `true`. A `conditional` reading also needs a current,
valid observation showing support before first automatic enablement.
A `service_only` reading remains available for manual enablement. These
choices leave `polled` as the configured source, independent of presentation.
When a reading qualifies later, the integration enables an entity it
disabled itself. By default turning a group off leaves the entity enabled.
The optional **Follow detailed polling** setting can also disable managed
entities when `polled` changes to `false`. This requires an explicit
`poll_controlled: true`, a boolean `polled` and a stable equipment identity.
New qualifying readings may follow automatically after opt-in. Existing
enabled readings require individual selection. The integration tracks
each managed unique ID and its last enabled state per config entry. A
manual override releases that ID. A service-only reading cannot follow.
The entity's unique identity is the controller's `device_id`, the unit's
`equipment_id` and the key. Appendix D, N11 and N12, say how the integration reads the
members.

## 8. Readings

A reading is one field of one unit, sent on the stream as an `obs` message
(9.7). The Common API names the keys below, the named readings, and a
client may turn them into entities. A controller sends a key only for a
unit that has it. A controller may also describe other keys in
`GET /api/v1/common` (7.7); a client turns those into entities from their
description. Any other key is outside the Common API, and a client
ignores it.

| Key | On | Value | Meaning |
|---|---|---|---|
| `power` | indoor | `on`, `off` | the unit's power setting |
| `mode` | indoor | `cool`, `heat`, `dry`, `fan`, `auto`, `auto_heat`, `auto_cool` | the mode setting. `auto_heat` and `auto_cool` are `auto` running in one direction; a client shows them as `auto` |
| `target_temp` | indoor | number | the setpoint, °C |
| `target_temp_heat`, `target_temp_cool` | indoor | number | the two setpoints in `auto`, where `setpoint_band` is offered |
| `fan` | indoor | a word of 7.5's `fan` row | the fan setting |
| `vane` | indoor | a word of 7.5's `vane` row | the vertical vane setting |
| `hvane` | indoor | a word of 7.5's `hvane` row | the horizontal vane setting |
| `intake_temp` | indoor | number | room temperature, °C |
| `operation_on` | indoor | `on`, `off` | the unit is conditioning now (its thermostat is on), except when this unit explicitly declares `role: "power_report"` (§7.7) |
| `fault` | indoor, outdoor | text | the fault code the unit reports, as text; `""` when it reports none |
| `filter_sign` | indoor | `on`, `off` | the filter sign is lit |
| `ambient_temp` | outdoor, or the one unit | number | outdoor air temperature, °C |
| `compressor_hz` | outdoor, or the one unit | number | compressor frequency, Hz |
| `power_w` | any | number | electrical power, W; only where the unit measures it |
| `energy_kwh` | any | number | energy used, kWh, never falling except to start again from 0; only where the unit measures it |

**Settled here (S13).**

- On/off readings (`power`, `operation_on`, `filter_sign`) are compared
  without regard to letter case: serin-multi sends `ON` and `OFF` for
  some of them, and keeps doing so (owner ruling R6). A controller MAY send
  either case.
- A client treats any other word, such as serin-multi's `test` for
  `power` or an `unk_XX` for `mode`, as unknown.
- `fault` with `""` means the unit reports no fault now. The stream never
  says that a reading went away (9.7), so a firmware whose unit stops
  reporting a fault sends `""` rather than nothing.

### 8.1 The unit's live state

Two facts about a unit are not readings. They are members of the stream's
`unit` message (9.6):

- `reach`: `reachable`, `unreachable` or `unknown`. While the bus or link
  to the units is down, every unit is `unreachable`.
- `climate_action`, on indoor units: `off`, `idle`, `heating`, `cooling`,
  `drying`, `fan`, `preheating`, `defrosting`, or `null` when the
  controller cannot tell. A controller MUST send it; a client does not
  derive it from readings.

### 8.2 How a client reads a reading (informative)

- A unit that is not `reachable` makes its entities unavailable, except its
  issue entities (section 11).
- Show a reading as current only with `validity` equal to `valid` and
  `freshness` equal to `current`. Otherwise show unknown. A blank `enum`
  word is unknown. The empty fault code still means clear.
- Show an active mode only for a reachable member with current power On.
  Read power from `power` alone unless the unit declares `operation_on`
  as a `power_report`. With both sources, select the newer observation
  by `seq` within the same equipment identity and controller epoch **before**
  testing validity and freshness. If they cannot be ordered, use a value
  only if both are current and agree. A new epoch or equipment identity
  discards previous evidence. Read the action from `climate_action` alone.
- A zone shows the readings of its `shown` unit (9.5); a zone whose
  `shown` is `0` has no reachable member.

## 9. The stream

### 9.1 Connecting

Open `ws://<host>/api/v1/stream`, offering the subprotocol `serin.v1`. The
controller echoes it. In mode `token`, put `Authorization: Bearer <value>`
on the handshake request.

A client always attaches fresh: no query string. **Settled here (S14):** a
controller that does not implement serin-multi's resume closes `1008` when
the request has a query; a client of this API never sends one.

The client sends nothing on the stream. **Settled here (S15):** a
controller MAY accept serin-multi's subscription messages; any other client
message closes `1008`.

`GET /api/v1/stream` without `Upgrade` answers `426`.

### 9.2 Refusals and closes

The handshake completes with `101`, and the controller then closes at once
when it refuses the connection.

| Code | Reason | When | Client action |
|---|---|---|---|
| `4002` | `authentication-required` | mode `token`: no credential, or an invalid, expired or revoked one; also later, within about a second of a revocation | reauthenticate (5.3) |
| `4003` | `insufficient-scope` | the credential lacks `read` | setup error |
| `1013` | `temporary-reduced-capacity` | every stream place for this kind of credential is in use | reconnect later (9.10) |
| `1008` | `protocol-misuse` | a query, or a client message not accepted | a client bug |
| `1009` | `oversize` | a client frame too long | a client bug |
| `1012` | `restart` | the controller is restarting | reconnect (9.10) |
| `1001` | `shutdown` | the controller is shutting down | reconnect (9.10) |
| `1011` | `internal` | a controller bug | reconnect (9.10) |
| `4000` | `resnapshot-required` | resume failure, live ring gap or withdrawal of a previously delivered discovery reading | reconnect for a fresh snapshot (9.10) |
| `4001` | `snapshot-superseded` | resume only | reconnect (9.10) |

A controller closes a client that has not taken a message for about one
second without a close frame (the client sees `1006`).

**Places.** A controller has a fixed count of stream places. serin-multi
has two for tokens and two for browser sessions, and one kind never takes
the other's. A client holds one place. **Settled here (S16):** a
controller serving the Common API has at least one place a client of this
API can take.

### 9.3 The envelope

Every message from the controller is one WebSocket text frame holding one
JSON object of at most 768 bytes. Every message has these two members:

| Member | Type | Meaning |
|---|---|---|
| `t` | string | the message kind |
| `n` | integer | the message's number on this connection: `1` for the first, then exactly one more for each message |

A client counts `n`. A number missing or out of order means a lost message:
the client closes the connection and attaches again.

Message kinds in the Common API: `device`, `zone`, `unit`, `obs`, `seen`,
`cond`, `boundary`, `command`, `refused`. A client ignores every other
kind (serin-multi also sends `transition`, `exchange` and `bus_activity`).

### 9.4 Order

**The replay.** On attach, the controller sends, in this order:

1. one `device` message; **settled here (S17)**, it comes first because
   the design gave it no place in the order;
2. one `zone` message for each zone;
3. one `unit` message for each unit;
4. one `obs` message for each current reading of each unit, unit by unit;
5. one `seen` message;
6. one `cond` message for each present issue, then MAY send one for each
   issue cleared in the last 24 hours, newest first;
7. one `boundary` with `phase` `replay_end`.

A client therefore holds every unit before any of its readings, and has
the whole state at `replay_end`.

**After the replay.** The controller sends each change as it happens, at
most about one second late: `device`, `zone`, `unit`, `obs`, `seen` and
`cond` messages for what changed, `command` and `refused` messages for
command outcomes, and `boundary` messages (9.5). No live change is sent
before `replay_end`; a change during the replay is sent after it.

`zone`, `unit`, `obs` and `cond` messages carry state, not events: a value
that changed twice between two sends is sent once, with its newest value.
A client never depends on the order between a `command` message and the
`obs` messages that show its effect.

### 9.5 `boundary`

| Member | Type | | Meaning |
|---|---|---|---|
| `phase` | string | req | `replay_end` once, after the replay; `heartbeat` after it |
| `adm` | string | req | the request-admission prefix for commands (10.2) |
| `adm_ms` | integer or null | req | milliseconds left in `adm`'s generation when sent; `null` when the prefix does not expire |
| `bus` | string | req | `up` or `down`: the link to the units. A hint only; availability comes from the `bus_down` issue (Appendix D, note N1) |
| `crev` | integer | req | the current revision of `GET /api/v1/common` (7.6) |
| `epoch`, `obs_seq`, `journal_seq`, `cmd_ctr`, `now_us` | integer | opt | serin-multi's resume anchors and clock |

```json
{"t":"boundary","n":143,"phase":"replay_end","adm":"5c1d2e3f4a5b6c7d-0000002a-","adm_ms":241000,"bus":"up","crev":7}
```

**Heartbeats.** After `replay_end`, a `boundary` with `phase` `heartbeat`
every 30 seconds. **Settled here (S18):**

- The period is fixed at 30 s in version 1.
- The controller also sends a `boundary` with `phase` `heartbeat` within
  about one second of a change in `adm`, `bus` or `crev`, so a client never
  holds a retired prefix or an old `crev` for long. Such an extra
  `boundary` does not move the 30-second schedule, which carries on.
- A client that has received no `boundary` for 75 seconds closes the
  connection and attaches again.

### 9.6 `device`, `zone`, `unit`

**`device`** **(settled here, S19):** the members of `device` in
`GET /api/v1/common` that can change while the controller runs.

| Member | Type | | Meaning |
|---|---|---|---|
| `fw_version` | string or null | req | as in 7.2 |
| `update` | object | req | as in 7.2 |

Sent in the replay and whenever either member changes. Such a change also
changes `crev`.

**`zone`:** one zone.

| Member | Type | | Meaning |
|---|---|---|---|
| `id` | string | req | `z<N>` |
| `name` | string | req | as in 7.4 |
| `lead` | integer | req | as in 7.4 |
| `shown` | integer | req | the unit whose state the zone shows: the lead, or the lowest-addressed reachable member when the lead is unreachable; `0` when no member is reachable |
| `members` | array of integers | req | member addresses, ascending |
| `member_equipment` | array of integers | req | each member's equipment identity, in the order of `members` |
| `crev` | integer | req | the `crev` at the moment the message was made (7.6) |
| `equipment_id`, `group_number`, `members_differ` | | opt | serin-multi's members |

The stream carries no constraints; read them from `GET /api/v1/common`. A
zone that goes away sends nothing; its absence shows in the next
`GET /api/v1/common`, which a new `crev` asks for.

**`unit`:** one unit's live state.

| Member | Type | | Meaning |
|---|---|---|---|
| `addr` | integer | req | the bus address |
| `equipment_id` | integer | req | the equipment identity |
| `cls` | string | req | `"I"`, `"O"` or `""` |
| `reach` | string | req | `reachable`, `unreachable` or `unknown` |
| `climate_action` | string or null | req on `I` | 8.1. Absent on other units |
| `crev` | integer | req | the `crev` at the moment the message was made (7.6) |
| `operating_status` | string | opt | serin-multi's member |

The newest `unit` message for an `addr` replaces the one before. A unit
never leaves while the controller runs.

### 9.7 `obs`

One reading.

| Member | Type | | Meaning |
|---|---|---|---|
| `unit` | integer | req | the unit's address |
| `equipment_id` | integer | req | the unit's equipment identity |
| `key` | string | req | the reading's key: a named key (section 8) or a described key (7.7) |
| `value` | string | req | the value as text (section 2); never `null` |
| `age_us` | integer or null | req | its age when sent, from when the unit last reported it; `null` when not known |
| `freshness` | string | req | `current`, `stale` or `unknown` |
| `validity` | string | req | `valid`, `suspect`, `invalid` or `unknown` |
| `status` | string | req | `down` (unit unreachable), `unknown`, `stale` or `ok`, in that precedence |
| `seq` | integer | opt | observation order within a controller epoch, encoded as (epoch × 2³²) + counter. The stream message number `n` orders delivery only. |
| `obs_time_us`, `validity_reason`, `provenance`, `time_status`, `time_epoch_s` | | opt | serin-multi's members |

**Settled here (S20):** the required set above is what a client needs to
show a value honestly; serin-multi's other members are optional in the
Common API.

The stream excludes readings restored from storage. A disappearing reading
has no `obs` removal delta (see also `fault`, section 8). When discovery
withdraws a reading already sent to a client, serin-multi can close with
`4000`. The client rebuilds its readings from the fresh replay and drops
values absent from that replay. A reading is sent again
when its `freshness` or `status` changes, even at the same `seq`.
A client ignores a malformed `seq` and never compares sequence numbers
across epochs.

```json
{"t":"obs","n":57,"unit":3,"equipment_id":3,"key":"intake_temp","value":"22.5","age_us":132236,"freshness":"current","validity":"valid","status":"ok"}
```

### 9.8 `seen` and `cond`

**`seen`:** `seen_seq`, an integer: the controller's watermark of issues a
person has seen. **Settled here (S21):** a controller with no such
watermark sends `0`. A client of this API need not use it.

**`cond`:** one issue. It replaces the issue with the same `def` and
`subject`.

| Member | Type | | Meaning |
|---|---|---|---|
| `def` | string | req | the definition (section 11) |
| `subject` | integer | req | `0` for the controller, otherwise a unit subject (11.1) |
| `subject_kind` | string | opt | `addr` or `equipment_id` on unit issues (11.1). Omit for the controller |
| `state` | string | req | `present` or `cleared` |
| `occurrence_id` | integer | req | which activation of this issue; it changes when the issue comes back |
| `fault_code` | string | opt | on a `unit_fault_recorded` issue: the recorded fault code, as text. Absent when the controller no longer holds the evidence of the record |
| `active_since_us`, `new`, `restored`, `operator_clear`, `last_transition_seq`, `last_change_seq`, `first_seen_us`, `first_seen_status`, `first_seen_epoch_s`, `last_transition_us`, `cleared_at_us`, `category`, `class`, `kind`, `severity` | | opt | serin-multi's members |

**Settled here (S22).** `fault_code` is a new member. The design says the
fault issue's entity shows the fault code, and serin-multi's `cond` message
carries none; the `fault` reading is no substitute, because it shows what
the unit reports now while the issue stays until an operator clears it.
The member is optional: a controller that no longer holds the evidence of
the record leaves it out, and a client shows the issue without a code.

### 9.9 `command` and `refused`

The outcome of a zone command (section 10) or a unit command (10.8). Both
kinds have the same members.

| Member | Type | | Meaning |
|---|---|---|---|
| `request_id` | string | req | the command's request id |
| `zone_id` | string or null | req on a zone command, absent on a unit command | the zone; `null` when the zone is gone |
| `unit` | integer | req on a unit command, opt otherwise | the unit's address |
| `kind` | string | req | the command kind, as posted |
| `value` | string or object | req | the value, as posted: for `setpoint_band` the object `{"heat","cool"}` of two strings |
| `outcome` | string | req | `confirmed`, `unconfirmed` or `not_sent` |
| `ns_reason` | string | req | why nothing was sent; `none` otherwise (10.5) |
| `confirmed` | integer | req on a zone command | members confirmed |
| `targeted` | integer | req on a zone command | members that should have been written |
| `rounds`, `replayed`, `ms` | integer, boolean | opt | serin-multi's members |
| `ctr` | integer | opt on `command`, never on `refused` | serin-multi's outcome counter |

A unit command's message is serin-multi's existing unit `command` message:
it has no `zone_id`, `confirmed` or `targeted`. A client keys on
`request_id` and need not tell the two apart.

`command` is a command that put at least one frame on the bus. `refused`
is a command that put none (`not_sent` with no frame). **Settled here
(S23):**

- A `command` message reaches the stream exactly once for each command
  that put a frame on the bus.
- A `refused` message arrives **at most once**, also for an outcome the
  `POST` already answered with `200`. Refusals are not paced by the bus;
  under a burst the controller's refusal ring (8 records on serin-multi)
  overflows, and the controller skips the oldest refusals rather than
  closing any stream. A `refused` message carries no `ctr`.
- A client with no outcome for its `request_id` within its wait (10.6)
  reads the outcome by id (10.7, or 10.8 for a unit command) or treats the
  command as failed. It does not close the stream for a missing `refused`
  message.
- A `POST` that only repeats a request id already admitted sends no new
  message.
- A client treats the two kinds alike and keys on `request_id`. The
  outcome `not_sent` may come on either.
- The controller sends outcomes of commands from every client, such as
  its own web page. A client ignores request ids it did not send.

### 9.10 Reconnecting

A client keeps one stream attached while it is set up. When the stream
ends, it stops or attaches again, fresh (9.1), as below. This section
states what the client library `aioserin` does.

| The stream ended with | The client |
|---|---|
| `4002`, or a `401` on the handshake | stops and reauthenticates (5.3) |
| `4003` | stops: a setup error (5.1) |
| a static read whose `common.version` is below the client's lowest, or whose `device.device_id` is not the one the client set up (4.4) | stops and tells the user |
| `1008` or `1009` | attaches again as below; the close is a client bug, and repeats |
| `1013` | attaches again as below, waiting at least 5 seconds |
| `1001`, `1006`, `1011`, `1012`, `4000`, `4001`, no `boundary` for 75 seconds (S18), a malformed message, or no TCP connection | attaches again as below |
| the client's own close after an outcome it could not read (10.6) | attaches again at once |

**Waiting.** The first attempt after a loss waits 1 second. Each attempt
that fails doubles the wait, to at most 60 seconds. Each wait is
multiplied by a random factor between 0.8 and 1.2, so clients that lost a
controller together do not return together. An attach that reaches
`replay_end` sets the wait back to 1 second.

**State while detached.** The client treats every entity of the controller
as unavailable from the end of the stream to the next `replay_end`. A
client that attaches again MAY keep showing the state it last held for at
most 10 seconds from the end of the stream, so that a short loss does not
show. The 10 seconds count from the first loss: an attempt that fails does
not start them again. When they end with no `replay_end`, the client MUST
treat every entity as unavailable until the next `replay_end`. A client
that stops (the first three rows of the table) does so at once. **Settled
here (S35).** The replay then replaces everything the client held (9.4): a
reading the replay does not carry is gone. A command that is running when the stream ends reads
its outcome by id (10.7, 10.8) and, while its 25 seconds last (10.6),
waits for the next `replay_end` for the outcome.

The client reads `GET /api/v1/common` again after each `replay_end`, and
whenever a `boundary`, `zone` or `unit` message carries a `crev` other than
the document's (7.6).

## 10. Commands

### 10.1 The route

`POST /api/v1/zones/{zone_id}/commands` with exactly:

```json
{"request_id": "5c1d2e3f4a5b6c7d-0000002a-9b81c2d3e4f50617", "kind": "setpoint", "value": "22.5"}
```

`value` is a string, except for `setpoint_band` (10.3). Commands go to
zones, except the filter reset (10.8): a one-unit firmware has the one zone
`z1`.

### 10.2 The request id

`adm`, from the last `boundary`, followed by 16 random lowercase hex
digits (8 random bytes). `adm` is 16 lowercase hex digits, `-`, 8 lowercase
hex digits, `-`: a boot nonce and an admission generation. The request id
is therefore exactly `^[0-9a-f]{16}-[0-9a-f]{8}-[0-9a-f]{16}$`.

- A generation lasts a while (300 s on serin-multi) and then retires. A
  fresh request id in a retired generation is refused `409`
  `stale-request-id`. Nothing was executed; the client takes the `adm` of
  the next `boundary` (9.5 sends one at once when it changes) and sends
  again with a new id.
- A client keeps one request id for one deliberate action. A retry after a
  transport failure sends the same id and the same body: the controller
  answers the stored outcome and writes nothing again.
- **Settled here (S24).** A firmware with no admission generations sends a
  prefix fixed for the boot, `<16 hex boot nonce>-00000000-`, and
  `adm_ms` `null`.

### 10.3 Kinds and values

| Kind | `value` |
|---|---|
| `power` | `on` or `off` |
| `mode` | a word of the zone's `mode` constraint |
| `setpoint` | a number on the setpoint grid inside `ranges` for the mode the zone runs |
| `setpoint_band` | an object `{"heat": "20.0", "cool": "24.0"}`: two numbers as decimal text (section 2) on the grid, each in its range, `heat` not above `cool`; only where offered (7.5.2) |
| `fan`, `vane`, `hvane` | a word of that constraint's `enum` |

**Settled here (S29).** A `setpoint_band` value that is not an object of
exactly the members `heat` and `cool`, each a string of decimal text
(section 2), is malformed (`400`). A request id repeated with the same kind
and the same two numbers (compared as numbers: `"20"` equals `"20.0"`)
is a repeat; with other numbers it is `request-id-reused`. The `command`
and `refused` messages and the read-back carry the value as an object.

**Zone semantics.** The controller writes each member in turn.

- A member that does not support the kind is skipped and not counted in
  `targeted`.
- A member known to be unreachable is not written; it counts in
  `targeted`.
- **Settled here (S25).** `mode` to a member whose power is off sends
  power on first, then the mode, and does not send the mode when power on
  did not confirm (serin-multi's rule). A client sets a mode and turns the
  unit on with one command.
- A controller MUST refuse a value outside the constraint's `enum`, or a
  setpoint off the grid or outside the range, as `not_sent` with
  `bad_arg`. It never substitutes another value.

### 10.4 The answer

| Status | Body | Meaning |
|---|---|---|
| `202` | `{"request_id","zone_id","pending":true}` | admitted; the outcome follows on the stream |
| `200` | the result (10.7) | the outcome is already known: the id was a repeat of a finished command, or the controller refused the kind at once (`not_sent`, `unsupported`) |
| `400` | Problem, `about:blank` or `malformed-body` | the body is not exactly the three members, or the request id or a value is malformed (empty, too long, not text, or for `setpoint_band` not the object of two decimal texts of 10.3) |
| `404` | `no-such-zone` | no zone by that id |
| `409` | `command-busy` | another command is running on the controller; this one was not admitted and its id was not used |
| `409` | `stale-request-id` | the id's generation has retired (10.2) |
| `409` | `device-restarting` | the controller is about to restart; nothing was admitted |
| `422` | `request-id-reused` | this id was already used for a different kind or value |

**Settled here (S26).** A value that is well formed but not acceptable
(outside the `enum`, off the grid, outside the range) is admitted and ends
`not_sent` with `bad_arg`. Only a value that is not well formed is `400`.
A client handles both `200` and `202`.

### 10.5 Outcomes

The outcome arrives as a `command` or `refused` message with the same
`request_id` (9.9).

| `outcome` | Meaning |
|---|---|
| `confirmed` | every member written acknowledged it (and, for a kind the controller reads back, reported the new value) |
| `unconfirmed` | a frame went out and a member did not confirm. The write may have landed; a client does not retry it blindly |
| `not_sent` | nothing went out; `ns_reason` says why |

`ns_reason` words: `none`, `slot_busy`, `throttled`, `listen_only`,
`bus_down`, `bad_arg`, `no_arbitration`, `fault`, `unsupported`,
`outside_limit`, `restarting`, `not_ready`, `unreachable`, `zone_budget`.

| `ns_reason` | Meaning |
|---|---|
| `bad_arg` | a value the zone cannot take |
| `outside_limit` | a value outside a limit the owner set on the zone |
| `unsupported` | no member offers this kind |
| `not_ready` | the controller has not read the units for this kind since it started; try again shortly |
| `throttled` | the bus write budget is spent for now |
| `unreachable` | the members to write were unreachable |
| `zone_budget` | the zone command's 20-second limit passed first |
| `bus_down`, `slot_busy`, `no_arbitration` | the bus could not be used |
| `listen_only` | the controller is set not to transmit |
| `fault` | the controller could not send for an internal reason |
| `restarting` | the controller is restarting |

### 10.6 Timing

A zone command finishes within 20 seconds of admission. A client waits for
its outcome for 25 seconds. With none by then it reads the outcome by id
once (10.7, or 10.8 for a unit command): a `refused` message may have been
skipped (S23). A `200` there is the outcome; a `202`, an error or no answer
is reported as an error, and the client closes the stream and attaches
again.

The entity shows the new value when the `obs` message arrives, not when the
command is sent.

**What the Home Assistant integration raises (informative).**

| Outcome | To the user |
|---|---|
| `confirmed` | nothing |
| `unconfirmed` | an error: the unit did not confirm |
| `not_sent` with `bad_arg`, `outside_limit`, `unsupported` | a validation error naming the value |
| `not_sent` with `not_ready`, `throttled`, `unreachable`, `zone_budget`, `bus_down`, `slot_busy`, `no_arbitration`, `restarting`, or a word it does not know | an error: try again |
| `not_sent` with `listen_only` or `fault` | an error naming the controller's state; a retry will not help |
| `409 command-busy` | one retry after the next `command` or `refused` message, or after 5 s, whichever is first; then an error |
| no outcome in 25 s, and none by id either | an error; the stream is attached again |

The last three rows of `not_sent` above are **settled here (S27)**: the
design's table left them out.

### 10.7 Reading an outcome back

`GET /api/v1/zones/{zone_id}/commands/{request_id}` answers `202`
`{"request_id","zone_id","pending":true}` while the command runs, and `200`
with the result once done:

| Member | | Meaning |
|---|---|---|
| `request_id`, `zone_id`, `kind`, `value` | req | the command |
| `outcome`, `ns_reason`, `confirmed`, `targeted` | req | as in 9.9 |
| `members` | opt | `[{"unit","outcome","reason"}, ...]`; `outcome` adds `skipped` |
| `replayed`, `ms` | opt | serin-multi's members |

`404` `no-such-request` for an id never admitted; `409`
`stale-request-id` for one from a retired generation or an earlier boot.
A client uses this route when it lost the stream while a command was
running, and when no outcome arrived within its wait (10.6).

### 10.8 The filter reset: a unit command

**Owner ruling (R3).** The filter reset says that one unit's filter was
cleaned, so it is a command to one unit and never a zone command. This
section follows the route as serin-multi built it.

`POST /api/v1/units/{addr}/commands`, scope `control`, with exactly these
three string members:

```json
{"request_id": "5c1d2e3f4a5b6c7d-0000002a-0a1b2c3d4e5f6071", "kind": "filter_reset", "value": "confirmed"}
```

| Status | Body | Meaning |
|---|---|---|
| `202` | `{"request_id","pending":true}` | admitted; the outcome follows on the stream |
| `200` | the outcome document, below | the outcome is already known: a repeat of a finished request, or a kind the route refuses at once |
| `400` | Problem | the body is not exactly the three string members, or the request id is malformed |
| `409` | `command-busy` | a unit, zone or selection command is queued or running; this one was not admitted |
| `409` | `stale-request-id`, `device-restarting` | as in 10.4 |
| `422` | `request-id-reused` | as in 10.4 |

The outcome document is `{"request_id","outcome","ns_reason"}`, with
serin-multi's optional `rounds`, `replayed` and `ms`. It has no `zone_id`,
`kind`, `value`, `confirmed` or `targeted`.

- `filter_reset` is the route's only kind. Any other kind is answered at
  once with a stored `not_sent`/`unsupported`; nothing is sent.
- **The gate.** The reset is sent while the unit reports a current, valid
  filter sign, lit or clear; otherwise it ends `not_sent`/`unsupported`.
  There is no `404` for an address the controller does not know: the gate
  answers for it.
- The route does not refuse on reachability. The reset goes out once,
  never retried, and is `confirmed` only when the unit's own re-read shows
  the sign clear; the `obs` message for `filter_sign` follows. An
  unreachable unit ends `unconfirmed`, or `not_sent` with the reason the
  write failed for.
- A client sends only `confirmed`. Another value ends `not_sent`
  (serin-multi: the write cannot be built).
- The request id and its rules are those of 10.2. One id space serves both
  command routes, and one command runs at a time on the controller.
- The outcome reaches the stream as a `command` message for the unit (9.9).

**Reading it back.** `GET /api/v1/commands/{request_id}?unit=<addr>&kind=filter_reset&value=confirmed`,
scope `read`: `202` `{"request_id","pending":true}` while it is queued or
running, then `200` with the outcome document. `400` when a query member is
missing or out of bounds; `404` `no-such-request` for an id never admitted;
`409` `stale-request-id` for a retired generation; `422`
`request-id-reused` when the query names another unit, kind or value than
the id was admitted with.

**Settled here (S30).** A client of this API uses the read-back as for
zone commands (10.7): after a lost stream, or with no outcome within its
wait.

## 11. Issues

### 11.1 Definitions and subjects

Every controller supports `bus_down`. Other controller definitions in
the table require an explicit declaration in `controller_issue_defs`
(7.1). A producer that sends the array lists `bus_down` and each supported
controller definition once. The list describes capability and stays fixed
through issue transitions. A change of support changes `crev` (7.6).

Ignore unknown definitions, undeclared optional controller definitions
and controller issues carrying a nonzero subject or a `subject_kind`.
For a supported definition, `present` includes a restored occurrence.
`cleared` turns it off. Absence establishes a clear state only after a
complete replay for the current capabilities. A connection loss does
not clear an issue. Only `bus_down` signals loss of the link to units.
None of the controller definitions admits the clear action in 11.3.

| `def` | Subject | Meaning |
|---|---|---|
| `bus_down` | `0`, the controller | the controller cannot reach the units' bus or link |
| `bus_degraded` | `0`, the controller | bus errors persist while the link is up |
| `state_persist_failed` | `0`, the controller | the controller could not save its state |
| `ctl_addr_occupied` | `0`, the controller | another device uses the controller's address |
| `group_map_changed` | `0`, the controller | the group map changed (informational) |
| `unit_unreachable` | a unit | the unit stopped answering |
| `unit_fault_recorded` | a unit | the unit recorded a fault. `fault_code` carries it while the controller holds the evidence (9.8). It stays until it is cleared (11.3) or the unit's input changes |

**Unit subjects (S28).** A producer can mark its existing numeric unit
subject with `subject_kind`. Join `addr` to the unit's address and
`equipment_id` to its equipment identity in `GET /api/v1/common` (7.3).
Use the same join for replay and live changes. A recorded fault can outlive
the unit. Keep an unmatched equipment subject separate from a replacement
at the same address. A unit that moves keeps its equipment identity.

An unmarked v1 subject normally names an address. Earlier M-NET firmware
sent an equipment identity in that field. Use a unique match when the
current units agree or only one interpretation matches. If the two point
to different units, or the kind is unknown, leave the issue unresolved.
The census alone cannot distinguish an old, departed equipment identity
from a reused address. Producers should mark unit subjects to remove this
ambiguity.

The issue's title and text are the client's own translations keyed by
`def`. The API sends no text for them. An issue entity follows only the
controller's availability, so a fault stays visible while its unit is
unreachable.

### 11.2 On the stream

`cond` messages (9.8): every present issue in the replay, then each change.

### 11.3 Clearing an issue

`POST /api/v1/conditions/{def}/{subject}/clear`, no body, scope `respond`.
Copy the original numeric `subject` from the `cond` message into the URL,
including for an equipment identity (S28).

| Status | Body or type | Meaning |
|---|---|---|
| `200` | `{"cleared":true,"seq":<integer>}` | cleared; a `cond` message with `state` `cleared` follows |
| `404` | `no-such-condition` | no such definition or subject |
| `409` | `verb-not-legal` | this definition is not cleared by a person |
| `409` | `wrong-state` | the issue is not present |

Only `unit_fault_recorded` is cleared this way.

## 12. A one-unit firmware

A firmware for one indoor unit serves the same documents with one unit and
one zone.

- The unit has `addr` `1`, `equipment_id` `1`, `cls` `"I"`, and `zone_id`
  `"z1"`. There is no outdoor unit: `ambient_temp` and `compressor_hz` are
  readings of unit `1`.
- The zone `z1` has `lead` `1`, `members` `[{"unit":1,"equipment_id":1}]`,
  and the controller's name unless the owner named it.
- `bus` on `boundary` is the state of the link to the unit; `bus_down` is
  the issue when the link fails, and `reach` turns `unreachable`.
- `adm` is a fixed prefix (S24).
- `seen` is `0` (S21).
- `fault` is the unit's error code as text, `""` when none (S13).
- A firmware with no credential declares `none`.
- A firmware that cannot advertise `_http._tcp` relies on DHCP (4.2).

## 13. Conformance

This repository holds the reference:

- `fixtures/`: two example controllers. `hub.json` is a hub with twenty
  units in zones; `single.json` is a one-unit controller in mode `none`.
  `fixtures/wire/` holds the documents and replays the mock makes of them.
- `src/serin_mock/`: a mock controller that serves this contract from a
  fixture, in either mode, over real HTTP and WebSocket.
- `src/serin_conformance/`: a pytest suite that checks a host against this
  contract. It is read-only unless asked otherwise, sends one request at a
  time, and lists every member a host lacks rather than stopping at the
  first. See `src/serin_conformance/README.md`.

A firmware conforms when the suite passes against it with no findings.

## Appendix A: points settled here

Each was open in the design or disagreed with a controller's present
documents. On 2026-12-19 the owner accepted S7, S8, S18, S22, S23 and S28
into the design; the others stand as written here unless an owner ruling
(Appendix C) changed them. S11 and S12 were rewritten after rulings R2 and
R3; S29 and S30 were added then. S10 and S12 were rewritten, and S31 and
S32 added, when the design made the static read a static view
(2026-12-19). S33 was added on 2026-12-20 with owner ruling R9. S34 was
added on 2026-12-28; its rule for the time of the last start was rewritten
on 2026-12-29, when a fixed allowance of a minute was found to be passed by
the drift between the controller's counter and the client's clock. S35 was
added on 2026-12-29 with the owner's approval.

| # | Section | Point |
|---|---|---|
| S1 | 2 | Numeric values are decimal text with `.`, no exponent; a client does not depend on the count of decimal places |
| S2 | 4.1 | TXT key order; `tier` absent where it does not apply; a controller without `id` does not conform |
| S3 | 4.3 | The probe reads only the status and the header of the `401` |
| S4 | 5.2 | Sign out whenever a session was opened, even after a failed mint |
| S5 | 5.4 | `DELETE /api/v1/token`: no body, `204`; `401` without a credential or with an unknown token; a session alone is `403 token-required`; the stream closes `4002`; absent in mode `none` |
| S6 | 7.1 | `name` is never empty |
| S7 | 7.1 | `common.crev` in the static document. In the design since 2026-12-19 |
| S8 | 7.3 | `cls` stays `"I"`/`"O"`/`""`; class `""` makes no entity; `model` optional, sent only when known; outdoor `constraints` is `[]` or absent; only static members, live members come only from the stream. In the design since 2026-12-19 |
| S9 | 7.5 | the six kinds always listed; `setpoint_band` only where offered; `filter_reset` only on a unit with a filter sign; `basis` is not branched on; `owner-configured` for a list a person set |
| S10 | 7.5.1 | top-level `step`; `ranges` keys follow the subject's own mode list, never `fan`; no `range` or `reported_range` in this document; `available` is true while any mode's range is known; a `null` in `ranges` is unknown. In the design since 2026-12-19 |
| S11 | 7.5.2 | `setpoint_band`'s element carries `step`, `heat` and `cool` ranges; `heat` equal to `cool` is accepted; sent in `auto` (replaces the earlier S11 on two kinds) |
| S12 | 7.5.4 | `filter_reset`'s `available` is true while the unit reports a filter sign at all, of any age; the route accepts while the reading is current; a client offers the reset from the `filter_sign` reading. In the design since 2026-12-19 |
| S13 | 8 | on/off readings compared without case; unknown words are unknown; `fault` `""` means none |
| S14 | 9.1 | a controller without resume closes `1008` on a query |
| S15 | 9.1 | a client sends nothing; a controller may accept serin-multi's subscriptions |
| S16 | 9.2 | at least one stream place a client of this API can take |
| S17 | 9.4 | `device` is the first message of the replay |
| S18 | 9.5 | heartbeat fixed at 30 s; an extra `boundary` within about a second of a change in `adm`, `bus` or `crev`, outside the schedule; 75 s without a `boundary` means a dead stream. The extra `boundary` is in the design since 2026-12-19 |
| S19 | 9.6 | `device` message members |
| S20 | 9.7 | the required members of `obs` |
| S21 | 9.8 | `seen_seq` `0` where there is no watermark |
| S22 | 9.8 | `fault_code` on a `unit_fault_recorded` `cond` message. In the design since 2026-12-19 |
| S23 | 9.9 | `command` exactly once; `refused` at most once and without `ctr` (firmware finding, 2026-12-19); a missing outcome is read by id; repeats send nothing; other clients' outcomes are ignored. In the design since 2026-12-19 |
| S24 | 10.2 | fixed prefix `<boot nonce>-00000000-` and `adm_ms` `null` where there are no generations |
| S25 | 10.3 | `mode` to an off member powers it on first |
| S26 | 10.4 | a well-formed but unacceptable value is admitted and ends `bad_arg`; only a malformed one is `400` |
| S27 | 10.6 | the raise rule for `ns_reason` words the design did not map |
| S28 | 11.1 | an optional `subject_kind` distinguishes a unit's `addr` from its `equipment_id`. The v1 address convention of 2026-12-19 and older unmarked M-NET equipment subjects coexist |
| S29 | 10.3 | a malformed `setpoint_band` value is `400`; repeats compare the two numbers; outcomes carry the value as posted |
| S30 | 10.8 | the unit route's read-back is used only after a lost stream. The rest of 10.8 follows the route serin-multi built (it replaced this text's earlier choices on reachability, `404` and the read-back) |
| S31 | 7 | the static read is a static view: a reading never changes its bytes, only configuration does; no reach, seen times, `climate_action`, status words, `shown`, `members_differ`, `range` or `reported_range`; `common.version` `0` is a draft. In the design since 2026-12-19 |
| S32 | 7.4 | a zone's constraints are those of the unit it shows; in a mixed zone they change with that unit, and `crev` with them. In the design since 2026-12-19 |
| S33 | 7.7 | Described readings (2026-12-20, from owner ruling R9): optional `readings` at the top (`key`, `name`, `kind`, `unit`, `quantity`) and on each unit (`key`, `polled` and optional `name`, `presentation`, `role`, `poll_controlled`), version stays 1; every key on a unit is described at the top, each key once in each list; an unknown `quantity` is `number` or `text` by `kind`; a unit's stored settings are not listed (the firmware's judgement, not checkable by a client), and any named key may be listed; values are ordinary `obs` messages; a key never changes meaning |
| S34 | 6.1 | The controller's health (2026-12-28): an optional route `GET /api/v1/device`, `read` scope, version stays 1; `404` means not served; optional members `uptime_s`, `reset_reason` and `wifi.rssi_dbm`, each used only when present; a client reads it at most once a minute, and once when its stream attaches again, and only while its stream is attached; the time of the last start is worked out once for each start: again only when `uptime_s` is lower than in the read before, or the new value is later than the kept one by more than a minute plus one thousandth of `uptime_s` |
| S35 | 9.10 | State while detached (2026-12-29): a client that attaches again may keep showing the state it last held for at most 10 seconds from the first loss of the stream; after them, with no `replay_end`, every entity is unavailable until the next `replay_end`; a client that stops shows unavailable at once. A rule for clients only: a controller serves nothing new, and the version stays 1 |

## Appendix B: problem types

A Problem's `type` is the firmware's problem namespace, then `:`, then a
slug; or a registered IANA URI. **A client matches on the slug: the part
after the last `:` (or after `#` in an IANA URI), never on `title`.** The
namespace differs between firmwares. serin-multi's is
`tag:serin-labs.com,2026:serin` (owner ruling R5), so its types read
`tag:serin-labs.com,2026:serin:command-busy`. The mock in this repository
uses another namespace on purpose, so its tests prove that a client
matches on the slug alone.

| Slug | Status | Where |
|---|---|---|
| `insufficient-scope` | 403 | any route; member `required_scope` |
| `bad-credentials` | 401 | `POST /api/v1/auth/login` |
| `rate-limited` | 429 | `POST /api/v1/auth/login`, with `Retry-After` |
| `host-not-recognized` | 421 | `POST /api/v1/auth/login` on a password-free controller |
| `temporary-reduced-capacity` | 503 | IANA type; the controller cannot serve now |
| `malformed-body` | 400 | a body not of the route's shape |
| `invalid-token-name`, `invalid-token-scopes` | 400 | `POST /api/v1/tokens`; member `why` |
| `token-name-in-use` | 409 | `POST /api/v1/tokens` |
| `token-store-full` | 507 | `POST /api/v1/tokens` |
| `no-such-token` | 404 | `DELETE /api/v1/tokens/{name}` |
| `token-required` | 403 | `DELETE /api/v1/token` with a session and no token |
| `no-such-zone` | 404 | the zone command routes |
| `command-busy` | 409 | `POST` command, either route, while any command is queued or running |
| `stale-request-id` | 409 | the command routes |
| `device-restarting` | 409 | `POST` command; member `request_id` |
| `request-id-reused` | 422 | `POST` command, either route; the unit read-back when its query differs |
| `no-such-request` | 404 | `GET` command, either read-back |
| `no-such-condition` | 404 | clear |
| `verb-not-legal`, `wrong-state` | 409 | clear |
| `device-unavailable` | 503 | `GET /api/v1/device` on serin-multi, with `Retry-After` (6.1) |

A `400` for a malformed request may be `about:blank`. A `401` from any
route carries `WWW-Authenticate: Bearer` and its body is not read.

## Appendix C: owner rulings

Decided by the owner on 2026-12-19, after the first draft of this text and
the mock controller, except where a date is given.

| # | Section | Ruling |
|---|---|---|
| R1 | 7.5, 7.5.3 | One vocabulary for `fan`, `vane` and `hvane`; each firmware maps its own words onto it |
| R2 | 7.5.2, 10.3 | `setpoint_band` replaces `setpoint_heat` and `setpoint_cool`: value `{"heat","cool"}`, one command, one outcome; `heat` above `cool` is `bad_arg`. The readings `target_temp_heat` and `target_temp_cool` stay |
| R3 | 7.5.4, 10.8 | The filter reset is a unit command on `POST /api/v1/units/{addr}/commands`, never a zone kind; its element is on the unit object only |
| R4 | 5.2 | On `409 token-name-in-use` the client deletes the token of exactly its own name with the session it holds, then mints again; it deletes no other token |
| R5 | Appendix B | serin-multi's Problem namespace becomes `tag:serin-labs.com,2026:serin`; clients match on the slug |
| R6 | 7.5.1, 8 | Firmware stays as it is: on/off readings may come in either case, and a client compares them without case; a client never sends a setpoint in `fan`, and a controller's answer to one is not specified |
| R7 | — | The repository's CI runs on every pull request and every push to `main` |
| R8 | 2, 10.3 | The `setpoint_band` value is decimal text, `{"heat":"20.0","cool":"24.0"}`, so one number rule holds for every command value |
| R9 | 7.7 | 2026-12-20. Users want every reading the firmware decodes, and the list changes as the firmware learns more units, so the controller describes its readings in the static read and the integration holds no list of them: one diagnostic entity per described key of each unit, enabled when first seen polled, and enabled later by the integration only when it disabled it itself. Follow detailed polling (7.7) is off by default and extends this only for readings the owner opts into managing. |

## Appendix D: not ruled yet

| # | Section | Question |
|---|---|---|
| O1 | 9.2 | A third stream place for tokens. With two, a half-open TCP connection keeps a place for up to about 30 s, and a quick reconnect beside a second client can meet `1013` |
| O2 | 9.1 | Resume. Every attach replays every reading (about 84 per unit on serin-multi); a client of version 1 always attaches fresh (S14) |
| O3 | 7.5.2 | A gap between the two setpoints. No minimum gap is defined; a unit that enforces a deadband may leave a band the API accepted `unconfirmed`, or adjust it. A later `min_gap` member on the element would let a client stay inside it |
| O6 | 7.5.3 | The CN105 words in the mapping table come from the design and were not checked against a CN105 firmware's source |

O4 (reading a unit command back) and O5 (the filter reset's gate and its
reachability rule) were closed by the unit route as serin-multi built it
(10.8).

**Notes for the client library.** Design notes, not rules of the API:

| # | Section | Note |
|---|---|---|
| N1 | 9.5, 11.1 | `bus` on `boundary` is a hint. The library takes availability from the `bus_down` issue, not from `bus` |

**Readings of the contract the Home Assistant integration relies on.** How
`aioserin` reads points the text leaves to a client; the integration
depends on each:

| # | Section | Reading |
|---|---|---|
| N2 | 4.1 | TXT keys are compared without case, and `api` is not read: a record is offered when `vendor` is `serin`, `common` is at least the lowest version the client needs, `id` is 12 lowercase hex characters and `auth` is `token` or `none` |
| N3 | 5.2 | A `401` to the password `POST` is a wrong password whatever its `type`; the client shows it and makes no second attempt until the user submits again |
| N4 | 5.3, 9.2 | A `401` on any route or close `4002` starts reauthentication; a `403` `insufficient-scope` or close `4003` does too, because a new token carries the scopes the client asks for |
| N5 | 7.6, 9.10 | The library reads the static read again after every `replay_end`. The integration builds its devices from the units and zones of each read, and sets itself up again only when that set of devices changes, not on every new `crev` |
| N6 | 8.2 | A zone's readings are those of its `shown` unit. The zone's mode, while no member is reachable, is the lead unit's last `mode`; `auto_heat` and `auto_cool` are `auto` |
| N7 | 7.5, 8 | A word outside a constraint's `enum`, or outside the Common API's words for its kind, is shown as unknown, never sent |
| N8 | 7.5.4, 10.8 | The filter reset is offered while the unit's element is listed and available and its `filter_sign` reading is `current` and `valid`, lit or clear |
| N9 | 8.1, 11.1 | A unit's entities follow its `reach` (`reachable` only); its issue entities follow only the controller's stream, so an unreachable unit's issues stay visible |
| N10 | 10.6 | `409 stale-request-id` gets one new request id and one retry; a lost transport answer to a `POST` is sent once more with the same request id, which the controller does not admit twice (10.2) |
| N11 | 7.7 | A described reading is read leniently, element by element: an element that is not an object, or lacks a non-empty string `key` or `name`, or a string `kind`, is skipped; a second element with the same key is skipped; a unit's key with no description at the top is skipped; a `polled` that is not a boolean is `false`; a `kind` the client does not know is `text`. A malformed `readings` never fails the static read. A unit's missing, blank or malformed name falls back to the shared description. Ignore malformed or unknown `presentation` and `role` values. Ignore `poll_controlled` unless both it and `polled` are booleans. |
| N12 | 7.7 | Home Assistant's pressure class has no MPa, so a `pressure` reading in `MPa` is shown in kPa (the value times 1000), as serin-multi's own MQTT discovery does; a unit the class does not accept leaves the entity without a device class. Display precision comes from `quantity`, as the document carries none: 1 decimal for `room_temperature`, `temperature`, `temperature_delta` and `current`; 0 for `frequency`, `voltage`, `percent`, `pulse` and `step`; 0 for `pressure` (2 in bar, atm or inHg), so a kPa value converted to psi has 0 too; none for `number` and an unknown word, which show as received. Home Assistant adjusts it when it converts a unit and applies it only where a state is shown; the state holds the unrounded value |
