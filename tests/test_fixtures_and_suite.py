"""The fixtures, their wire documents, the checks' own correctness, and a
run of the conformance suite against the mock."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from serin_conformance.checks import (
    check_capture,
    check_common,
    check_device,
    check_n,
    check_replay_order,
    check_txt,
)
from serin_mock import FIXTURES_DIR, RunningMock, load_fixture
from serin_mock.__main__ import dump

WIRE = FIXTURES_DIR / "wire"
SHAPES = ("hub", "single")


def wire(shape: str) -> tuple[dict[str, object], list[dict[str, object]], dict[str, str]]:
    folder = WIRE / shape
    common = json.loads((folder / "common.json").read_text(encoding="utf-8"))
    lines = (folder / "replay.jsonl").read_text(encoding="utf-8").splitlines()
    txt = json.loads((folder / "txt.json").read_text(encoding="utf-8"))
    return common, [json.loads(line) for line in lines], txt


def test_wire_documents_are_up_to_date(tmp_path: Path) -> None:
    dump(tmp_path)
    for shape in SHAPES:
        for name in ("common.json", "replay.jsonl", "txt.json"):
            fresh = (tmp_path / shape / name).read_text(encoding="utf-8")
            committed = (WIRE / shape / name).read_text(encoding="utf-8")
            assert fresh == committed, f"run: python -m serin_mock dump  ({shape}/{name})"


@pytest.mark.parametrize("shape", SHAPES)
def test_wire_documents_conform(shape: str) -> None:
    common, replay, txt = wire(shape)
    assert check_common(common) == []
    # The committed replay ends at replay_end: no heartbeat finding is wanted.
    findings = check_capture(replay, len(replay) - 1, common)
    assert [f for f in findings if "heartbeat" not in f] == []
    assert check_txt(txt, common, txt["auth"]) == []


def test_hub_fixture_has_what_the_brief_asks_for() -> None:
    hub = load_fixture("hub")
    zones = {z["id"]: z["members"] for z in hub["zones"]}
    units = {u["addr"]: u for u in hub["units"]}
    assert any(len(m) == 1 for m in zones.values())
    assert any(len(m) == 3 for m in zones.values())
    assert sum(1 for u in units.values() if u["cls"] == "O") == 2
    assert len(units) == 20
    assert any(u["reach"] == "unreachable" for u in units.values())
    assert any(u["obs"].get("filter_sign", "").lower() == "on" for u in units.values())
    assert any(i["def"] == "unit_fault_recorded" for i in hub["issues"])
    cooling_only = [
        u for u in units.values()
        for c in u["constraints"]
        if c["kind"] == "mode" and c["enum"] == ["cool", "dry", "fan"]
    ]  # fmt: skip
    assert cooling_only


def test_hub_fixture_describes_readings() -> None:
    """7.7: polled and not, an unknown quantity word, every kind, and a unit
    with none."""
    hub = load_fixture("hub")
    described = {d["key"]: d for d in hub["readings"]}
    units = {u["addr"]: u for u in hub["units"]}
    assert {d["kind"] for d in described.values()} == {"number", "onoff", "enum", "text"}
    quantities = {d["quantity"] for d in described.values()}
    assert "duty_cycle" in quantities  # a word a client does not know
    polled = {r["polled"] for u in units.values() for r in u.get("readings", [])}
    assert polled == {True, False}
    assert "readings" not in units[6]
    # Named keys may be listed (rule 2): the command kinds' keys on indoor units.
    command_keys = {"power", "mode", "target_temp", "fan", "vane", "hvane"}
    assert command_keys <= set(described)
    assert command_keys <= {r["key"] for r in units[1]["readings"]}
    assert any(d["name"].isupper() for d in described.values())  # names are not always tidy
    for unit in units.values():
        assert {r["key"] for r in unit.get("readings", [])} <= set(described)


def test_unit_model_is_optional() -> None:
    """The hub's firmware has no model names; the one-unit fixture has one."""
    hub, _, _ = wire("hub")
    single, _, _ = wire("single")
    hub_units, single_units = hub["units"], single["units"]
    assert isinstance(hub_units, list)
    assert isinstance(single_units, list)
    assert all("model" not in u for u in hub_units)
    assert single_units[0]["model"] == "WU-25"


def test_single_fixture_is_a_cn105_shape() -> None:
    single = load_fixture("single")
    assert single["auth"] == "none"
    [unit] = single["units"]
    assert (unit["addr"], unit["zone_id"]) == (1, "z1")
    kinds = {c["kind"]: c for c in unit["constraints"]}
    assert "setpoint_band" in kinds
    assert "setpoint_heat" not in kinds
    assert kinds["fan"]["enum"] == ["quiet", "low", "mid_low", "mid_high", "high", "auto"]
    assert kinds["hvane"]["enum"][:5] == ["far_left", "left", "center", "right", "far_right"]
    assert {"ambient_temp", "compressor_hz"} <= set(unit["obs"])


def test_fixtures_carry_no_real_identifiers() -> None:
    """Invented MACs use the locally administered prefix 02; no IP addresses."""
    for path in FIXTURES_DIR.rglob("*.json*"):
        text = path.read_text(encoding="utf-8")
        for device_id in re.findall(r'"(?:device_id|id)": ?"([0-9a-f]{12})"', text):
            assert device_id.startswith("02"), (path, device_id)
        assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text), path


# ----- the checks find what they should ---------------------------------------


def test_checks_list_every_missing_member() -> None:
    common, _, _ = wire("hub")
    broken = copy.deepcopy(common)
    device = broken["device"]
    assert isinstance(device, dict)
    del device["update"]
    del device["fw_version"]
    findings = check_common(broken)
    assert "common/device: lacks member 'fw_version'" in findings
    assert "common/device: lacks member 'update'" in findings


def test_checks_find_constraint_rule_breaks() -> None:
    common, _, _ = wire("single")
    broken = copy.deepcopy(common)
    zones = broken["zones"]
    assert isinstance(zones, list)
    constraints = zones[0]["constraints"]
    fan = next(c for c in constraints if c["kind"] == "fan")
    fan["enum"] = ["auto", "quiet", "1"]
    constraints[:] = [c for c in constraints if c["kind"] != "vane"]
    constraints.append({"kind": "filter_reset", "available": True, "basis": "x",
                        "enum": ["confirmed"]})  # fmt: skip
    constraints.append({"kind": "setpoint_heat", "available": True, "basis": "x", "enum": None,
                        "unit": "C", "step": 0.5, "ranges": {}})  # fmt: skip
    findings = check_common(broken)
    assert any("fan enum ['auto', 'quiet', '1'] is not in the order" in f for f in findings)
    assert any("'1' is not one of" in f for f in findings)
    assert any("lacks a 'vane' constraint" in f for f in findings)
    assert any("kind 'filter_reset' is not allowed here" in f for f in findings)
    assert any("lists 'setpoint_heat'" in f for f in findings)


def test_checks_find_what_follows_the_bus() -> None:
    """S31: the static read carries no live member and nothing that follows the mode."""
    common, _, _ = wire("hub")
    broken: Any = copy.deepcopy(common)
    unit = broken["units"][0]
    unit["reach"] = "reachable"
    unit["last_seen_ms"] = 1200
    broken["zones"][0]["shown"] = 1
    setpoint = next(c for c in unit["constraints"] if c["kind"] == "setpoint")
    setpoint["range"] = {"min": 17.0, "max": 28.0, "step": 0.5}
    del setpoint["ranges"]["dry"]
    findings = check_common(broken)
    for member in ("reach", "last_seen_ms"):
        assert f"common/units/1: carries '{member}', which follows the bus" in " ".join(findings)
    assert any("zones/z1: carries 'shown'" in f for f in findings)
    assert any("setpoint: carries 'range'" in f for f in findings)
    assert any("ranges has no key for 'dry'" in f for f in findings)
    for c in (c for z in broken["zones"] for c in z["constraints"] if c["kind"] == "setpoint"):
        c["ranges"] = dict.fromkeys(c["ranges"])  # no range known, yet available
    assert any("available is true but no mode's range is known" in f for f in check_common(broken))


def test_a_draft_is_reported_plainly() -> None:
    """7.1: common.version 0 is a draft, said once instead of member by member."""
    draft = {"common": {"version": 0, "crev": 1}, "units": [{"addr": 1}]}
    assert check_common(draft) == [
        "common: the host serves a draft (common.version 0), not version 1; "
        "its members were not checked"
    ]


def test_checks_find_order_gap_and_subject_errors() -> None:
    common, replay, _ = wire("hub")
    assert check_replay_order(["zone", "device", "unit", "seen", "boundary"])
    gapped = [dict(m) for m in replay]
    gapped[5]["n"] = 99
    assert check_n(gapped)
    wrong_subject = [dict(m) for m in replay]
    for m in wrong_subject:
        if m.get("def") == "unit_fault_recorded":
            m["subject"] = 107  # the equipment identity, not the address 7 (S28)
    findings = check_capture(wrong_subject, len(replay) - 1, common)
    assert any("subject 107 is no unit's addr (it is an equipment_id)" in f for f in findings)


def test_typed_issue_subjects() -> None:
    common, replay, _ = wire("hub")
    end = len(replay) - 1
    replay.append({**replay[end], "n": len(replay) + 1, "phase": "heartbeat"})
    fault = next(m for m in replay if m.get("def") == "unit_fault_recorded")
    fault["subject_kind"] = "addr"
    assert check_capture(replay, end, common) == []
    fault["subject"] = 256
    assert check_capture(replay, end, common)
    fault["subject_kind"] = "equipment_id"
    assert check_capture(replay, end, common) == []  # even if departed
    fault["subject"] = 0
    assert check_capture(replay, end, common)
    fault["subject"] = 7
    fault["subject_kind"] = "other"
    assert check_capture(replay, end, common)


def test_fw_version_may_be_null_but_identity_may_not() -> None:
    """7.2: fw_version is null when the firmware cannot name it; device_id and
    name are never null."""
    common, replay, _ = wire("single")
    doc: Any = copy.deepcopy(common)
    doc["device"]["fw_version"] = None
    assert check_common(doc) == []
    device_msg = next(dict(m) for m in replay if m.get("t") == "device")
    device_msg["fw_version"] = None
    assert not any("fw_version" in f for f in check_capture([device_msg], 0, common))
    doc["device"]["device_id"] = None
    doc["name"] = None
    findings = check_common(doc)
    assert any(f.startswith("common/device/device_id:") for f in findings)
    assert any(f.startswith("common/name:") for f in findings)


def test_health_is_optional_member_by_member() -> None:
    """6.1: the hub's fixture carries every member; a document with none, or
    with members this text does not name, conforms; a member of the wrong
    type or an unknown word is a finding."""
    health = load_fixture("hub")["health"]
    assert set(health) == {"uptime_s", "reset_reason", "wifi"}
    assert "health" not in load_fixture("single")
    assert check_device(health) == []
    assert check_device({}) == []
    assert check_device({"wifi": {"rssi_dbm": None, "channel": 6}, "chip": {"cores": 2}}) == []
    findings = check_device(
        {"uptime_s": "86400", "reset_reason": "tired", "wifi": {"rssi_dbm": -58.5}}
    )
    assert len(findings) == 3
    assert any(f.startswith("device/uptime_s:") for f in findings)
    assert any(f.startswith("device/wifi/rssi_dbm:") for f in findings)
    assert "device: reset_reason 'tired' is not a known word (6.1)" in findings
    assert check_device({"uptime_s": -1}) != []
    assert check_device({"wifi": {"rssi_dbm": 12}}) != []
    assert check_device([]) != []


def test_a_serin_host_without_common_is_named_plainly() -> None:
    """4.1: vendor=serin and no common key: the host does not serve the Common API."""
    _, _, txt = wire("hub")
    pro = {k: v for k, v in txt.items() if k != "common"}
    assert check_txt(pro, None, None) == [
        "txt: vendor=serin with no common key: the host does not serve the Common API"
    ]


def test_a_fault_record_may_lack_its_code() -> None:
    """9.8: fault_code is absent when the controller no longer holds the evidence."""
    common, replay, _ = wire("hub")
    faults = [m for m in replay if m.get("def") == "unit_fault_recorded"]
    assert {m["subject"] for m in faults} == {7, 14}
    assert "fault_code" not in next(m for m in faults if m["subject"] == 14)
    findings = check_capture(replay, len(replay) - 1, common)
    assert [f for f in findings if "heartbeat" not in f] == []  # the replay ends at replay_end


# ----- the conformance suite against the mock --------------------------------


def test_conformance_suite_passes_on_the_mock() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "serin_conformance", "--commands", "-q"],
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
    # The one-unit fixture serves no health route (6.1): skipped in each mode.
    assert "30 passed, 2 skipped" in result.stdout


def test_conformance_suite_lists_every_finding_of_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Against a host given by --host that lacks members, the suite names them all."""
    from serin_mock.state import Controller
    from serin_mock.thread import MockThread

    common, boundary = Controller.common, Controller.msg_boundary

    def lacking_common(self: Controller) -> dict[str, object]:
        doc = common(self)
        device = doc["device"]
        assert isinstance(device, dict)
        device.pop("update")
        device.pop("fw_version")
        return doc

    def lacking_boundary(self: Controller, phase: str) -> dict[str, object]:
        msg = boundary(self, phase)
        msg.pop("adm")
        return msg

    monkeypatch.setattr(Controller, "common", lacking_common)
    monkeypatch.setattr(Controller, "msg_boundary", lacking_boundary)
    mock = MockThread("single", heartbeat_s=0.5)
    try:
        host = mock.url.removeprefix("http://")
        result = subprocess.run(
            [sys.executable, "-m", "serin_conformance", "--host", host, "--heartbeat-timeout", "5"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        mock.stop()
    assert result.returncode == 1
    summary = result.stdout.split("Common API findings", 1)[1]
    assert "common/device: lacks member 'fw_version'" in summary
    assert "common/device: lacks member 'update'" in summary
    assert "lacks member 'adm'" in summary
    assert summary.count("lacks member 'update'") == 1


def test_suite_accepts_a_skipped_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that skips every `refused` message still conforms (S23: at most once)."""
    from serin_mock.state import Controller
    from serin_mock.thread import MockThread

    publish = Controller.publish

    def without_refusals(self: Controller, message: dict[str, object]) -> None:
        if message.get("t") != "refused":
            publish(self, message)

    monkeypatch.setattr(Controller, "publish", without_refusals)
    mock = MockThread("single", heartbeat_s=0.5)
    try:
        # The unit itself no longer takes power while its zone still offers it:
        # the harmless command ends not_sent with no frame, a refusal.
        def refuse_power(m: RunningMock) -> None:
            zone = m.controller.zones["z1"]
            zone.constraints = m.controller.zone_constraints(zone)  # held as they are
            element = m.controller.units[1].constraint("power")
            assert element is not None
            element["available"] = False

        mock.call(refuse_power)
        host = mock.url.removeprefix("http://")
        result = subprocess.run(
            [sys.executable, "-m", "serin_conformance", "--host", host, "--commands",
             "--heartbeat-timeout", "5", "--outcome-wait", "2", "-k", "harmless"],
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
    finally:
        mock.stop()
    assert result.returncode == 0, result.stdout[-3000:]
    assert "1 passed" in result.stdout, result.stdout[-3000:]


def test_checks_find_described_reading_breaks() -> None:
    """7.7: a key on a unit described at the top, each key once, a known
    kind; described values of kind number and onoff. A named key, the
    command kinds' keys too, is no finding (rule 2)."""
    common, replay, _ = wire("hub")
    broken = copy.deepcopy(common)
    readings = broken["readings"]
    units = broken["units"]
    assert isinstance(readings, list)
    assert isinstance(units, list)
    readings.append(dict(readings[0]))  # intake_temp twice
    readings.append({"key": "fan", "name": "Fan", "kind": "enum", "unit": "", "quantity": "text"})
    readings.append({"key": "target_temp_heat", "name": "Heat setpoint", "kind": "number",
                     "unit": "°C", "quantity": "temperature"})  # fmt: skip
    next(d for d in readings if d["key"] == "pipe_temp")["kind"] = "gauge"
    readings.append({"key": "x", "name": "", "kind": "text", "unit": "", "quantity": "text"})
    north = next(u for u in units if u["addr"] == 51)
    north["readings"].append({"key": "undescribed", "polled": True})
    north["readings"].append({"key": "lev1", "polled": True})
    north["readings"].append({"key": "fan", "polled": "yes"})
    north["readings"].append({"key": "target_temp_heat", "polled": True})
    findings = check_common(broken)
    assert "common/readings/intake_temp: described twice (7.7: each key once)" in findings
    assert "common/readings/fan: described twice (7.7: each key once)" in findings
    assert any(f.startswith("common/readings/pipe_temp: kind 'gauge'") for f in findings)
    assert "common/readings/31/name: '' should be non-empty" in findings
    assert any("lists 'undescribed', which the top-level readings do not" in f for f in findings)
    assert "common/units/51/readings: lists 'lev1' twice (7.7: each key once)" in findings
    assert not [f for f in findings if "setting" in f or "target_temp_heat" in f]
    assert any(f.endswith("polled: 'yes' is not of type 'boolean'") for f in findings)

    values = copy.deepcopy(replay)
    for message in values:
        if message.get("t") == "obs" and message.get("unit") == 51:
            if message["key"] == "discharge_temp":
                message["value"] = "71,5"
            if message["key"] == "defrost":
                message["value"] = "maybe"
    found = check_capture(values, len(values) - 1, common)
    assert "stream obs unit 51 discharge_temp: value '71,5' is not decimal text" in found
    assert "stream obs unit 51 defrost: value 'maybe' is not on or off" in found


def test_controller_issues_and_fan_stage_count() -> None:
    from serin_mock.fixtures import FixtureError, expand
    from serin_mock.state import Controller

    fixture = json.loads((FIXTURES_DIR / "single.json").read_text(encoding="utf-8"))
    original = Controller(expand(fixture)).common()
    assert "controller_issue_defs" not in original
    for invalid in (None, ["bus_degraded"], ["bus_down"] * 2, ["bus_down", "unit_unreachable"]):
        with pytest.raises(FixtureError, match="controller_issue_defs"):
            expand(dict(fixture, controller_issue_defs=invalid))
        assert check_common(dict(original, controller_issue_defs=invalid))
    fixture["controller_issue_defs"] = ["bus_down", "bus_degraded", "future_issue"]
    fixture["issues"] = [
        {"def": "bus_degraded", "subject": 0, "occurrence_id": 2, "state": "present"}
    ]
    ctrl = Controller(expand(fixture))
    before = ctrl.common()
    assert before["controller_issue_defs"] == fixture["controller_issue_defs"]
    assert not check_common(before)
    messages = ctrl.replay()
    end = len(messages) - 1
    messages.append(ctrl.msg_boundary("heartbeat"))
    for i, msg in enumerate(messages, 1):
        msg["n"] = i
    assert not check_capture(messages, end, before)
    issue = next(m for m in messages if m.get("def") == "bus_degraded")
    issue["subject"] = 1
    assert check_capture(messages, end, before)
    issue.update(subject=0, subject_kind="addr")
    assert check_capture(messages, end, before)
    assert ctrl.clear_issue("bus_degraded", 0)
    assert ctrl.common() == before
    fixture["issues"][0]["subject"] = 1
    with pytest.raises(FixtureError, match="subject zero"):
        expand(fixture)

    fan = next(c for c in before["zones"][0]["constraints"] if c["kind"] == "fan")
    for count in (None, 3, 4):
        fan["stage_count"] = count
        assert not check_common(before)
    fan["stage_count"] = 0
    assert check_common(before)
