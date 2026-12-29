"""The mock controller's state: units, zones, readings, issues, commands and
the stream's subscribers. Everything that changes publishes the stream
messages the contract asks for (contract/common-api-v1.md section 9).

Single-threaded: every method runs on the server's event loop.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from .fixtures import JSON

COMMON_VERSION = 1
ZONE_KINDS = ("power", "mode", "setpoint", "setpoint_band", "fan", "vane", "hvane")
UNIT_KINDS = ("filter_reset",)  # the unit route's only kind (owner ruling R3)
REQUEST_ID = re.compile(r"^([0-9a-f]{16})-([0-9a-f]{8})-([0-9a-f]{16})$")
SETTING_KEYS = {"power": "power", "mode": "mode", "fan": "fan", "vane": "vane", "hvane": "hvane"}
STALE_AFTER_S = 600.0


def mode_word(value: str | None) -> str | None:
    """A `mode` reading as a constraint word: `auto_heat` and `auto_cool` are `auto`."""
    if value is None:
        return None
    value = value.lower()
    return "auto" if value in ("auto_heat", "auto_cool") else value


def is_on(value: str | None) -> bool:
    return value is not None and value.lower() == "on"


@dataclass
class Reading:
    value: str
    time: float  # monotonic seconds when the unit reported it
    seq: int


@dataclass
class Unit:
    addr: int
    equipment_id: int
    cls: str
    model: str | None
    zone_id: str | None
    name: str | None
    constraints: list[JSON]
    reach: str
    obs: dict[str, Reading]
    action_override: str | None = None
    action_overridden: bool = False
    #: Described keys with `polled` (7.7); None: the member is not sent.
    readings: list[JSON] | None = None

    def constraint(self, kind: str) -> JSON | None:
        for element in self.constraints:
            if element["kind"] == kind:
                return element
        return None

    def value(self, key: str) -> str | None:
        reading = self.obs.get(key)
        return reading.value if reading else None


@dataclass
class Zone:
    id: str
    name: str
    members: list[int]
    constraints: list[JSON] | None  # None: those of the unit the zone shows (S32)

    @property
    def lead(self) -> int:
        return self.members[0]


@dataclass
class Issue:
    def_: str
    subject: int
    state: str
    occurrence_id: int
    active_since_us: int
    fault_code: str | None = None
    cleared_at_us: int | None = None
    subject_kind: str | None = None


Value = str | dict[str, str]  # a dict only for setpoint_band, of decimal text (R8)


def band_text(number: float) -> str:
    """A setpoint as reading text (section 2)."""
    return f"{number:.1f}"


@dataclass
class CommandRecord:
    request_id: str
    zone_id: str | None  # None for a unit command (10.8)
    kind: str
    value: Value
    unit: int | None = None
    pending: bool = True
    outcome: str | None = None
    ns_reason: str = "none"
    confirmed: int = 0
    targeted: int = 0
    members: list[JSON] = field(default_factory=list)
    ms: int = 0

    def result(self, replayed: bool = False) -> JSON:
        if self.unit is not None:
            # 10.8: the unit route's outcome document, serin-multi's shape.
            return {
                "request_id": self.request_id,
                "outcome": self.outcome,
                "ns_reason": self.ns_reason,
                "rounds": 1 if self.outcome != "not_sent" else 0,
                "replayed": replayed,
                "ms": self.ms,
            }
        doc: JSON = {
            "request_id": self.request_id,
            "zone_id": self.zone_id,
            "kind": self.kind,
            "value": copy.deepcopy(self.value),
            "outcome": self.outcome,
            "ns_reason": self.ns_reason,
            "confirmed": self.confirmed,
            "targeted": self.targeted,
            "replayed": replayed,
            "ms": self.ms,
            "members": copy.deepcopy(self.members),
        }
        return doc

    def pending_doc(self) -> JSON:
        if self.unit is not None:
            return {"request_id": self.request_id, "pending": True}
        return {"request_id": self.request_id, "zone_id": self.zone_id, "pending": True}

    def same_request(self, zone_id: str | None, unit: int | None, kind: str, value: Value) -> bool:
        """A repeat of this request (S29: a band compares its two numbers)."""
        if (self.zone_id, self.unit, self.kind) != (zone_id, unit, kind):
            return False
        if isinstance(self.value, dict) and isinstance(value, dict):
            return all(float(self.value[k]) == float(value[k]) for k in ("heat", "cool"))
        return self.value == value


class Subscriber:
    """One attached stream client. The server's writer drains `queue`."""

    def __init__(self, credential: str | None) -> None:
        self.credential = credential  # token name, "session:<sid>", or None
        self.queue: asyncio.Queue[JSON | None] = asyncio.Queue()
        self.close_code: int | None = None
        self.close_reason = ""
        self.abort = False

    def send(self, message: JSON) -> None:
        self.queue.put_nowait(message)

    def close(self, code: int, reason: str) -> None:
        if self.close_code is None:
            self.close_code, self.close_reason = code, reason
        self.queue.put_nowait(None)

    def drop(self) -> None:
        """Lose the connection with no close frame (the client sees 1006)."""
        self.abort = True
        self.queue.put_nowait(None)


class Controller:
    """The mock's model of one controller."""

    def __init__(
        self,
        fixture: JSON,
        *,
        generation_s: float = 300.0,
        command_delay_s: float = 0.2,
    ) -> None:
        self.fixture = fixture
        self.auth_mode: str = fixture["auth"]
        self.dhcp_hostname: str = fixture.get("dhcp_hostname", "serin-0000")
        self.txt_extra: dict[str, str] = dict(fixture.get("txt", {}))
        self.device: JSON = copy.deepcopy(fixture["device"])
        self.name: str = fixture["name"]
        self.bus: str = fixture.get("bus", "up")
        self.controller_issue_defs: list[str] | None = copy.deepcopy(
            fixture.get("controller_issue_defs")
        )
        self.started = time.monotonic()
        self.epoch = secrets.randbelow(1 << 16) + 1
        self.boot_nonce = secrets.token_hex(8)
        self.generation = 1
        self.generation_s = generation_s
        self.generation_started = self.started
        self.command_delay_s = command_delay_s
        self.crev = 1
        self.seq = 0
        self.seen_seq = 0
        self.subscribers: list[Subscriber] = []
        self.records: dict[str, CommandRecord] = {}
        self.running: CommandRecord | None = None
        self.unconfirm_next = False
        self.drop_refused = 0
        self.outcome_ctr = 0
        self.restarting = False
        self.on_crev: list[Callable[[], None]] = []
        # 7.7: the top-level descriptions; None: the member is not sent.
        described = fixture.get("readings")
        self.descriptions: list[JSON] | None = copy.deepcopy(described) if described else None
        # 6.1: the controller's health; None: the route is not served.
        self.health: JSON | None = copy.deepcopy(fixture.get("health"))
        self.health_since = self.started
        self.health_unavailable = False
        # The clock `uptime_s` counts on with; `hold_uptime()` stops it.
        self.uptime_clock: Callable[[], float] = time.monotonic

        now = self.started
        self.units: dict[int, Unit] = {}
        for u in fixture["units"]:
            age = float(u.get("obs_age_s", 0.0))
            unit = Unit(
                addr=u["addr"],
                equipment_id=u["equipment_id"],
                cls=u["cls"],
                model=u.get("model"),
                zone_id=u.get("zone_id"),
                name=u.get("name"),
                constraints=copy.deepcopy(u["constraints"]),
                reach=u["reach"],
                obs={},
                readings=copy.deepcopy(u["readings"]) if "readings" in u else None,
            )
            for key, value in u.get("obs", {}).items():
                self.seq += 1
                unit.obs[key] = Reading(str(value), now - age, self.seq)
            if "climate_action" in u:
                unit.action_override = u["climate_action"]
                unit.action_overridden = True
            self.units[unit.addr] = unit
        self.zones: dict[str, Zone] = {
            z["id"]: Zone(z["id"], z["name"], list(z["members"]), copy.deepcopy(z["constraints"]))
            for z in fixture["zones"]
        }
        self.issues: dict[tuple[str, int], Issue] = {}
        for i in fixture.get("issues", []):
            issue = Issue(
                def_=i["def"],
                subject=i["subject"],
                state=i["state"],
                occurrence_id=i["occurrence_id"],
                active_since_us=0,
                fault_code=i.get("fault_code"),
                subject_kind=i.get("subject_kind"),
                cleared_at_us=0 if i["state"] == "cleared" else None,
            )
            self.issues[(issue.def_, issue.subject)] = issue

    # ----- clocks and admission -------------------------------------------------

    def now_us(self) -> int:
        return int((time.monotonic() - self.started) * 1_000_000)

    def adm(self) -> str:
        return f"{self.boot_nonce}-{self.generation:08x}-"

    def adm_ms(self) -> int:
        left = self.generation_started + self.generation_s - time.monotonic()
        return max(0, int(left * 1000))

    def tick(self) -> None:
        """Called often by the server: retire an expired admission generation."""
        if time.monotonic() >= self.generation_started + self.generation_s:
            self.roll_generation()

    def roll_generation(self) -> None:
        self.generation += 1
        self.generation_started = time.monotonic()
        self.publish_boundary("heartbeat")  # S18: at once when adm changes

    # ----- documents ------------------------------------------------------------

    def filter_sign_current(self, unit: Unit) -> bool:
        """The unit route's gate (10.8): a current filter sign, lit or clear."""
        reading = unit.obs.get("filter_sign")
        if reading is None:
            return False
        return time.monotonic() - reading.time <= STALE_AFTER_S

    def render_constraints(self, unit: Unit) -> list[JSON]:
        """A unit's constraints as the static read shows them (S31): nothing
        follows the current mode or the age of a reading."""
        out = []
        for element in unit.constraints:
            e = copy.deepcopy(element)
            if e["kind"] == "filter_reset":
                # S12: the unit reports a filter sign at all, of any age.
                e["available"] = "filter_sign" in unit.obs
            out.append(e)
        return out

    def zone_constraints(self, zone: Zone) -> list[JSON]:
        """Those of the unit the zone shows (S32), never `filter_reset` (R3)."""
        if zone.constraints is not None:
            return copy.deepcopy(zone.constraints)
        unit = self.units[self.shown(zone) or zone.lead]
        return [c for c in self.render_constraints(unit) if c["kind"] != "filter_reset"]

    def static_view(self) -> str:
        """The static read's bytes without `crev`: what a change must leave
        alone unless it is a change of configuration (S31)."""
        doc = self.common()
        del doc["common"]["crev"]
        return json.dumps(doc, sort_keys=True)

    def shown(self, zone: Zone) -> int:
        reachable = [a for a in zone.members if self.units[a].reach == "reachable"]
        if zone.lead in reachable:
            return zone.lead
        return reachable[0] if reachable else 0

    def common(self) -> JSON:
        units = []
        for unit in self.units.values():
            doc: JSON = {
                "addr": unit.addr,
                "equipment_id": unit.equipment_id,
                "cls": unit.cls,
            }
            if unit.model:
                doc["model"] = unit.model  # optional: only when the firmware has a name
            doc["zone_id"] = unit.zone_id
            if unit.cls == "O":
                doc["name"] = unit.name or ""
            doc["constraints"] = self.render_constraints(unit)
            if unit.readings is not None:
                doc["readings"] = copy.deepcopy(unit.readings)  # 7.7
            units.append(doc)
        zones = []
        for zone in self.zones.values():
            zones.append(
                {
                    "id": zone.id,
                    "equipment_id": self.units[zone.lead].equipment_id,
                    "name": zone.name,
                    "lead": zone.lead,
                    "members": [
                        {"unit": a, "equipment_id": self.units[a].equipment_id}
                        for a in zone.members
                    ],
                    "constraints": self.zone_constraints(zone),
                }
            )
        doc = {
            "common": {"version": COMMON_VERSION, "crev": self.crev},
            "device": copy.deepcopy(self.device),
            "name": self.name,
            "units": units,
            "zones": zones,
        }
        if self.controller_issue_defs is not None:
            doc["controller_issue_defs"] = list(self.controller_issue_defs)
        if self.descriptions is not None:
            doc["readings"] = copy.deepcopy(self.descriptions)  # 7.7
        return doc

    def health_doc(self) -> JSON | None:
        """`GET /api/v1/device` (6.1), or None when the route is not served.
        `uptime_s` counts on from the fixture's value."""
        if self.health is None:
            return None
        doc = copy.deepcopy(self.health)
        if isinstance(doc.get("uptime_s"), int):
            doc["uptime_s"] += int(self.uptime_clock() - self.health_since)
        return doc

    def set_health(self, health: JSON | None) -> None:
        """Another health document, as after a restart; None: not served."""
        self.health = copy.deepcopy(health)
        self.health_since = self.uptime_clock()

    def hold_uptime(self) -> None:
        """Stop the clock `uptime_s` counts on with, for a test whose
        assertions must not depend on how long it ran. `uptime_s` is then
        the health document's own value, and it moves only when the test
        lowers `health_since`: by 60 for a minute that passes. The clock is
        held at zero, so that whole seconds stay exact in the arithmetic."""
        self.uptime_clock = lambda: 0.0
        self.health_since = 0.0

    def txt(self) -> dict[str, str]:
        record = {"txtvers": "1", "api": "1"}
        if "tier" in self.txt_extra:
            record["tier"] = self.txt_extra["tier"]
        record.update(
            {
                "path": "/",
                "id": self.device["device_id"],
                "vendor": "serin",
                "auth": self.auth_mode,
                "common": str(COMMON_VERSION),
            }
        )
        for key, value in self.txt_extra.items():
            record.setdefault(key, value)
        return record

    # ----- stream messages ------------------------------------------------------

    def msg_device(self) -> JSON:
        return {
            "t": "device",
            "fw_version": self.device["fw_version"],
            "update": copy.deepcopy(self.device["update"]),
        }

    def msg_zone(self, zone: Zone) -> JSON:
        return {
            "t": "zone",
            "id": zone.id,
            "equipment_id": self.units[zone.lead].equipment_id,
            "name": zone.name,
            "lead": zone.lead,
            "shown": self.shown(zone),
            "members": list(zone.members),
            "member_equipment": [self.units[a].equipment_id for a in zone.members],
            "members_differ": self.members_differ(zone),
            "crev": self.crev,
        }

    def members_differ(self, zone: Zone) -> bool:
        seen: set[tuple[str | None, ...]] = set()
        for a in zone.members:
            u = self.units[a]
            if u.reach != "reachable":
                continue
            seen.add(tuple(u.value(k) for k in ("power", "mode", "target_temp", "fan", "vane")))
        return len(seen) > 1 or self.shown(zone) not in (0, zone.lead)

    def climate_action(self, unit: Unit) -> str | None:
        if unit.reach != "reachable":
            return None
        if unit.action_overridden:
            return unit.action_override
        if not is_on(unit.value("power")):
            return "off"
        mode = (unit.value("mode") or "").lower()
        if mode == "fan":
            return "fan"
        if not is_on(unit.value("operation_on")):
            return "idle"
        return {
            "heat": "heating",
            "auto_heat": "heating",
            "cool": "cooling",
            "auto_cool": "cooling",
            "dry": "drying",
        }.get(mode)

    def msg_unit(self, unit: Unit) -> JSON:
        msg: JSON = {
            "t": "unit",
            "addr": unit.addr,
            "equipment_id": unit.equipment_id,
            "cls": unit.cls,
            "reach": unit.reach,
        }
        if unit.cls == "I":
            action = self.climate_action(unit)
            msg["operating_status"] = action or "unknown"
            msg["climate_action"] = action
        msg["crev"] = self.crev
        return msg

    def msg_obs(self, unit: Unit, key: str) -> JSON:
        reading = unit.obs[key]
        age_s = max(0.0, time.monotonic() - reading.time)
        freshness = "stale" if age_s > STALE_AFTER_S else "current"
        if unit.reach != "reachable":
            status = "down"
        elif freshness == "stale":
            status = "stale"
        else:
            status = "ok"
        return {
            "t": "obs",
            "unit": unit.addr,
            "equipment_id": unit.equipment_id,
            "key": key,
            "value": reading.value,
            "seq": (self.epoch << 32) | reading.seq,
            "age_us": int(age_s * 1_000_000),
            "freshness": freshness,
            "validity": "valid",
            "validity_reason": "none",
            "provenance": "unit",
            "time_status": "absent",
            "status": status,
        }

    def msg_cond(self, issue: Issue) -> JSON:
        msg: JSON = {
            "t": "cond",
            "def": issue.def_,
            "subject": issue.subject,
            "state": issue.state,
            "occurrence_id": issue.occurrence_id,
            "active_since_us": issue.active_since_us,
        }
        if issue.cleared_at_us is not None:
            msg["cleared_at_us"] = issue.cleared_at_us
        if issue.fault_code is not None:
            msg["fault_code"] = issue.fault_code
        if issue.subject_kind is not None:
            msg["subject_kind"] = issue.subject_kind
        msg["operator_clear"] = issue.def_ == "unit_fault_recorded"
        return msg

    def msg_boundary(self, phase: str) -> JSON:
        return {
            "t": "boundary",
            "phase": phase,
            "adm": self.adm(),
            "adm_ms": self.adm_ms(),
            "bus": self.bus,
            "crev": self.crev,
            "epoch": self.epoch,
            "now_us": self.now_us(),
        }

    def replay(self) -> list[JSON]:
        """The replay of a fresh attach, in the contract's order (9.4)."""
        out: list[JSON] = [self.msg_device()]
        out += [self.msg_zone(z) for z in self.zones.values()]
        out += [self.msg_unit(u) for u in self.units.values()]
        for unit in self.units.values():
            out += [self.msg_obs(unit, key) for key in unit.obs]
        out.append({"t": "seen", "seen_seq": self.seen_seq})
        present = [i for i in self.issues.values() if i.state == "present"]
        cleared = [i for i in self.issues.values() if i.state == "cleared"]
        cleared.sort(key=lambda i: i.cleared_at_us or 0, reverse=True)
        out += [self.msg_cond(i) for i in present + cleared]
        out.append(self.msg_boundary("replay_end"))
        return out

    # ----- publishing -----------------------------------------------------------

    def attach(self, subscriber: Subscriber) -> None:
        """Queue the replay and subscribe in one step, so no change is lost."""
        for message in self.replay():
            subscriber.send(message)
        self.subscribers.append(subscriber)

    def detach(self, subscriber: Subscriber) -> None:
        if subscriber in self.subscribers:
            self.subscribers.remove(subscriber)

    def publish(self, message: JSON) -> None:
        if message.get("t") == "refused" and self.drop_refused > 0:
            # S23: refusals are at most once; the hook stands for a full ring.
            self.drop_refused -= 1
            return
        if message.get("t") == "command":
            self.outcome_ctr += 1
            message = {**message, "ctr": self.outcome_ctr}
        for subscriber in list(self.subscribers):
            subscriber.send(copy.deepcopy(message))

    def publish_boundary(self, phase: str) -> None:
        self.publish(self.msg_boundary(phase))

    def bump_crev(self) -> None:
        self.crev += 1
        for callback in self.on_crev:
            callback()

    # ----- changes --------------------------------------------------------------

    def static_changed(self, before: str, unit: Unit) -> None:
        """After a reading or a reach change: when the static read changed
        anyway (a first filter sign, a zone's shown unit, S32), move `crev`."""
        if self.static_view() == before:
            return
        self.bump_crev()
        self.publish_boundary("heartbeat")  # S18; the boundary carries the news (7.6)

    def set_reading(self, addr: int, key: str, value: str) -> None:
        unit = self.units[addr]
        static_before = self.static_view()
        self.seq += 1
        unit.obs[key] = Reading(value, time.monotonic(), self.seq)
        self.publish(self.msg_obs(unit, key))
        if key in ("power", "mode", "operation_on"):
            before = self.msg_unit(unit)
            unit.action_overridden = False
            after = self.msg_unit(unit)
            if before != after:
                self.publish(after)
        if unit.zone_id and key in ("power", "mode", "target_temp", "fan", "vane"):
            self.publish(self.msg_zone(self.zones[unit.zone_id]))
        self.static_changed(static_before, unit)

    def set_reach(self, addr: int, reach: str) -> None:
        unit = self.units[addr]
        if unit.reach == reach:
            return
        before = self.static_view()
        unit.reach = reach
        if reach == "reachable":
            # Fresh readings: the unit answered again.
            now = time.monotonic()
            for reading in unit.obs.values():
                reading.time = now
        self.publish(self.msg_unit(unit))
        for key in unit.obs:
            self.publish(self.msg_obs(unit, key))
        if unit.zone_id:
            self.publish(self.msg_zone(self.zones[unit.zone_id]))
        if reach == "unreachable":
            self.raise_issue("unit_unreachable", unit.addr)  # S28 legacy address producer
        elif reach == "reachable":
            self.clear_issue("unit_unreachable", unit.addr)
        self.static_changed(before, unit)

    def set_bus(self, bus: str) -> None:
        if bus == self.bus:
            return
        self.bus = bus
        self.publish_boundary("heartbeat")  # S18
        if bus == "down":
            self.raise_issue("bus_down", 0)
            for addr in self.units:
                self.set_reach(addr, "unreachable")
        else:
            self.clear_issue("bus_down", 0)
            for addr in self.units:
                self.set_reach(addr, "reachable")

    def raise_issue(
        self,
        def_: str,
        subject: int,
        fault_code: str | None = None,
        *,
        subject_kind: str | None = None,
    ) -> None:
        old = self.issues.get((def_, subject))
        if old and old.state == "present":
            return
        issue = Issue(
            def_=def_,
            subject=subject,
            state="present",
            occurrence_id=(old.occurrence_id + 1) if old else 1,
            active_since_us=self.now_us(),
            fault_code=fault_code,
            subject_kind=subject_kind,
        )
        self.issues[(def_, subject)] = issue
        self.publish(self.msg_cond(issue))

    def clear_issue(self, def_: str, subject: int) -> bool:
        issue = self.issues.get((def_, subject))
        if not issue or issue.state != "present":
            return False
        issue.state = "cleared"
        issue.cleared_at_us = self.now_us()
        self.publish(self.msg_cond(issue))
        return True

    def set_update(self, state: str, available_version: str | None) -> None:
        self.device["update"] = {"state": state, "available_version": available_version}
        self.bump_crev()
        self.publish(self.msg_device())
        self.publish_boundary("heartbeat")  # S18

    def replace_constraint(self, target: str, ident: str | int, element: JSON) -> None:
        """Replace one constraint element of a zone or unit. Moves `crev`."""
        if target == "zone":
            zone = self.zones[str(ident)]
            if zone.constraints is None:
                zone.constraints = self.zone_constraints(zone)  # hold them from now on
            elements = zone.constraints
        else:
            unit = self.units[int(ident)]
            elements = unit.constraints
        for index, old in enumerate(elements):
            if old["kind"] == element["kind"]:
                elements[index] = copy.deepcopy(element)
                break
        else:
            elements.append(copy.deepcopy(element))
        self.bump_crev()
        # 7.6: the at-once boundary carries the news; no zone or unit message.
        self.publish_boundary("heartbeat")  # S18

    def set_reading_name(self, addr: int, key: str, name: str | None) -> None:
        """Apply a unit-specific name, as when a controller learns the series (§7.7)."""
        for element in self.units[addr].readings or []:
            if element["key"] == key:
                if element.get("name") == name:
                    return
                if name is None:
                    del element["name"]
                else:
                    element["name"] = name
                self.readings_changed()
                return
        raise KeyError(f"unit {addr} carries no described key {key!r}")

    def set_polled(self, addr: int, key: str, polled: bool) -> None:
        """A person changed detailed polling: one key's `polled` (7.7). Moves `crev`."""
        for element in self.units[addr].readings or []:
            if element["key"] == key:
                element["polled"] = polled
                break
        else:
            raise KeyError(f"unit {addr} carries no described key {key!r}")
        self.readings_changed()

    def add_described(
        self, addr: int, key: str, polled: bool, description: JSON | None = None
    ) -> None:
        """A unit can carry one more described key, as after a firmware update
        (7.7). The description joins the top level unless it is there."""
        if self.descriptions is None:
            self.descriptions = []
        if not any(d["key"] == key for d in self.descriptions):
            if description is None:
                raise KeyError(f"no description of {key!r}")
            self.descriptions.append({**copy.deepcopy(description), "key": key})
        unit = self.units[addr]
        if unit.readings is None:
            unit.readings = []
        if not any(r["key"] == key for r in unit.readings):
            unit.readings.append({"key": key, "polled": polled})
        self.readings_changed()

    def remove_described(self, addr: int, key: str) -> None:
        """A key leaves a unit's list (7.7 rule 4: a decode that was wrong);
        its description goes when no unit carries it."""
        unit = self.units[addr]
        unit.readings = [r for r in unit.readings or [] if r["key"] != key]
        carried = any(r["key"] == key for u in self.units.values() for r in u.readings or [])
        if not carried and self.descriptions is not None:
            self.descriptions = [d for d in self.descriptions if d["key"] != key]
        self.readings_changed()

    def readings_changed(self) -> None:
        self.bump_crev()
        self.publish_boundary("heartbeat")  # S18; the boundary carries the news (7.6)

    def revoke_subscribers(self, matches: Callable[[str | None], bool]) -> None:
        for subscriber in list(self.subscribers):
            if matches(subscriber.credential):
                subscriber.close(4002, "authentication-required")

    # ----- commands -------------------------------------------------------------

    def check_value(self, unit: Unit, kind: str, value: Value) -> str:
        """`none` when `unit` can take the value now, else the ns_reason."""
        element = unit.constraint(kind)
        if kind == "filter_reset":
            if element is None or not self.filter_sign_current(unit):
                return "unsupported"  # S30, as serin-multi's command route
            return "none" if value == "confirmed" else "bad_arg"
        if element is None or not element.get("available"):
            return "unsupported"
        if kind == "setpoint_band":
            if not isinstance(value, dict):
                return "bad_arg"
            heat, cool = float(value["heat"]), float(value["cool"])
            if heat > cool:
                return "bad_arg"  # owner ruling R2
            for side, number in (("heat", heat), ("cool", cool)):
                if not on_grid(number, element.get(side), element["step"]):
                    return "bad_arg"
            return "none"
        if not isinstance(value, str):
            return "bad_arg"
        if kind == "setpoint":
            try:
                number = float(value)
            except ValueError:
                return "bad_arg"
            mode = mode_word(unit.value("mode"))
            rng = element.get("ranges", {}).get(mode) if mode else None
            if rng is None:
                # R6: a client never sends this; refusing it is the mock's choice.
                return "bad_arg"
            return "none" if on_grid(number, rng, element["step"]) else "bad_arg"
        if value not in (element.get("enum") or []):
            return "bad_arg"
        return "none"

    def admit(
        self,
        zone_id: str | None,
        request_id: str,
        kind: str,
        value: Value,
        unit: int | None = None,
    ) -> CommandRecord:
        record = CommandRecord(request_id, zone_id, kind, value, unit=unit)
        self.records[request_id] = record
        if len(self.records) > 64:
            del self.records[next(iter(self.records))]
        return record

    def refuse_at_once(self, record: CommandRecord, reason: str) -> None:
        record.pending = False
        record.outcome = "not_sent"
        record.ns_reason = reason
        self.publish(self.outcome_message("refused", record))

    def outcome_message(self, t: str, record: CommandRecord) -> JSON:
        if record.unit is not None:
            # 9.9: serin-multi's unit command message, no zone_id or counts.
            return {
                "t": t,
                "request_id": record.request_id,
                "unit": record.unit,
                "kind": record.kind,
                "value": record.value,
                "outcome": record.outcome,
                "ns_reason": record.ns_reason,
                "replayed": False,
                "ms": record.ms,
            }
        msg = record.result()
        msg.pop("members")
        msg["t"] = t
        if record.unit is None:
            msg["unit"] = self.zones[record.zone_id].lead if record.zone_id in self.zones else 0
        return msg

    async def run_command(self, record: CommandRecord) -> None:
        """Write each member in turn, then publish the outcome and the readings."""
        self.running = record
        started = time.monotonic()
        try:
            await asyncio.sleep(self.command_delay_s)
            unconfirm = self.unconfirm_next
            self.unconfirm_next = False
            changes: list[tuple[int, str, str]] = []
            members: list[JSON] = []
            if record.unit is not None:
                await self.run_unit_command(record, unconfirm, started)
                return
            for addr in self.zones[str(record.zone_id)].members:
                unit = self.units[addr]
                element = unit.constraint(record.kind)
                if element is None or not element.get("available"):
                    members.append({"unit": addr, "outcome": "skipped", "reason": "unsupported"})
                    continue
                if unit.reach != "reachable":
                    members.append({"unit": addr, "outcome": "not_sent", "reason": "unreachable"})
                    continue
                reason = self.check_value(unit, record.kind, record.value)
                if reason != "none":
                    members.append({"unit": addr, "outcome": "not_sent", "reason": reason})
                    continue
                if unconfirm:
                    members.append({"unit": addr, "outcome": "unconfirmed", "reason": "none"})
                    continue
                members.append({"unit": addr, "outcome": "confirmed", "reason": "none"})
                changes += self.effects(unit, record.kind, record.value)
            record.members = members
            written = [m for m in members if m["outcome"] != "skipped"]
            sent = [m for m in written if m["outcome"] in ("confirmed", "unconfirmed")]
            record.targeted = len(written)
            record.confirmed = sum(1 for m in written if m["outcome"] == "confirmed")
            if not sent:
                record.outcome = "not_sent"
                firsts = [m["reason"] for m in written]
                record.ns_reason = firsts[0] if firsts else "unsupported"
            elif all(m["outcome"] == "confirmed" for m in sent):
                record.outcome, record.ns_reason = "confirmed", "none"
            else:
                record.outcome, record.ns_reason = "unconfirmed", "none"
            record.pending = False
            record.ms = int((time.monotonic() - started) * 1000)
            # serin-multi's per-second order: command outcomes before readings.
            self.publish(self.outcome_message("command" if sent else "refused", record))
            for addr, key, value in changes:
                self.set_reading(addr, key, value)
        finally:
            self.running = None

    async def run_unit_command(
        self, record: CommandRecord, unconfirm: bool, started: float
    ) -> None:
        """10.8 as serin-multi built it: the gate, then one write and a re-read."""
        assert record.unit is not None
        unit = self.units.get(record.unit)
        changes: list[tuple[int, str, str]] = []
        if unit is None or unit.cls != "I":
            reason = "unsupported"  # no 404: the gate answers for an unknown unit
        else:
            reason = self.check_value(unit, record.kind, record.value)
        if reason != "none":
            record.outcome, record.ns_reason = "not_sent", reason
        elif unconfirm or unit is None or unit.reach != "reachable":
            # Sent once; no re-read showed the sign clear (never refused on reach).
            record.outcome, record.ns_reason = "unconfirmed", "none"
        else:
            record.outcome, record.ns_reason = "confirmed", "none"
            changes = self.effects(unit, record.kind, record.value)
        record.targeted = 1
        record.confirmed = 1 if record.outcome == "confirmed" else 0
        record.pending = False
        record.ms = int((time.monotonic() - started) * 1000)
        self.publish(
            self.outcome_message("command" if record.outcome != "not_sent" else "refused", record)
        )
        for addr, key, value in changes:
            self.set_reading(addr, key, value)

    def effects(self, unit: Unit, kind: str, value: Value) -> list[tuple[int, str, str]]:
        if kind == "setpoint_band" and isinstance(value, dict):
            return [
                (unit.addr, "target_temp_heat", band_text(float(value["heat"]))),
                (unit.addr, "target_temp_cool", band_text(float(value["cool"]))),
            ]
        if not isinstance(value, str):
            return []
        if kind == "mode":
            out: list[tuple[int, str, str]] = []
            if not is_on(unit.value("power")):
                out.append((unit.addr, "power", "on"))  # S25: power on first
            out.append((unit.addr, "mode", value))
            return out
        if kind == "setpoint":
            return [(unit.addr, "target_temp", value)]
        if kind in SETTING_KEYS:
            return [(unit.addr, SETTING_KEYS[kind], value)]
        if kind == "filter_reset":
            old = unit.value("filter_sign") or "off"
            return [(unit.addr, "filter_sign", "OFF" if old.isupper() else "off")]
        return []


def on_grid(number: float, rng: JSON | None, step: float) -> bool:
    """Inside `rng` and a multiple of `step`."""
    if rng is None or not rng["min"] <= number <= rng["max"]:
        return False
    return abs(number / step - round(number / step)) <= 1e-9
