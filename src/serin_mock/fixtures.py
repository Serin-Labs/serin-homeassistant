"""Loading a fixture file (fixtures/README.md describes the format)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

JSON = dict[str, Any]

# The repository's fixtures, next to src/ in a checkout.
FIXTURES_DIR = Path(__file__).resolve().parents[2] / "fixtures"
SHAPES = ("hub", "single")


class FixtureError(ValueError):
    """A fixture file that does not follow fixtures/README.md."""


def fixture_path(name_or_path: str | Path) -> Path:
    """`hub`, `single`, or a path to a fixture file."""
    if isinstance(name_or_path, str) and name_or_path in SHAPES:
        return FIXTURES_DIR / f"{name_or_path}.json"
    return Path(name_or_path)


def load_fixture(name_or_path: str | Path) -> JSON:
    """Read a fixture and expand its constraint sets into each unit and zone."""
    path = fixture_path(name_or_path)
    raw: JSON = json.loads(path.read_text(encoding="utf-8"))
    return expand(raw)


def expand(raw: JSON) -> JSON:
    data = copy.deepcopy(raw)
    sets: dict[str, list[JSON]] = data.pop("constraint_sets", {})

    def resolve(ref: Any, where: str) -> list[JSON]:
        if isinstance(ref, list):
            return copy.deepcopy(ref)
        if isinstance(ref, str) and ref in sets:
            return copy.deepcopy(sets[ref])
        raise FixtureError(f"{where}: unknown constraint set {ref!r}")

    if data.get("auth") not in ("token", "none"):
        raise FixtureError("auth must be 'token' or 'none'")
    if data["auth"] == "none" and data.get("password") is not None:
        raise FixtureError("a controller in mode none has no password")

    units: list[JSON] = data["units"]
    seen: set[int] = set()
    for unit in units:
        addr = unit["addr"]
        if addr in seen:
            raise FixtureError(f"unit {addr} listed twice")
        seen.add(addr)
        unit.setdefault("equipment_id", addr)
        unit.setdefault("reach", "reachable")
        unit.setdefault("name", None)
        unit["constraints"] = resolve(unit.get("constraints", []), f"unit {addr}")

    for zone in data["zones"]:
        members = sorted(
            u["addr"] for u in units if u.get("zone_id") == zone["id"] and u["cls"] == "I"
        )
        if not members:
            raise FixtureError(f"zone {zone['id']} has no indoor unit")
        if len(members) > 16:
            raise FixtureError(f"zone {zone['id']} has more than 16 members")
        zone["members"] = members
        zone["lead"] = members[0]
        if "constraints" in zone:
            zone["constraints"] = resolve(zone["constraints"], f"zone {zone['id']}")
        else:
            # None: the zone shows the constraints of the unit it shows (S32).
            zone["constraints"] = None
    described: list[str] = [d["key"] for d in data.get("readings", [])]
    if len(set(described)) != len(described):
        raise FixtureError("a key is described twice")
    for unit in units:
        keys = [r["key"] for r in unit.get("readings", [])]
        if len(set(keys)) != len(keys):
            raise FixtureError(f"unit {unit['addr']} lists a key twice")
        if missing := set(keys) - set(described):
            # 7.7: every key on a unit is described at the top.
            raise FixtureError(f"unit {unit['addr']} lists undescribed keys {sorted(missing)}")
    addrs = {u["addr"] for u in units}
    definitions = data.get("controller_issue_defs", ["bus_down"])
    if (
        not isinstance(definitions, list)
        or not all(isinstance(d, str) and d for d in definitions)
        or "bus_down" not in definitions
        or len(set(definitions)) != len(definitions)
        or {"unit_unreachable", "unit_fault_recorded"}.intersection(definitions)
    ):
        raise FixtureError("invalid controller_issue_defs")
    for issue in data.get("issues", []):
        if issue["def"] in definitions:
            if issue["subject"] != 0 or "subject_kind" in issue:
                raise FixtureError("controller issues require subject zero without subject_kind")
            continue
        if issue.get("subject_kind") == "equipment_id":
            continue  # A recorded fault may still name departed equipment (S28).
        if issue["subject"] not in addrs:
            raise FixtureError(f"issue {issue['def']} names subject {issue['subject']}, no addr")
    for unit in units:
        zid = unit.get("zone_id")
        if zid is not None and zid not in {z["id"] for z in data["zones"]}:
            raise FixtureError(f"unit {unit['addr']} names unknown zone {zid}")
    return data
