"""The live state a stream builds: what the controller's replay and changes
say now (contract 9.4)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .const import CONTROLLER_ISSUES, IssueDef, Reach
from .models import (
    CommonDocument,
    CondMessage,
    DeviceMessage,
    ObsMessage,
    SeenMessage,
    StreamMessage,
    UnitMessage,
    ZoneMessage,
)


@dataclass(slots=True)
class LiveState:
    """Zones, units, readings and issues as the stream last said.

    A fresh attach builds a new state from the replay and replaces the old
    one at ``replay_end``, so a reading or issue that went away while the
    stream was down does not linger.
    """

    device: DeviceMessage | None = None
    zones: dict[str, ZoneMessage] = field(default_factory=dict)
    units: dict[int, UnitMessage] = field(default_factory=dict)
    #: ``readings[addr][key]``.
    readings: dict[int, dict[str, ObsMessage]] = field(default_factory=dict)
    #: ``issues[(def, subject)]``, present and recently cleared.
    issues: dict[tuple[str, int], CondMessage] = field(default_factory=dict)
    seen_seq: int = 0
    _epoch: int | None = field(default=None, init=False)

    def apply(self, message: StreamMessage) -> bool:
        """Apply one message; ``True`` when it is a kind the state holds."""
        match message:
            case ObsMessage():
                unit = self.units.get(message.unit)
                if unit is not None and message.equipment_id != unit.equipment_id:
                    return False
                if message.seq is not None:
                    epoch = message.seq >> 32
                    if self._epoch is not None and self._epoch != epoch:
                        self.readings.clear()
                    self._epoch = epoch
                    prior = self.reading(message.unit, message.key)
                    # An equal sequence can still change freshness or status (9.7).
                    if prior is not None and prior.seq is not None and prior.seq > message.seq:
                        return False
                self.readings.setdefault(message.unit, {})[message.key] = message
            case UnitMessage():
                previous = self.units.get(message.addr)
                # After a reach loss the next unit report can precede its readings.
                # No observation made before the loss can establish power on recovery.
                if previous is not None and (
                    previous.equipment_id != message.equipment_id
                    or (previous.reachable and not message.reachable)
                ):
                    self.readings.pop(message.addr, None)
                self.units[message.addr] = message
            case ZoneMessage():
                self.zones[message.id] = message
            case CondMessage():
                # A controller issue cannot name a unit (11.1). Ignore a
                # misaddressed clear before it can overwrite a valid occurrence.
                if message.def_ in CONTROLLER_ISSUES and (
                    message.subject != 0 or message.subject_kind is not None
                ):
                    return False
                self.issues[(message.def_, message.subject)] = message
            case DeviceMessage():
                self.device = message
            case SeenMessage():
                self.seen_seq = message.seen_seq
            case _:
                return False
        return True

    # ----- reading the state --------------------------------------------------

    def reading(self, addr: int, key: str) -> ObsMessage | None:
        return self.readings.get(addr, {}).get(key)

    def unit_reach(self, addr: int) -> Reach:
        unit = self.units.get(addr)
        return unit.reach if unit is not None else Reach.UNKNOWN

    def unit_available(self, addr: int) -> bool:
        """A unit that is not ``reachable`` makes its entities unavailable,
        except its issue entities (8.2)."""
        return self.unit_reach(addr) is Reach.REACHABLE

    def same_equipment(self, common: CommonDocument, addr: int) -> bool:
        """A replay or a live unit change can precede the static read (7.6)."""
        report = self.units.get(addr)
        unit = common.unit(addr)
        return report is not None and unit is not None and report.equipment_id == unit.equipment_id

    def zone_shown(self, zone_id: str) -> int:
        """The unit whose state the zone shows; ``0`` when none is reachable."""
        zone = self.zones.get(zone_id)
        return zone.shown if zone is not None else 0

    def zone_reading(self, zone_id: str, key: str) -> ObsMessage | None:
        """A zone's reading: that of its shown unit (8.2); ``None`` when no
        member is reachable."""
        shown = self.zone_shown(zone_id)
        return self.reading(shown, key) if shown else None

    def zone_mode(self, zone_id: str) -> str | None:
        """The zone's ``mode`` word in lower case: from the shown unit, or the
        lead while no member is reachable."""
        reading = self.zone_reading(zone_id, "mode")
        if reading is None:
            zone = self.zones.get(zone_id)
            if zone is not None and not zone.shown:
                reading = self.reading(zone.lead, "mode")
        return reading.word if reading is not None else None

    def issue(self, definition: str, subject: int) -> CondMessage | None:
        return self.issues.get((definition, subject))

    def unit_issue(self, common: CommonDocument, definition: str, addr: int) -> CondMessage | None:
        """Look up an issue against the current census, keeping the wire subject intact."""
        unit = common.unit(addr)
        if unit is None:
            return None
        for issue in self.issues.values():
            if (
                issue.def_ == definition
                and common.unit_for_subject(issue.subject, issue.subject_kind) is unit
            ):
                return issue
        return None

    def issue_present(self, definition: str, subject: int) -> bool:
        issue = self.issues.get((definition, subject))
        return issue is not None and issue.present

    @property
    def present_issues(self) -> list[CondMessage]:
        return [issue for issue in self.issues.values() if issue.present]

    @property
    def bus_down(self) -> bool:
        """The ``bus_down`` issue is present: the controller cannot reach its
        units (11.1). Availability follows this, not ``boundary.bus`` (N1)."""
        return self.issue_present(IssueDef.BUS_DOWN, 0)
