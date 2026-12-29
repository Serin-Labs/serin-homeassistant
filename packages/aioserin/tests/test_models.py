"""Models and parsers, against the fixtures' wire documents and hand-made
documents."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from aioserin import (
    BoundaryMessage,
    CommandResult,
    CommonDocument,
    CondMessage,
    Constraint,
    Constraints,
    DeviceMessage,
    Kind,
    LiveState,
    NotSentCategory,
    ObsMessage,
    Outcome,
    OutcomeMessage,
    Range,
    Reach,
    SeenMessage,
    SerinCommandError,
    SerinCommandNotSentError,
    SerinCommandUnconfirmedError,
    SerinProtocolError,
    SetpointBandConstraint,
    SetpointConstraint,
    UnitClass,
    UnitMessage,
    UnknownMessage,
    UpdateState,
    ZoneMessage,
    decimal_text,
    make_request_id,
    not_sent_category,
    parse_decimal,
    parse_message,
    problem_slug,
    raise_for_outcome,
    token_name_for,
)
from aioserin.models import on_grid

WIRE = Path(__file__).resolve().parents[3] / "fixtures" / "wire"


def wire_common(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((WIRE / name / "common.json").read_text())
    return doc


def wire_replay(name: str) -> list[dict[str, Any]]:
    lines = (WIRE / name / "replay.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


# ----- the static read ----------------------------------------------------------


def test_hub_document() -> None:
    doc = CommonDocument.parse(wire_common("hub"))
    assert doc.version == 1
    assert doc.device.device_id == "02c0ffee0001"
    assert doc.device.update.state is UpdateState.AVAILABLE
    assert doc.device.update.available_version == "1.5.0"
    assert len(doc.units) == 20
    assert len(doc.zones) == 12
    unit = doc.units[1]
    assert unit.is_indoor
    assert unit.is_classified
    assert not unit.is_outdoor
    assert unit.model is None  # S8: the hub sends no model
    outdoor = doc.units[51]
    assert outdoor.is_outdoor
    assert outdoor.zone_id is None
    assert len(outdoor.constraints) == 0
    zone = doc.zones["z1"]
    assert zone.member_addrs == (1, 2, 3)
    assert zone.lead == 1
    assert "filter_reset" not in zone.constraints  # R3
    seven = doc.unit(7)
    assert seven is not None
    assert seven.equipment_id == 107
    assert doc.zone("z99") is None
    assert doc.unit_for_subject(7) is doc.units[7]  # S28
    assert doc.unit_for_subject(0) is None


def test_issue_subjects_follow_equipment() -> None:
    wire = wire_common("hub")
    wire["units"][0]["equipment_id"] = 256
    common = CommonDocument.parse(wire)
    assert common.unit_for_subject(7) is common.units[7]  # v1 address-only producer
    assert common.unit_for_subject(256) is common.units[1]  # older M-NET equipment subject
    assert common.unit_for_subject(1, "equipment_id") is None  # departed
    assert common.unit_for_subject(0, "equipment_id") is None
    assert common.unit_for_subject(1, "unknown") is None
    state = LiveState()
    definition = "unit_fault_recorded"
    row = {
        "t": "cond",
        "n": 1,
        "def": definition,
        "state": "present",
        "subject": 1,
        "subject_kind": "equipment_id",
        "occurrence_id": 42,
        "fault_code": "1102",
    }
    state.apply(parse_message(row))
    assert state.unit_issue(common, definition, 1) is None
    assert state.unit_issue(common, definition, 99) is None
    state.apply(
        parse_message({**row, "n": 2, "subject": 256, "occurrence_id": 43, "fault_code": "6607"})
    )
    issue = state.unit_issue(common, definition, 1)
    assert issue is not None
    assert issue.fault_code == "6607"
    assert issue.subject == 256
    assert issue.subject_kind == "equipment_id"
    assert state.issue(definition, 1) is not issue

    # Reassign both addresses without changing either original subject.
    wire["units"][0]["equipment_id"] = 257
    wire["units"][1]["equipment_id"] = 256
    moved = CommonDocument.parse(wire)
    assert state.unit_issue(moved, definition, 1) is None
    assert state.unit_issue(moved, definition, 2) is issue
    wire["units"][1]["equipment_id"] = 1
    collision = CommonDocument.parse(wire)
    assert collision.unit_for_subject(1) is None
    assert collision.unit_for_subject(1, "addr") is collision.units[1]
    assert collision.unit_for_subject(1, "equipment_id") is collision.units[2]
    wire["units"][0]["equipment_id"] = 1
    duplicate = CommonDocument.parse(wire)
    assert duplicate.unit_for_subject(1, "equipment_id") is None


def test_constraints_of_a_unit() -> None:
    doc = CommonDocument.parse(wire_common("hub"))
    constraints = doc.units[1].constraints
    assert repr(constraints).startswith("Constraints(")
    assert next(iter(constraints)) == "power"
    setpoint = constraints.setpoint
    assert isinstance(setpoint, SetpointConstraint)
    assert setpoint.step == 0.5
    heat = setpoint.range_for("heat")
    assert heat == Range(17.0, 28.0)
    assert setpoint.range_for("AUTO_HEAT") == setpoint.ranges["auto"]
    assert setpoint.range_for("fan") is None  # R6
    assert setpoint.range_for(None) is None
    assert setpoint.range_for("unk_07") is None
    assert constraints["fan"].options == ("low", "mid_low", "mid_high", "high", "auto")
    assert constraints.offered("filter_reset") is not None
    assert constraints.setpoint_band is None
    assert constraints["setpoint"].options == ()


def test_single_document_and_band() -> None:
    doc = CommonDocument.parse(wire_common("single"))
    unit = doc.units[1]
    assert unit.model == "WU-25"
    band = doc.zones["z1"].constraints.setpoint_band
    assert isinstance(band, SetpointBandConstraint)
    assert band.heat == Range(10.0, 28.0)
    assert band.cool == Range(18.0, 31.0)
    assert band.step == 0.5
    assert doc.zones["z1"].constraints["fan"].options[0] == "quiet"


def test_options_drop_unknown_words_and_unavailable_kinds() -> None:
    element = Constraint.parse(
        {"kind": "fan", "available": True, "basis": "x", "enum": ["low", "turbo", "high"]}
    )
    assert element.options == ("low", "high")
    off = Constraint.parse({"kind": "fan", "available": False, "basis": "x", "enum": None})
    assert off.options == ()
    other = Constraint.parse({"kind": "ionizer", "available": True, "basis": "x", "enum": ["on"]})
    assert other.options == ()
    assert Constraints([element]).offered("fan") is element
    assert Constraints([off]).offered("fan") is None


def test_range_membership() -> None:
    rng = Range(17.0, 28.0)
    assert Decimal("17.0") in rng
    assert 28 in rng
    assert 22.5 in rng
    assert Decimal("16.5") not in rng
    assert "20" not in rng
    assert True not in rng


def test_null_ranges_and_unknown_class() -> None:
    raw = wire_common("hub")
    unit = raw["units"][0]
    for element in unit["constraints"]:
        if element["kind"] == "setpoint":
            element["ranges"]["heat"] = None
    unit["cls"] = "X"
    unit["model"] = ""
    doc = CommonDocument.parse(raw)
    parsed = doc.units[1]
    assert parsed.cls is UnitClass.UNCLASSIFIED
    assert not parsed.is_classified
    assert parsed.model is None
    assert parsed.constraints.setpoint is not None
    assert parsed.constraints.setpoint.range_for("heat") is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("device"),
        lambda d: d["common"].pop("crev"),
        lambda d: d.update(common=[]),
        lambda d: d["device"].update(fw_version=3),
        lambda d: d["device"]["update"].pop("state"),
        lambda d: d["units"][0].pop("constraints"),
        lambda d: d["units"][0].update(constraints={}),
        lambda d: d["units"][0].update(addr=True),
        lambda d: d["units"][0]["constraints"][0].update(enum=[1]),
        lambda d: d["units"][0]["constraints"][2].update(ranges={"heat": {"min": 1}}),
        lambda d: d["units"][0]["constraints"][2].update(ranges={"heat": 5}),
        lambda d: d["zones"][0]["members"].append(7),
        lambda d: d.update(units=[3]),
    ],
)
def test_missing_or_mistyped_members_raise(mutate: Any) -> None:
    raw = copy.deepcopy(wire_common("hub"))
    mutate(raw)
    with pytest.raises(SerinProtocolError):
        CommonDocument.parse(raw)


def test_unknown_members_are_ignored() -> None:
    raw = wire_common("single")
    raw["future"] = {"x": 1}
    raw["units"][0]["future"] = 1
    raw["units"][0]["constraints"].append({"kind": "x", "available": True, "basis": "", "enum": []})
    doc = CommonDocument.parse(raw)
    assert "x" in doc.units[1].constraints
    assert doc.raw["future"] == {"x": 1}


# ----- stream messages ----------------------------------------------------------


@pytest.mark.parametrize("fixture", ["hub", "single"])
def test_replay_parses_and_builds_state(fixture: str) -> None:
    state = LiveState()
    messages = [parse_message(m, received=1.0) for m in wire_replay(fixture)]
    for message in messages:
        state.apply(message)
    assert isinstance(messages[0], DeviceMessage)
    end = messages[-1]
    assert isinstance(end, BoundaryMessage)
    assert end.replay_end
    assert end.received == 1.0
    common = CommonDocument.parse(wire_common(fixture))
    assert set(state.units) == set(common.units)
    assert set(state.zones) == set(common.zones)
    assert state.device is not None


def test_hub_state_helpers() -> None:
    state = LiveState()
    for message in wire_replay("hub"):
        state.apply(parse_message(message))
    assert state.unit_reach(5) is Reach.UNREACHABLE
    assert not state.unit_available(5)
    assert state.unit_available(1)
    assert state.unit_reach(200) is Reach.UNKNOWN
    assert state.zone_shown("z5") == 0
    assert state.zone_reading("z5", "mode") is None
    assert state.zone_mode("z5") == "heat"  # the lead's while none is reachable
    assert state.zone_mode("z99") is None
    assert state.zone_shown("z99") == 0
    assert state.zone_mode("z10") == "auto_heat"
    state.apply(replace(state.zones["z1"], shown=2))
    del state.readings[2]["mode"]
    assert state.zone_mode("z1") is None  # a missing reading never borrows the lead's mode
    intake = state.zone_reading("z1", "intake_temp")
    assert intake is not None
    assert intake.number is not None
    assert intake.known
    sign = state.reading(4, "filter_sign")
    assert sign is not None
    assert sign.is_on is True
    assert sign.is_current
    fault = state.issue("unit_fault_recorded", 7)
    assert fault is not None
    assert fault.fault_code == "1500"
    assert fault.present
    assert state.issue("unit_fault_recorded", 14) is not None
    assert state.issue("unit_fault_recorded", 14).fault_code is None  # type: ignore[union-attr]
    assert not state.issue_present("unit_unreachable", 2)  # cleared
    assert state.issue_present("unit_unreachable", 5)
    assert {(i.def_, i.subject) for i in state.present_issues} >= {("unit_unreachable", 5)}
    assert not state.bus_down
    assert state.reading(1, "liquid_pipe_temp") is not None
    assert not state.reading(1, "liquid_pipe_temp").known  # type: ignore[union-attr]


def obs(**kw: Any) -> ObsMessage:
    doc = {
        "t": "obs",
        "n": 1,
        "unit": 1,
        "equipment_id": 1,
        "key": "power",
        "value": "ON",
        "age_us": None,
        "freshness": "current",
        "validity": "valid",
        "status": "ok",
    }
    doc.update(kw)
    message = parse_message(doc)
    assert isinstance(message, ObsMessage)
    return message


def test_optional_observation_sequence() -> None:
    assert obs().seq is None
    assert obs(seq=0).seq == 0
    for value in (-1, 1 << 64, True, "23", None):
        assert obs(seq=value).seq is None


def test_observation_order_and_identity() -> None:
    state = LiveState()
    state.apply(obs(seq=5, value="off"))
    state.apply(obs(seq=4, value="on"))
    assert state.readings[1]["power"].is_on is False
    state.apply(obs(seq=5, value="off", freshness="stale"))
    assert not state.readings[1]["power"].is_current
    # Stale raw values remain inspectable.
    assert state.readings[1]["power"].is_on is False
    state.apply(obs(seq=(1 << 32) | 1, key="mode", value="heat"))
    assert state.reading(1, "power") is None
    unit = parse_message(next(m for m in wire_replay("hub") if m.get("addr") == 1))
    assert isinstance(unit, UnitMessage)
    state.apply(unit)
    state.apply(replace(unit, equipment_id=256))
    assert state.reading(1, "mode") is None
    state.apply(obs(seq=(1 << 32) | 2, key="mode", value="cool"))
    assert state.reading(1, "mode") is None


def test_reading_words_and_numbers() -> None:
    assert obs().is_on is True  # S13: any case
    assert obs(value="off").is_on is False
    assert obs(value="test").is_on is None
    assert obs(value="22.5").number == Decimal("22.5")
    assert obs(value="1e3").number is None
    assert obs(value="AUTO_HEAT").word == "auto_heat"
    bad = obs(validity="invalid", value="22.5")
    assert bad.number is None
    assert bad.is_on is None
    assert bad.word is None
    odd = obs(freshness="frozen", validity="odd", status="weird")
    assert odd.freshness.value == "unknown"
    assert odd.validity.value == "unknown"
    assert odd.status.value == "unknown"
    assert not odd.is_current


def test_message_kinds() -> None:
    unit = parse_message(
        {"t": "unit", "n": 2, "addr": 51, "equipment_id": 51, "cls": "O", "reach": "x", "crev": 3}
    )
    assert isinstance(unit, UnitMessage)
    assert unit.climate_action is None
    assert unit.reach is Reach.UNKNOWN
    assert not unit.reachable
    cond = parse_message(
        {"t": "cond", "n": 3, "def": "bus_down", "subject": 0, "state": "present",
         "occurrence_id": 1}
    )  # fmt: skip
    assert isinstance(cond, CondMessage)
    assert cond.fault_code is None
    seen = parse_message({"t": "seen", "n": 4, "seen_seq": 9})
    assert isinstance(seen, SeenMessage)
    other = parse_message({"t": "transition", "n": 5, "x": 1})
    assert isinstance(other, UnknownMessage)
    state = LiveState()
    assert state.apply(seen)
    assert state.seen_seq == 9
    assert state.apply(cond)
    assert state.bus_down
    for definition in ("bus_down", "bus_degraded", "group_map_changed"):
        present = replace(cond, def_=definition)
        assert state.apply(present)
        assert not state.apply(replace(present, state="cleared", subject=3))
        assert not state.apply(replace(present, state="cleared", subject_kind="addr"))
        assert state.issue(definition, 0) is present
    assert not state.apply(other)
    zone = parse_message(
        {"t": "zone", "n": 6, "id": "z1", "name": "", "lead": 1, "shown": 1, "members": [1],
         "member_equipment": [1], "crev": 1}
    )  # fmt: skip
    assert isinstance(zone, ZoneMessage)
    band = parse_message(
        {"t": "command", "n": 7, "request_id": "r", "zone_id": "z1", "kind": "setpoint_band",
         "value": {"heat": "20.0", "cool": "24.0"}, "outcome": "confirmed", "ns_reason": "none",
         "confirmed": 1, "targeted": 1, "ctr": 4}
    )  # fmt: skip
    assert isinstance(band, OutcomeMessage)
    assert band.value == {"heat": "20.0", "cool": "24.0"}
    unit_cmd = parse_message(
        {"t": "refused", "n": 8, "request_id": "r", "unit": 4, "kind": "filter_reset",
         "value": "confirmed", "outcome": "not_sent", "ns_reason": "unsupported"}
    )  # fmt: skip
    assert isinstance(unit_cmd, OutcomeMessage)
    assert unit_cmd.unit == 4
    assert unit_cmd.zone_id is None
    assert unit_cmd.confirmed is None


@pytest.mark.parametrize(
    "doc",
    [
        [],
        {"n": 1},
        {"t": "obs"},
        {"t": "obs", "n": "1"},
        {"t": "boundary", "n": 1, "phase": "heartbeat", "adm": "x", "adm_ms": "1", "bus": "up",
         "crev": 1},
        {"t": "unit", "n": 1, "addr": 1, "equipment_id": 1, "cls": "I", "reach": "reachable",
         "crev": 1},
        {"t": "zone", "n": 1, "id": "z1", "name": "", "lead": 1, "shown": 1, "members": ["1"],
         "member_equipment": [], "crev": 1},
        {"t": "command", "n": 1, "request_id": "r", "kind": "x", "value": {"heat": 20},
         "outcome": "confirmed", "ns_reason": "none"},
        {"t": "command", "n": 1, "request_id": "r", "kind": "x", "value": 3,
         "outcome": "confirmed", "ns_reason": "none"},
    ],
)  # fmt: skip
def test_malformed_messages_raise(doc: Any) -> None:
    with pytest.raises(SerinProtocolError):
        parse_message(doc)


# ----- numbers, ids, slugs --------------------------------------------------------


@pytest.mark.parametrize(
    ("number", "text"),
    [
        (22.5, "22.5"),
        (20, "20.0"),
        (Decimal("20.00"), "20.0"),
        ("-3.00", "-3.0"),
        (-0.0, "0.0"),
        (Decimal("1E+1"), "10.0"),
        (0.1 + 0.2, "0.30000000000000004"),
    ],
)
def test_decimal_text(number: Any, text: str) -> None:
    assert decimal_text(number) == text
    assert parse_decimal(text) is not None


@pytest.mark.parametrize("bad", ["abc", float("nan"), float("inf")])
def test_decimal_text_refuses(bad: Any) -> None:
    with pytest.raises(ValueError, match="number"):
        decimal_text(bad)


def test_grid() -> None:
    assert on_grid(Decimal("22.5"), 0.5)
    assert not on_grid(Decimal("22.25"), 0.5)
    assert on_grid(Decimal("22"), 1.0)
    assert not on_grid(Decimal("22.5"), 1.0)
    assert not on_grid(Decimal("22.3"), 0)
    assert not on_grid(Decimal("22.0"), 0.25)


@pytest.mark.parametrize(
    ("problem_type", "slug"),
    [
        ("tag:serin-labs.com,2026:serin:command-busy", "command-busy"),
        ("tag:serin-mock.invalid,2026:serin:command-busy", "command-busy"),
        ("https://iana.org/assignments/http-problem-types#temporary-reduced-capacity",
         "temporary-reduced-capacity"),
        ("about:blank", None),
        ("", None),
        (None, None),
        ("plain", "plain"),
        ("x:", None),
    ],
)  # fmt: skip
def test_problem_slug(problem_type: Any, slug: str | None) -> None:
    assert problem_slug(problem_type) == slug


def test_request_ids_and_token_names() -> None:
    rid = make_request_id("5c1d2e3f4a5b6c7d-0000002a-")
    assert len(rid) == 16 + 1 + 8 + 1 + 16
    with pytest.raises(SerinProtocolError):
        make_request_id("5c1d-")
    assert token_name_for("0F1E2D3C-4b5a-6978") == "ha-0f1e2d3c"
    assert token_name_for("abcdef0123456789", prefix="x") == "x-abcdef01"
    with pytest.raises(ValueError, match="hex"):
        token_name_for("xyz")
    with pytest.raises(ValueError, match="token name"):
        token_name_for("abcdef0123", prefix="bad prefix")


# ----- outcomes -----------------------------------------------------------------


def result(outcome: str, reason: str = "none") -> CommandResult:
    return CommandResult.from_document(
        {"request_id": "r", "outcome": outcome, "ns_reason": reason},
        source="post",
        kind="power",
        value="on",
        zone_id="z1",
    )


def test_outcome_categories_and_raising() -> None:
    assert not_sent_category("bad_arg") is NotSentCategory.INVALID
    assert not_sent_category("listen_only") is NotSentCategory.CONTROLLER
    assert not_sent_category("throttled") is NotSentCategory.RETRY
    assert not_sent_category("something_new") is NotSentCategory.RETRY  # S27
    ok = result("confirmed")
    assert ok.ok
    assert ok.category is None
    assert raise_for_outcome(ok) is ok
    assert ok.kind == "power"
    assert ok.value == "on"
    assert ok.zone_id == "z1"
    with pytest.raises(SerinCommandUnconfirmedError):
        raise_for_outcome(result("unconfirmed"))
    with pytest.raises(SerinCommandNotSentError) as err:
        raise_for_outcome(result("not_sent", "outside_limit"))
    assert err.value.category is NotSentCategory.INVALID
    assert err.value.result is not None
    assert err.value.result.ns_reason == "outside_limit"
    odd = result("maybe")
    assert odd.outcome is Outcome.UNKNOWN
    with pytest.raises(SerinCommandError):
        raise_for_outcome(odd)
    with pytest.raises(SerinProtocolError):
        CommandResult.from_document([], source="post", kind=Kind.POWER, value="on")


def test_declared_controller_issues() -> None:
    doc = wire_common("hub")
    assert CommonDocument.parse(doc).controller_issue_defs == {"bus_down"}
    doc["controller_issue_defs"] = [
        "bus_down",
        "bus_degraded",
        "state_persist_failed",
        "group_map_changed",
        "ctl_addr_occupied",
        "unit_unreachable",
        "future_issue",
        "bus_down",
    ]
    assert CommonDocument.parse(doc).controller_issue_defs == {
        "bus_down",
        "bus_degraded",
        "state_persist_failed",
        "group_map_changed",
        "ctl_addr_occupied",
    }
    for malformed in ("bus_degraded", [True, {}], None, []):
        doc["controller_issue_defs"] = malformed
        assert CommonDocument.parse(doc).controller_issue_defs == {"bus_down"}


def test_fan_stage_count_is_optional_and_does_not_set_options() -> None:
    raw: dict[str, Any] = {"kind": "fan", "available": True, "basis": "test", "enum": ["high"]}
    assert Constraint.parse(raw).stage_count is None
    for count in (3, 4):
        fan = Constraint.parse(dict(raw, stage_count=count))
        assert fan.stage_count == count
        assert fan.options == ("high",)
    for missing in (None, True, 3.5, "3", 0, -1):
        assert Constraint.parse(dict(raw, stage_count=missing)).stage_count is None
    assert Constraint.parse(dict(raw, kind="vane", stage_count=3)).stage_count is None
