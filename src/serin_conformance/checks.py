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
NUMBER = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
NUMERIC_KEYS = {
    "target_temp", "target_temp_heat", "target_temp_cool", "intake_temp", "ambient_temp",
    "compressor_hz", "power_w", "energy_kwh",
}  # fmt: skip
ONOFF_KEYS = {"power", "operation_on", "filter_sign"}
MODE_READINGS = {*MODES, "auto_heat", "auto_cool"}
WORD_KEYS = {"fan": "fan", "vane": "vane", "hvane": "hvane"}
REPLAY_ORDER = ["device", "zone", "unit", "obs", "seen", "cond", "boundary"]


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
    for heat_cool in (("setpoint_heat", "setpoint_cool"), ("setpoint_cool", "setpoint_heat")):
        if heat_cool[0] in kinds and heat_cool[1] not in kinds:
            out.append(f"{where}: has '{heat_cool[0]}' without '{heat_cool[1]}'")
    mode = kinds.get("mode")
    modes = mode.get("enum") if mode and mode.get("available") else None
    if isinstance(modes, list) and [m for m in MODES if m in modes] != modes:
        out.append(f"{where}: mode enum {modes} is not in the order cool, heat, dry, fan, auto")
    fan = kinds.get("fan")
    if fan and fan.get("available") and isinstance(fan.get("enum"), list):
        words = fan["enum"]
        if "auto" in words and words[-1] != "auto":
            out.append(f"{where}: fan enum {words} does not end with 'auto'")
    for kind in ("setpoint", "setpoint_heat", "setpoint_cool"):
        element = kinds.get(kind)
        if not element or not isinstance(element.get("ranges"), dict):
            continue
        step = element.get("step")
        for mode_key, rng in element["ranges"].items():
            if not isinstance(rng, dict):
                continue
            lo, hi = rng.get("min"), rng.get("max")
            if isinstance(lo, int | float) and isinstance(hi, int | float):
                if lo > hi:
                    out.append(f"{where}/{kind}: ranges.{mode_key} min {lo} above max {hi}")
                if isinstance(step, int | float) and step > 0:
                    for bound in (lo, hi):
                        if abs(bound / step - round(bound / step)) > 1e-9:
                            out.append(
                                f"{where}/{kind}: ranges.{mode_key} bound {bound} is off the "
                                f"{step} grid"
                            )
            if kind == "setpoint" and isinstance(modes, list) and mode_key not in modes:
                out.append(f"{where}/setpoint: ranges has '{mode_key}', not in the mode enum")
        rng = element.get("range")
        if isinstance(rng, dict) and rng.get("step") != step:
            out.append(f"{where}/{kind}: range.step {rng.get('step')} differs from step {step}")
    return out


def check_common(doc: Any) -> list[str]:
    """GET /api/v1/common (section 7)."""
    out = schema_findings("common", doc, "common")
    if not isinstance(doc, dict):
        return out
    version = doc.get("common", {}).get("version") if isinstance(doc.get("common"), dict) else None
    if isinstance(version, int) and version < COMMON_VERSION:
        out.append(f"common: version {version} is below {COMMON_VERSION}")
    update = (
        (doc.get("device") or {}).get("update") if isinstance(doc.get("device"), dict) else None
    )
    if isinstance(update, dict) and update.get("state") not in UPDATE_STATES:
        out.append(f"common/device/update: state {update.get('state')!r} is not a known word")
    units = {u.get("addr"): u for u in doc.get("units") or [] if isinstance(u, dict)}
    zones = {z.get("id"): z for z in doc.get("zones") or [] if isinstance(z, dict)}
    for addr, unit in units.items():
        where = f"common/units/{addr}"
        if unit.get("cls") == "I" and isinstance(unit.get("constraints"), list):
            out += check_constraints(unit["constraints"], where)
        zid = unit.get("zone_id")
        if zid is not None and zid not in zones:
            out.append(f"{where}: zone_id {zid!r} names no zone")
        if unit.get("cls") == "O" and zid is not None:
            out.append(f"{where}: an outdoor unit has zone_id {zid!r}")
    for zid, zone in zones.items():
        where = f"common/zones/{zid}"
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


def check_txt(txt: dict[str, str], common: Any, probed_mode: str | None) -> list[str]:
    """The TXT record (section 4.1) against what the host serves."""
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


def check_obs_value(msg: JSON, unit: JSON | None) -> list[str]:
    key, value = msg.get("key"), msg.get("value")
    where = f"stream obs unit {msg.get('unit')} {key}"
    if not isinstance(value, str):
        return []
    if key in NUMERIC_KEYS and not NUMBER.match(value):
        return [f"{where}: value {value!r} is not decimal text"]
    if key in ONOFF_KEYS and value.lower() not in ("on", "off"):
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
            out += check_obs_value(msg, unit)
        if t == "cond":
            subject = msg.get("subject")
            unit_def = msg.get("def") in ("unit_unreachable", "unit_fault_recorded")
            if unit_def and subject not in equipment:
                out.append(
                    f"stream cond {msg.get('def')}: subject {subject} is no unit's "
                    "equipment_id (section 11.1)"
                )
            if msg.get("def") == "bus_down" and subject != 0:
                out.append(f"stream cond bus_down: subject {subject}, expected 0")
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


def check_outcome(msg: JSON, request_id: str, kind: str, value: str) -> list[str]:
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
