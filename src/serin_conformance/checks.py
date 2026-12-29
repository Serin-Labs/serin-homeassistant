"""Checks of documents and messages against contract/common-api-v1.md.

Every check returns a list of findings, plain sentences, and never stops at
the first: a firmware author gets the whole list at once.
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

JSON = dict[str, Any]

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "contract" / "schema"
COMMON_VERSION = 1
CONTROLLER_ISSUES = (
    "bus_down",
    "bus_degraded",
    "state_persist_failed",
    "ctl_addr_occupied",
    "group_map_changed",
)

REACH = {"reachable", "unreachable", "unknown"}
CLIMATE_ACTION = {"off", "idle", "heating", "cooling", "drying", "fan", "preheating", "defrosting"}
FRESHNESS = {"current", "stale", "unknown"}
VALIDITY = {"valid", "suspect", "invalid", "unknown"}
STATUS = {"down", "unknown", "stale", "ok"}
NS_REASON = {
    "none", "slot_busy", "throttled", "listen_only", "bus_down", "bad_arg", "no_arbitration",
    "fault", "unsupported", "outside_limit", "restarting", "not_ready", "unreachable",
    "zone_budget",
}  # fmt: skip
UPDATE_STATES = {"unknown", "current", "available"}
MODES = ("cool", "heat", "dry", "fan", "auto")
ALWAYS_KINDS = ("power", "mode", "setpoint", "fan", "vane", "hvane")
# One vocabulary, in order (owner ruling R1, contract 7.5).
WORDS = {
    "fan": ("quiet", "low", "mid_low", "mid_high", "high", "auto"),
    "vane": ("auto", "pos1", "pos2", "pos3", "pos4", "pos5", "swing"),
    "hvane": ("stopped", "far_left", "left", "center", "right", "far_right", "split", "swing"),
}
RETIRED_KINDS = ("setpoint_heat", "setpoint_cool")  # replaced by setpoint_band (R2)
NUMBER = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
NUMERIC_KEYS = {
    "target_temp", "target_temp_heat", "target_temp_cool", "intake_temp", "ambient_temp",
    "compressor_hz", "power_w", "energy_kwh",
}  # fmt: skip
ONOFF_KEYS = {"power", "operation_on", "filter_sign"}
MODE_READINGS = {*MODES, "auto_heat", "auto_cool"}
WORD_KEYS = {"fan": "fan", "vane": "vane", "hvane": "hvane"}
REPLAY_ORDER = ["device", "zone", "unit", "obs", "seen", "cond", "boundary"]
# The static read is a static view (S31): members that follow the bus are
# on the stream only. Seen times are any member whose name holds "seen".
LIVE_UNIT_MEMBERS = ("reach", "climate_action", "operating_status", "status", "fault")
LIVE_ZONE_MEMBERS = ("shown", "members_differ")
MODE_MEMBERS = ("range", "reported_range")
# Described readings (7.7): the kinds. Any key may be listed, named keys too
# (rule 2); which values are a unit's settings is the firmware's judgement and
# is not checked.
READING_KINDS = ("number", "onoff", "enum", "text")
# The controller's health (6.1): why it last started.
RESET_REASONS = {
    "poweron", "ext", "sw", "panic", "int_wdt", "task_wdt", "wdt", "brownout", "pwr_glitch",
    "cpu_lockup", "deepsleep", "sdio", "usb", "jtag", "efuse", "unknown",
}  # fmt: skip


@cache
def validator(name: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema)


def schema_findings(name: str, document: Any, where: str) -> list[str]:
    out = []
    errors = sorted(validator(name).iter_errors(document), key=lambda e: list(e.absolute_path))
    for err in errors:
        path = "/".join(str(p) for p in err.absolute_path)
        at = f"{where}/{path}" if path else where
        if err.validator == "required":
            missing = err.message.split("'")[1] if "'" in err.message else err.message
            out.append(f"{at}: lacks member '{missing}'")
        elif err.validator == "not" and isinstance(err.instance, dict):
            # The one `not` in the schemas: a zone listing filter_reset (R3).
            out.append(f"{at}: kind {err.instance.get('kind')!r} is not allowed here")
        else:
            out.append(f"{at}: {err.message}")
    return out


def by_kind(constraints: list[JSON]) -> dict[str, JSON]:
    return {c["kind"]: c for c in constraints if isinstance(c, dict) and "kind" in c}


def check_constraints(constraints: list[JSON], where: str) -> list[str]:
    out = []
    kinds = by_kind(constraints)
    for kind in ALWAYS_KINDS:
        if kind not in kinds:
            out.append(f"{where}: lacks a '{kind}' constraint element (available or not)")
    for kind in RETIRED_KINDS:
        if kind in kinds:
            out.append(f"{where}: lists '{kind}'; version 1 uses 'setpoint_band' (7.5.2)")
    mode = kinds.get("mode")
    modes = mode.get("enum") if mode and mode.get("available") else None
    if isinstance(modes, list) and [m for m in MODES if m in modes] != modes:
        out.append(f"{where}: mode enum {modes} is not in the order cool, heat, dry, fan, auto")
    for kind, vocabulary in WORDS.items():
        element = kinds.get(kind)
        words = element.get("enum") if element and element.get("available") else None
        if not isinstance(words, list):
            continue
        # Words outside the vocabulary are reported by the schema.
        known = [w for w in words if w in vocabulary]
        if [w for w in vocabulary if w in known] != known:
            out.append(f"{where}: {kind} enum {words} is not in the order {', '.join(vocabulary)}")
    band = kinds.get("setpoint_band")
    if band:
        step = band.get("step")
        for side in ("heat", "cool"):
            rng = band.get(side)
            if isinstance(rng, dict):
                out += range_findings(rng, step, f"{where}/setpoint_band", side)
        heat_min = (band.get("heat") or {}).get("min")
        cool_max = (band.get("cool") or {}).get("max")
        if (
            isinstance(heat_min, int | float)
            and isinstance(cool_max, int | float)
            and heat_min > cool_max
        ):
            out.append(f"{where}/setpoint_band: no heat value is at or below a cool value")
        if isinstance(modes, list) and "auto" not in modes:
            out.append(f"{where}/setpoint_band: listed while the mode enum has no 'auto'")
    element = kinds.get("setpoint")
    if element and isinstance(element.get("ranges"), dict):
        step = element.get("step")
        for mode_key, rng in element["ranges"].items():
            if isinstance(rng, dict):
                out += range_findings(rng, step, f"{where}/setpoint", f"ranges.{mode_key}")
            if isinstance(modes, list) and mode_key not in modes:
                out.append(f"{where}/setpoint: ranges has '{mode_key}', not in the mode enum")
        for mode_key in modes if isinstance(modes, list) else []:
            if mode_key != "fan" and mode_key in MODES and mode_key not in element["ranges"]:
                out.append(
                    f"{where}/setpoint: ranges has no key for '{mode_key}', which the mode "
                    "enum offers (S10: the keys follow the mode list)"
                )
        any_known = any(isinstance(r, dict) for r in element["ranges"].values())
        if isinstance(element.get("available"), bool) and element["available"] is not any_known:
            out.append(
                f"{where}/setpoint: available is {str(element['available']).lower()} but "
                f"{'a' if any_known else 'no'} mode's range is known (S10: available while "
                "any mode's range is known)"
            )
    if element:
        for member in MODE_MEMBERS:
            if member in element:
                out.append(
                    f"{where}/setpoint: carries '{member}', which follows the current mode; "
                    "the static read leaves it out (S10, S31)"
                )
    return out


def range_findings(rng: JSON, step: Any, where: str, name: str) -> list[str]:
    """`min` not above `max`, both on the setpoint grid."""
    out: list[str] = []
    lo, hi = rng.get("min"), rng.get("max")
    if not (isinstance(lo, int | float) and isinstance(hi, int | float)):
        return out
    if lo > hi:
        out.append(f"{where}: {name} min {lo} above max {hi}")
    if isinstance(step, int | float) and step > 0:
        for bound in (lo, hi):
            if abs(bound / step - round(bound / step)) > 1e-9:
                out.append(f"{where}: {name} bound {bound} is off the {step} grid")
    return out


def check_readings(doc: JSON) -> list[str]:
    """Described readings (7.7): every key on a unit is described at the top,
    each key once in each list, and a known `kind`."""
    out: list[str] = []
    top = doc.get("readings")
    described: set[str] = set()
    if isinstance(top, list):
        for element in top:
            if not isinstance(element, dict) or not isinstance(element.get("key"), str):
                continue  # the schema reports it
            key = element["key"]
            where = f"common/readings/{key}"
            if key in described:
                out.append(f"{where}: described twice (7.7: each key once)")
            described.add(key)
            kind = element.get("kind")
            if isinstance(kind, str) and kind not in READING_KINDS:
                out.append(f"{where}: kind {kind!r} is not one of {', '.join(READING_KINDS)}")
    for unit in doc.get("units") or []:
        if not isinstance(unit, dict) or not isinstance(unit.get("readings"), list):
            continue
        where = f"common/units/{unit.get('addr')}/readings"
        listed: set[str] = set()
        for element in unit["readings"]:
            key = element.get("key") if isinstance(element, dict) else None
            if not isinstance(key, str):
                continue  # the schema reports it
            if key in listed:
                out.append(f"{where}: lists {key!r} twice (7.7: each key once)")
            listed.add(key)
            if key not in described:
                out.append(
                    f"{where}: lists {key!r}, which the top-level readings do not describe "
                    "(7.7 rule 5)"
                )
    return out


def draft_finding(version: int) -> str:
    return (
        f"common: the host serves a draft (common.version {version}), not version "
        f"{COMMON_VERSION}; its members were not checked"
    )


def live_findings(obj: JSON, names: tuple[str, ...], where: str, seen_times: bool) -> list[str]:
    """Members that follow the bus have no place in the static read (S31)."""
    found = [n for n in names if n in obj]
    if seen_times:
        found += [n for n in obj if "seen" in n and n not in found]
    return [
        f"{where}: carries '{n}', which follows the bus; the static read leaves it out (S31)"
        for n in found
    ]


def check_common(doc: Any) -> list[str]:
    """GET /api/v1/common (section 7)."""
    out = schema_findings("common", doc, "common")
    if not isinstance(doc, dict):
        return out
    version = doc.get("common", {}).get("version") if isinstance(doc.get("common"), dict) else None
    if isinstance(version, int) and version < COMMON_VERSION:
        # A draft lacks members by its nature; listing them helps no one (7.1).
        return [draft_finding(version)]
    update = (
        (doc.get("device") or {}).get("update") if isinstance(doc.get("device"), dict) else None
    )
    if isinstance(update, dict) and update.get("state") not in UPDATE_STATES:
        out.append(f"common/device/update: state {update.get('state')!r} is not a known word")
    out += check_readings(doc)
    units = {u.get("addr"): u for u in doc.get("units") or [] if isinstance(u, dict)}
    zones = {z.get("id"): z for z in doc.get("zones") or [] if isinstance(z, dict)}
    for addr, unit in units.items():
        where = f"common/units/{addr}"
        out += live_findings(unit, LIVE_UNIT_MEMBERS, where, seen_times=True)
        if unit.get("cls") == "I" and isinstance(unit.get("constraints"), list):
            out += check_constraints(unit["constraints"], where)
        zid = unit.get("zone_id")
        if zid is not None and zid not in zones:
            out.append(f"{where}: zone_id {zid!r} names no zone")
        if unit.get("cls") == "O" and zid is not None:
            out.append(f"{where}: an outdoor unit has zone_id {zid!r}")
    for zid, zone in zones.items():
        where = f"common/zones/{zid}"
        out += live_findings(zone, LIVE_ZONE_MEMBERS, where, seen_times=False)
        members = [m.get("unit") for m in zone.get("members") or [] if isinstance(m, dict)]
        if any(not isinstance(a, int) for a in members):
            out.append(f"{where}: a member's 'unit' is not a whole number")
        elif members != sorted(a for a in members if isinstance(a, int)):
            out.append(f"{where}: members are not in ascending address order")
        if zone.get("lead") not in members:
            out.append(f"{where}: lead {zone.get('lead')} is not a member")
        for m in zone.get("members") or []:
            if not isinstance(m, dict):
                continue
            member = units.get(m.get("unit"))
            if member is None:
                out.append(f"{where}: member {m.get('unit')} is not in units")
                continue
            if member.get("cls") != "I":
                out.append(f"{where}: member {m.get('unit')} is not an indoor unit")
            if member.get("zone_id") != zid:
                out.append(f"{where}: member {m.get('unit')} has zone_id {member.get('zone_id')!r}")
            if member.get("equipment_id") != m.get("equipment_id"):
                out.append(f"{where}: member {m.get('unit')} equipment_id differs from the unit's")
        if isinstance(zone.get("constraints"), list):
            out += check_constraints(zone["constraints"], where)
    return out


def check_device(doc: Any) -> list[str]:
    """GET /api/v1/device (section 6.1), for a host that serves it. Every
    member is optional; one that is sent has its type and its words."""
    out = schema_findings("device", doc, "device")
    if not isinstance(doc, dict):
        return out
    reason = doc.get("reset_reason")
    if isinstance(reason, str) and reason and reason not in RESET_REASONS:
        out.append(f"device: reset_reason {reason!r} is not a known word (6.1)")
    return out


def check_txt(txt: dict[str, str], common: Any, probed_mode: str | None) -> list[str]:
    """The TXT record (section 4.1) against what the host serves."""
    if txt.get("vendor") == "serin" and "common" not in txt:
        # 4.1: a Serin controller that does not serve the Common API (serin-multi
        # Pro is one). A client does not offer it; listing its keys helps no one.
        return ["txt: vendor=serin with no common key: the host does not serve the Common API"]
    out = schema_findings("txt", txt, "txt")
    if probed_mode and txt.get("auth") and txt["auth"] != probed_mode:
        out.append(f"txt: auth={txt['auth']} but the unauthenticated probe says {probed_mode}")
    if isinstance(common, dict):
        device: dict[str, Any] = common["device"] if isinstance(common.get("device"), dict) else {}
        if txt.get("id") and txt["id"] != device.get("device_id"):
            out.append(f"txt: id={txt['id']} differs from device_id {device.get('device_id')}")
        version = (common.get("common") or {}).get("version")
        if txt.get("common") and str(version) != txt["common"]:
            out.append(f"txt: common={txt['common']} differs from common.version {version}")
    return out


def check_n(messages: list[JSON]) -> list[str]:
    out = []
    expected = 1
    for index, msg in enumerate(messages):
        n = msg.get("n")
        if n != expected:
            out.append(f"stream: message {index + 1} has n={n}, expected {expected}")
            if isinstance(n, int):
                expected = n
        expected += 1
    return out


def check_replay_order(kinds: list[str]) -> list[str]:
    """The replay is device, zone*, unit*, obs*, seen, cond*, boundary (9.4)."""
    out = []
    rank = {k: i for i, k in enumerate(REPLAY_ORDER)}
    known = [k for k in kinds if k in rank]
    last = -1
    for k in known:
        if rank[k] < last:
            out.append(f"stream replay: '{k}' came after a later kind; order is {REPLAY_ORDER}")
            break
        last = rank[k]
    for k in ("device", "seen"):
        count = known.count(k)
        if count != 1:
            out.append(f"stream replay: {count} '{k}' messages, expected exactly 1")
    if not known or known[-1] != "boundary" or known.count("boundary") != 1:
        out.append("stream replay: does not end with exactly one 'boundary'")
    return out


def described_kinds(common: Any) -> dict[str, str]:
    """Described key to its `kind` (7.7)."""
    top = common.get("readings") if isinstance(common, dict) else None
    if not isinstance(top, list):
        return {}
    return {
        d["key"]: str(d.get("kind"))
        for d in top
        if isinstance(d, dict) and isinstance(d.get("key"), str)
    }


def check_obs_value(
    msg: JSON, unit: JSON | None, described: dict[str, str] | None = None
) -> list[str]:
    key, value = msg.get("key"), msg.get("value")
    where = f"stream obs unit {msg.get('unit')} {key}"
    if not isinstance(value, str):
        return []
    kind = (described or {}).get(key) if isinstance(key, str) else None
    if (key in NUMERIC_KEYS or kind == "number") and not NUMBER.match(value):
        return [f"{where}: value {value!r} is not decimal text"]
    if (key in ONOFF_KEYS or kind == "onoff") and value.lower() not in ("on", "off"):
        return [f"{where}: value {value!r} is not on or off"]
    if key == "mode" and value not in MODE_READINGS:
        return [f"{where}: value {value!r} is not a mode word"]
    if key in WORD_KEYS and unit is not None:
        element = by_kind(unit.get("constraints") or []).get(WORD_KEYS[key])
        words = element.get("enum") if element else None
        if isinstance(words, list) and value not in words:
            return [f"{where}: value {value!r} is not in the {key} constraint {words}"]
    return []


def check_capture(messages: list[JSON], replay_end: int | None, common: Any) -> list[str]:
    """A fresh attach (section 9) against the static document."""
    out = check_n(messages)
    if replay_end is None:
        out.append("stream: no boundary with phase replay_end")
        replay = messages
    else:
        replay = messages[: replay_end + 1]
    out += check_replay_order([str(m.get("t")) for m in replay])
    for msg in messages:
        t = msg.get("t")
        where = f"stream {t} n={msg.get('n')}"
        out += schema_findings("stream", msg, where)
        if t == "unit":
            if msg.get("reach") not in REACH:
                out.append(f"{where}: reach {msg.get('reach')!r} is not a known word")
            action = msg.get("climate_action")
            if msg.get("cls") == "I" and action is not None and action not in CLIMATE_ACTION:
                out.append(f"{where}: climate_action {action!r} is not a known word")
        if t == "obs":
            for member, words in (("freshness", FRESHNESS), ("validity", VALIDITY),
                                  ("status", STATUS)):  # fmt: skip
                if member in msg and msg[member] not in words:
                    out.append(f"{where}: {member} {msg[member]!r} is not a known word")
    if not isinstance(common, dict):
        return out
    units = {u.get("addr"): u for u in common.get("units") or [] if isinstance(u, dict)}
    zones = {z.get("id"): z for z in common.get("zones") or [] if isinstance(z, dict)}
    equipment = {u.get("equipment_id") for u in units.values()}
    described = described_kinds(common)
    seen_units = [m.get("addr") for m in replay if m.get("t") == "unit"]
    seen_zones = [m.get("id") for m in replay if m.get("t") == "zone"]
    for addr in units:
        if seen_units.count(addr) != 1:
            out.append(f"stream replay: unit {addr} sent {seen_units.count(addr)} times")
    for zid in zones:
        if seen_zones.count(zid) != 1:
            out.append(f"stream replay: zone {zid} sent {seen_zones.count(zid)} times")
    for msg in replay:
        t = msg.get("t")
        if t == "zone" and msg.get("id") in zones:
            zone = zones[msg["id"]]
            members = [m.get("unit") for m in zone.get("members") or [] if isinstance(m, dict)]
            if msg.get("members") != members:
                out.append(f"stream zone {msg['id']}: members differ from /common")
            shown = msg.get("shown")
            if shown not in (0, *members):
                out.append(f"stream zone {msg['id']}: shown {shown} is not 0 or a member")
        if (
            t == "unit"
            and msg.get("addr") in units
            and msg.get("cls") != units[msg["addr"]].get("cls")
        ):
            out.append(f"stream unit {msg['addr']}: cls differs from /common")
        if t == "obs":
            unit = units.get(msg.get("unit"))
            if unit is None:
                out.append(f"stream obs: unit {msg.get('unit')} is not in /common")
            out += check_obs_value(msg, unit, described)
        if t == "cond":
            subject = msg.get("subject")
            unit_def = msg.get("def") in ("unit_unreachable", "unit_fault_recorded")
            if unit_def and msg.get("subject_kind") != "equipment_id" and subject not in units:
                hint = " (it is an equipment_id)" if subject in equipment else ""
                out.append(
                    f"stream cond {msg.get('def')}: subject {subject} is no unit's addr{hint} "
                    "(S28: address subjects must name a unit)"
                )
            definition = msg.get("def")
            if definition in CONTROLLER_ISSUES and (subject != 0 or "subject_kind" in msg):
                out.append(f"stream cond {definition}: expected subject 0 without subject_kind")
        if t == "boundary":
            crev = (common.get("common") or {}).get("crev")
            if msg.get("crev") != crev:
                out.append(
                    f"stream boundary: crev {msg.get('crev')} differs from /common crev {crev}"
                )
    heartbeats = [m for m in messages if m.get("t") == "boundary" and m.get("phase") == "heartbeat"]
    if replay_end is not None and not heartbeats:
        out.append("stream: no heartbeat boundary within the wait")
    return out


def check_outcome(msg: JSON, request_id: str, kind: str, value: Any) -> list[str]:
    where = f"stream {msg.get('t')} {request_id}"
    out = schema_findings("stream", msg, where)
    if msg.get("kind") != kind or msg.get("value") != value:
        out.append(f"{where}: kind/value {msg.get('kind')}/{msg.get('value')} differ from posted")
    if msg.get("ns_reason") not in NS_REASON:
        out.append(f"{where}: ns_reason {msg.get('ns_reason')!r} is not a known word")
    return out


def report(found: list[str]) -> None:
    """Fail with every finding at once."""
    assert not found, "the host does not conform:\n  - " + "\n  - ".join(found)
