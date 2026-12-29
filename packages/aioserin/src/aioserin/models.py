"""Typed models of the documents and messages of the Common API, version 1.

Every parser ignores members it does not know (contract section 2) and
raises :class:`~aioserin.exceptions.SerinProtocolError` when a required
member is missing or of the wrong JSON type. Enumerated words a model does
not know are kept as text, and the helpers treat them as unknown.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from .const import (
    CONTROLLER_ISSUES,
    KIND_WORDS,
    READING_KEYS,
    SETPOINT_MODES,
    START_DRIFT,
    START_TOLERANCE_S,
    AuthMode,
    Freshness,
    IssueDef,
    Kind,
    NotSentCategory,
    ObsStatus,
    Outcome,
    Quantity,
    Reach,
    ReadingKind,
    ResetReason,
    UnitClass,
    UpdateState,
    Validity,
    not_sent_category,
)
from .exceptions import SerinProtocolError

type JSON = dict[str, Any]
#: A command value: text, or for ``setpoint_band`` ``{"heat": ..., "cool": ...}``.
type CommandValue = str | dict[str, str]

DECIMAL_TEXT = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")


# ----- member readers -----------------------------------------------------------


def _where(doc: Mapping[str, Any], what: str) -> str:
    return f"{what} {doc.get('t') or ''}".strip()


def _req(doc: Mapping[str, Any], key: str, kind: type | tuple[type, ...], what: str) -> Any:
    """A required member of a JSON type; ``bool`` never passes as ``int``."""
    if key not in doc:
        raise SerinProtocolError(f"{_where(doc, what)}: member {key!r} missing")
    value = doc[key]
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if (isinstance(value, bool) and bool not in kinds) or not isinstance(value, kinds):
        raise SerinProtocolError(f"{_where(doc, what)}: member {key!r} has the wrong type")
    return value


def _int(doc: Mapping[str, Any], key: str, what: str) -> int:
    return cast(int, _req(doc, key, int, what))


def _str(doc: Mapping[str, Any], key: str, what: str) -> str:
    return cast(str, _req(doc, key, str, what))


def _opt_str(doc: Mapping[str, Any], key: str, what: str) -> str | None:
    """A required member that may be ``null``."""
    return cast(str | None, _req(doc, key, (str, type(None)), what))


def _opt_int(doc: Mapping[str, Any], key: str, what: str) -> int | None:
    return cast(int | None, _req(doc, key, (int, type(None)), what))


def _obj(value: Any, what: str) -> JSON:
    if not isinstance(value, dict):
        raise SerinProtocolError(f"{what}: not a JSON object")
    return cast(JSON, value)


def _list(doc: Mapping[str, Any], key: str, what: str) -> list[Any]:
    return cast(list[Any], _req(doc, key, list, what))


# ----- decimal text -------------------------------------------------------------


def parse_decimal(text: str) -> Decimal | None:
    """Decimal text (contract S1) as a :class:`~decimal.Decimal`, else ``None``."""
    if not DECIMAL_TEXT.match(text):
        return None
    return Decimal(text)


def decimal_text(number: Decimal | float | int | str) -> str:
    """A number as decimal text for a command value (contract section 2):
    ``.`` as the separator, no exponent, at least one decimal place."""
    try:
        value = Decimal(str(number)) if not isinstance(number, Decimal) else number
    except InvalidOperation as err:
        raise ValueError(f"not a number: {number!r}") from err
    if not value.is_finite():
        raise ValueError(f"not a finite number: {number!r}")
    text = format(value.normalize(), "f")
    if "." not in text:
        text += ".0"
    if text.startswith("-") and Decimal(text) == 0:
        text = text[1:]
    return text


def on_grid(number: Decimal, step: float) -> bool:
    """Whether ``number`` is a multiple of ``step`` (contract 7.5.1)."""
    return step in (0.5, 1.0) and number % Decimal(str(step)) == 0


# ----- the static read ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Range:
    """A ``{"min", "max"}`` range in °C."""

    min: float
    max: float

    def __contains__(self, number: object) -> bool:
        if not isinstance(number, (int, float, Decimal)) or isinstance(number, bool):
            return False
        return Decimal(str(self.min)) <= Decimal(str(number)) <= Decimal(str(self.max))

    @classmethod
    def parse(cls, value: Any, what: str) -> Range | None:
        if value is None:
            return None
        doc = _obj(value, what)
        lo = _req(doc, "min", (int, float), what)
        hi = _req(doc, "max", (int, float), what)
        return cls(float(lo), float(hi))


@dataclass(frozen=True, slots=True)
class Constraint:
    """One constraint element (contract 7.5)."""

    kind: str
    available: bool
    basis: str
    enum: tuple[str, ...] | None
    raw: JSON = field(repr=False, compare=False)
    #: Verified number of fixed fan speeds, independent of the offered words.
    stage_count: int | None = field(default=None, kw_only=True)

    @property
    def options(self) -> tuple[str, ...]:
        """The words a client may offer: those of ``enum`` that the Common API
        names for this kind, in ``enum``'s order. Empty when not available."""
        if not self.available or self.enum is None:
            return ()
        known = KIND_WORDS.get(self.kind)
        if known is None:
            return ()
        return tuple(word for word in self.enum if word in known)

    @staticmethod
    def parse(value: Any) -> Constraint:
        what = "constraint"
        doc = _obj(value, what)
        kind = _str(doc, "kind", what)
        available = _req(doc, "available", bool, what)
        basis = _str(doc, "basis", what)
        raw_enum = _req(doc, "enum", (list, type(None)), what)
        enum = None
        if raw_enum is not None:
            if not all(isinstance(w, str) for w in raw_enum):
                raise SerinProtocolError(f"constraint {kind}: enum holds a non-string")
            enum = tuple(raw_enum)
        what = f"constraint {kind}"
        if kind == Kind.SETPOINT:
            ranges_doc = _obj(_req(doc, "ranges", dict, what), what)
            ranges = {
                mode: Range.parse(rng, f"{what} range {mode}") for mode, rng in ranges_doc.items()
            }
            return SetpointConstraint(
                kind,
                available,
                basis,
                enum,
                doc,
                unit=_str(doc, "unit", what),
                step=float(_req(doc, "step", (int, float), what)),
                ranges=ranges,
            )
        if kind == Kind.SETPOINT_BAND:
            return SetpointBandConstraint(
                kind,
                available,
                basis,
                enum,
                doc,
                unit=_str(doc, "unit", what),
                step=float(_req(doc, "step", (int, float), what)),
                heat=Range.parse(_req(doc, "heat", (dict, type(None)), what), f"{what} heat"),
                cool=Range.parse(_req(doc, "cool", (dict, type(None)), what), f"{what} cool"),
            )
        stages = doc.get("stage_count") if kind == Kind.FAN else None
        return Constraint(
            kind,
            available,
            basis,
            enum,
            doc,
            stage_count=stages if type(stages) is int and stages > 0 else None,
        )


@dataclass(frozen=True, slots=True)
class SetpointConstraint(Constraint):
    """The ``setpoint`` element (contract 7.5.1)."""

    unit: str
    step: float
    #: One key per mode that takes a setpoint; ``None`` when not known.
    ranges: Mapping[str, Range | None]

    def range_for(self, mode: str | None) -> Range | None:
        """The range in ``mode`` (``auto_heat``/``auto_cool`` count as
        ``auto``); ``None`` in ``fan``, an unknown mode or an unknown range: a
        client offers no setpoint then (R6)."""
        if mode is None:
            return None
        mode = mode.lower()
        if mode in ("auto_heat", "auto_cool"):
            mode = "auto"
        if mode not in SETPOINT_MODES:
            return None
        return self.ranges.get(mode)


@dataclass(frozen=True, slots=True)
class SetpointBandConstraint(Constraint):
    """The ``setpoint_band`` element (contract 7.5.2)."""

    unit: str
    step: float
    heat: Range | None
    cool: Range | None


class Constraints(Mapping[str, Constraint]):
    """A unit's or zone's constraint elements, by kind."""

    __slots__ = ("_by_kind",)

    def __init__(self, elements: list[Constraint]) -> None:
        self._by_kind = {element.kind: element for element in elements}

    def __getitem__(self, kind: str) -> Constraint:
        return self._by_kind[kind]

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_kind)

    def __len__(self) -> int:
        return len(self._by_kind)

    def __repr__(self) -> str:
        return f"Constraints({list(self._by_kind)})"

    def offered(self, kind: str) -> Constraint | None:
        """The element when its kind is listed and ``available``."""
        element = self._by_kind.get(kind)
        return element if element is not None and element.available else None

    @property
    def setpoint(self) -> SetpointConstraint | None:
        element = self._by_kind.get(Kind.SETPOINT)
        return element if isinstance(element, SetpointConstraint) else None

    @property
    def setpoint_band(self) -> SetpointBandConstraint | None:
        element = self._by_kind.get(Kind.SETPOINT_BAND)
        return element if isinstance(element, SetpointBandConstraint) else None

    @staticmethod
    def parse(value: Any, what: str) -> Constraints:
        if value is None:
            return Constraints([])
        if not isinstance(value, list):
            raise SerinProtocolError(f"{what}: constraints is not an array")
        return Constraints([Constraint.parse(element) for element in value])


@dataclass(frozen=True, slots=True)
class ReadingDescription:
    """One described reading at the top of the static read (contract 7.7)."""

    key: str
    #: The reading's name in English: an entity's name, not translated.
    name: str
    kind: ReadingKind
    #: The unit of the value on the stream; ``""`` when it has none.
    unit: str
    #: What the value measures, as a client treats it: a word this library
    #: does not know is ``NUMBER`` or ``TEXT`` by ``kind`` (``BOOLEAN`` for
    #: ``onoff``).
    quantity: Quantity
    #: The ``quantity`` word as sent, also one this library does not know.
    quantity_word: str
    raw: JSON = field(default_factory=dict, repr=False, compare=False)

    @staticmethod
    def parse(value: Any) -> ReadingDescription | None:
        """One element, read leniently (N11): ``None`` for an element that is
        not an object or lacks a non-empty string ``key`` or ``name``, or a
        string ``kind``."""
        if not isinstance(value, dict):
            return None
        doc = cast(JSON, value)
        key, name, kind_word = doc.get("key"), doc.get("name"), doc.get("kind")
        if not (isinstance(key, str) and key and isinstance(name, str) and name):
            return None
        if not isinstance(kind_word, str):
            return None
        kind = ReadingKind(kind_word)
        unit = doc.get("unit")
        word = doc.get("quantity")
        word = word if isinstance(word, str) else ""
        try:
            quantity = Quantity(word)
        except ValueError:
            quantity = {
                ReadingKind.NUMBER: Quantity.NUMBER,
                ReadingKind.ONOFF: Quantity.BOOLEAN,
            }.get(kind, Quantity.TEXT)
        return ReadingDescription(
            key=key,
            name=name,
            kind=kind,
            unit=unit if isinstance(unit, str) else "",
            quantity=quantity,
            quantity_word=word,
            raw=doc,
        )


@dataclass(frozen=True, slots=True)
class UnitReading:
    """A described key one unit can carry (contract 7.7)."""

    key: str
    #: The controller reads this key from this unit as it is set up now;
    #: ``False`` while only a poll group that is off reads it.
    polled: bool
    role: str | None = None
    name: str | None = None
    presentation: str | None = None
    poll_controlled: bool = False

    @staticmethod
    def parse(value: Any) -> UnitReading | None:
        """One element, read leniently (N11): ``None`` without a non-empty
        string ``key``; a ``polled`` that is not a boolean is ``False``."""
        if not isinstance(value, dict):
            return None
        key, polled = value.get("key"), value.get("polled")
        if not isinstance(key, str) or not key:
            return None
        role = value.get("role")
        name = value.get("name")
        presentation = value.get("presentation")
        return UnitReading(
            key=key,
            polled=polled is True,
            # A missing or malformed schedule cannot authorize a reverse transition.
            poll_controlled=value.get("poll_controlled") is True and isinstance(polled, bool),
            role=role if role in ("power_report", "running") else None,
            name=name.strip() if isinstance(name, str) and name.strip() else None,
            presentation=presentation
            if presentation in ("normal", "conditional", "service_only")
            else None,
        )


@dataclass(frozen=True, slots=True)
class DescribedReading:
    """A described key of one unit with its description (contract 7.7)."""

    description: ReadingDescription
    polled: bool
    presentation: str | None = None
    poll_controlled: bool = False
    role: str | None = None

    @property
    def key(self) -> str:
        return self.description.key


def _parse_readings[T](
    value: Any, parse: Callable[[Any], T | None], key: Callable[[T], str]
) -> list[T]:
    """A ``readings`` array, read leniently (N11): not an array is none; a
    malformed element or a second one with the same key is skipped."""
    if not isinstance(value, list):
        return []
    out: dict[str, T] = {}
    for element in value:
        parsed = parse(element)
        if parsed is not None and key(parsed) not in out:
            out[key(parsed)] = parsed
    return list(out.values())


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    """``device.update`` (contract 7.2)."""

    state: UpdateState
    available_version: str | None

    @staticmethod
    def parse(value: Any) -> UpdateInfo:
        doc = _obj(value, "update")
        return UpdateInfo(
            UpdateState(_str(doc, "state", "update")),
            _opt_str(doc, "available_version", "update"),
        )


@dataclass(frozen=True, slots=True)
class Device:
    """``device`` (contract 7.2)."""

    device_id: str
    model: str
    fw_version: str | None
    update: UpdateInfo

    @staticmethod
    def parse(value: Any) -> Device:
        doc = _obj(value, "device")
        return Device(
            device_id=_str(doc, "device_id", "device"),
            model=_str(doc, "model", "device"),
            fw_version=_opt_str(doc, "fw_version", "device"),
            update=UpdateInfo.parse(_req(doc, "update", dict, "device")),
        )


@dataclass(frozen=True, slots=True)
class Unit:
    """A unit of the static read (contract 7.3)."""

    addr: int
    equipment_id: int
    cls: UnitClass
    zone_id: str | None
    constraints: Constraints
    #: The unit's model name; ``None`` when the firmware has none (S8).
    model: str | None = None
    #: An outdoor unit's name set by the owner; ``None`` when absent.
    name: str | None = None
    #: The described keys this unit can carry (7.7); empty when none.
    readings: tuple[UnitReading, ...] = ()
    raw: JSON = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_indoor(self) -> bool:
        return self.cls is UnitClass.INDOOR

    @property
    def is_outdoor(self) -> bool:
        return self.cls is UnitClass.OUTDOOR

    @property
    def is_classified(self) -> bool:
        """A unit of class ``""`` gets no entity until a new ``crev`` (S8)."""
        return self.cls is not UnitClass.UNCLASSIFIED

    @staticmethod
    def parse(value: Any) -> Unit:
        doc = _obj(value, "unit")
        what = f"unit {doc.get('addr')}"
        raw_cls = _str(doc, "cls", what)
        try:
            cls = UnitClass(raw_cls)
        except ValueError:
            cls = UnitClass.UNCLASSIFIED  # an unknown class is not classified yet
        constraints_doc: Any
        if cls is UnitClass.INDOOR:
            constraints_doc = _req(doc, "constraints", list, what)
        else:
            constraints_doc = doc.get("constraints")  # absent counts as [] (S8)
        model = doc.get("model")
        name = doc.get("name")
        return Unit(
            addr=_int(doc, "addr", what),
            equipment_id=_int(doc, "equipment_id", what),
            cls=cls,
            zone_id=_opt_str(doc, "zone_id", what),
            constraints=Constraints.parse(constraints_doc, what),
            model=model if isinstance(model, str) and model else None,
            name=name if isinstance(name, str) else None,
            readings=tuple(
                _parse_readings(doc.get("readings"), UnitReading.parse, lambda r: r.key)
            ),
            raw=doc,
        )


@dataclass(frozen=True, slots=True)
class ZoneMember:
    unit: int
    equipment_id: int


@dataclass(frozen=True, slots=True)
class Zone:
    """A zone of the static read (contract 7.4)."""

    id: str
    equipment_id: int
    name: str
    lead: int
    members: tuple[ZoneMember, ...]
    #: What a zone command may carry: those of the unit the zone shows (S32).
    constraints: Constraints
    raw: JSON = field(default_factory=dict, repr=False, compare=False)

    @property
    def member_addrs(self) -> tuple[int, ...]:
        return tuple(m.unit for m in self.members)

    @staticmethod
    def parse(value: Any) -> Zone:
        doc = _obj(value, "zone")
        what = f"zone {doc.get('id')}"
        members = []
        for item in _list(doc, "members", what):
            member = _obj(item, f"{what} member")
            members.append(
                ZoneMember(
                    _int(member, "unit", f"{what} member"),
                    _int(member, "equipment_id", f"{what} member"),
                )
            )
        return Zone(
            id=_str(doc, "id", what),
            equipment_id=_int(doc, "equipment_id", what),
            name=_str(doc, "name", what),
            lead=_int(doc, "lead", what),
            members=tuple(members),
            constraints=Constraints.parse(_list(doc, "constraints", what), what),
            raw=doc,
        )


@dataclass(frozen=True, slots=True)
class CommonDocument:
    """``GET /api/v1/common`` (contract section 7)."""

    version: int
    crev: int
    device: Device
    name: str
    units: Mapping[int, Unit]
    zones: Mapping[str, Zone]
    #: Described readings by key (7.7); empty when the controller sends none.
    readings: Mapping[str, ReadingDescription] = field(default_factory=dict)
    raw: JSON = field(default_factory=dict, repr=False, compare=False)

    #: Recognized controller issues (11.1). Older controllers declare none.
    controller_issue_defs: frozenset[str] = frozenset({IssueDef.BUS_DOWN.value})

    def unit(self, addr: int) -> Unit | None:
        return self.units.get(addr)

    def described(self, addr: int) -> tuple[DescribedReading, ...]:
        """The described readings of one unit, in the unit's order: each key
        it lists that the top level describes (a key with no description is
        skipped, N11). Empty for a unit the document does not hold."""
        unit = self.units.get(addr)
        if unit is None:
            return ()
        result: list[DescribedReading] = []
        for reading in unit.readings:
            description = self.readings.get(reading.key)
            if description is None:
                continue
            if reading.name is not None:
                description = replace(description, name=reading.name)
            result.append(
                DescribedReading(
                    description,
                    reading.polled,
                    presentation=reading.presentation,
                    poll_controlled=reading.poll_controlled,
                    role=reading.role,
                )
            )
        return tuple(result)

    def zone(self, zone_id: str) -> Zone | None:
        return self.zones.get(zone_id)

    def unit_for_subject(self, subject: int, subject_kind: str | None = None) -> Unit | None:
        """Resolve a unit issue without guessing between conflicting v1 subjects (S28)."""
        if not subject:
            return None
        address = self.units.get(subject)
        if subject_kind == "addr":
            return address
        if subject_kind not in (None, "equipment_id"):
            return None
        matches = [unit for unit in self.units.values() if unit.equipment_id == subject]
        if len(matches) > 1:
            return None
        equipment = matches[0] if matches else None
        if subject_kind == "equipment_id" or address is None:
            return equipment
        # An unmarked v1 subject normally names an address. Older M-NET
        # firmware sent the equipment identity in this same field.
        return address if equipment is None or equipment is address else None

    @staticmethod
    def parse(value: Any) -> CommonDocument:
        doc = _obj(value, "common document")
        what = "common document"
        common = _obj(_req(doc, "common", dict, what), "common")
        units = [Unit.parse(u) for u in _list(doc, "units", what)]
        zones = [Zone.parse(z) for z in _list(doc, "zones", what)]
        definitions = doc.get("controller_issue_defs")
        supported = {IssueDef.BUS_DOWN.value}
        if isinstance(definitions, list):
            supported.update(
                d for d in definitions if isinstance(d, str) and d in CONTROLLER_ISSUES
            )
        return CommonDocument(
            controller_issue_defs=frozenset(supported),
            version=_int(common, "version", "common"),
            crev=_int(common, "crev", "common"),
            device=Device.parse(_req(doc, "device", dict, what)),
            name=_str(doc, "name", what),
            units={u.addr: u for u in units},
            zones={z.id: z for z in zones},
            readings={
                d.key: d
                for d in _parse_readings(
                    doc.get("readings"), ReadingDescription.parse, lambda d: d.key
                )
            },
            raw=doc,
        )


# ----- the controller's health --------------------------------------------------


def _whole(value: Any) -> int | None:
    """A JSON integer; ``bool`` never passes as one."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True, slots=True)
class ControllerHealth:
    """``GET /api/v1/device`` (contract 6.1): the controller's health.

    Every member is optional and read leniently: a member the answer lacks,
    or one of the wrong JSON type, is ``None`` here. Only an answer that is
    not a JSON object raises :class:`~aioserin.exceptions.SerinProtocolError`.
    """

    #: The seconds since the controller started; ``None`` when not sent.
    uptime_s: int | None
    #: Why it last started, as the controller's own word; ``None`` when not sent.
    reset_reason_word: str | None
    #: Whether the answer carries ``wifi.rssi_dbm`` at all, as a number or ``null``.
    has_wifi_signal: bool
    #: The Wi-Fi signal in dBm; ``None`` with no connection, no sample, or no member.
    wifi_rssi_dbm: int | None

    @property
    def reset_reason(self) -> ResetReason | None:
        """Why the controller last started; ``UNKNOWN`` for a word this
        library does not know, ``None`` when the controller sent none."""
        return None if self.reset_reason_word is None else ResetReason(self.reset_reason_word)

    @staticmethod
    def parse(value: Any) -> ControllerHealth:
        doc = _obj(value, "device")
        uptime = _whole(doc.get("uptime_s"))
        reason = doc.get("reset_reason")
        wifi = doc.get("wifi")
        has_signal = False
        rssi: int | None = None
        if isinstance(wifi, dict) and "rssi_dbm" in wifi:
            rssi = _whole(wifi["rssi_dbm"])
            has_signal = rssi is not None or wifi["rssi_dbm"] is None
        return ControllerHealth(
            uptime_s=uptime if uptime is not None and uptime >= 0 else None,
            reset_reason_word=reason if isinstance(reason, str) and reason else None,
            has_wifi_signal=has_signal,
            wifi_rssi_dbm=rssi,
        )


def last_start(
    received: datetime,
    uptime_s: int,
    *,
    kept: datetime | None = None,
    kept_uptime_s: int | None = None,
) -> datetime:
    """When the controller last started (contract 6.1): ``received``, the
    time a health answer arrived, minus its ``uptime_s``.

    ``kept`` is the value worked out before and ``kept_uptime_s`` the
    ``uptime_s`` of the read before this one. ``kept`` is returned while it
    holds, so the value moves only at a new start. It is worked out again
    when ``uptime_s`` is lower than ``kept_uptime_s``, or when the new value
    is later than ``kept`` by more than ``START_TOLERANCE_S`` plus
    ``START_DRIFT`` of ``uptime_s``: a start between two reads far apart,
    or one that ``kept_uptime_s`` cannot show, as after the client itself
    started again.

    The allowance grows with the uptime because the controller's counter and
    the client's clock do not run at the same rate: the difference between
    the two values grows for as long as the controller runs, and a fixed
    limit would be passed with no start. A new value earlier than ``kept``
    is never a start, which only makes the value later: the client's clock
    was set back, and ``kept`` stays. A clock set forward by more than the
    allowance cannot be told from a start, and gives the new value.
    """
    fresh = received - timedelta(seconds=uptime_s)
    if kept is None:
        return fresh
    if kept_uptime_s is not None and uptime_s < kept_uptime_s:
        return fresh
    if (fresh - kept).total_seconds() > START_TOLERANCE_S + START_DRIFT * uptime_s:
        return fresh
    return kept


# ----- stream messages ----------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamMessage:
    """One message of the stream (contract 9.3)."""

    t: str
    n: int
    raw: JSON = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class UnknownMessage(StreamMessage):
    """A message kind outside the Common API; a client ignores it."""


@dataclass(frozen=True, slots=True, kw_only=True)
class DeviceMessage(StreamMessage):
    """``device`` (S19): the device members that can change while running."""

    fw_version: str | None
    update: UpdateInfo


@dataclass(frozen=True, slots=True, kw_only=True)
class ZoneMessage(StreamMessage):
    """``zone``: one zone's live state (contract 9.6)."""

    id: str
    name: str
    lead: int
    #: The unit whose state the zone shows; ``0`` when no member is reachable.
    shown: int
    members: tuple[int, ...]
    member_equipment: tuple[int, ...]
    crev: int


@dataclass(frozen=True, slots=True, kw_only=True)
class UnitMessage(StreamMessage):
    """``unit``: one unit's live state (contract 9.6)."""

    addr: int
    equipment_id: int
    cls: str
    reach: Reach
    #: Indoor units only; ``None`` when the controller cannot tell (8.1).
    climate_action: str | None
    crev: int

    @property
    def reachable(self) -> bool:
        return self.reach is Reach.REACHABLE


@dataclass(frozen=True, slots=True, kw_only=True)
class ObsMessage(StreamMessage):
    """``obs``: one reading (contract 9.7)."""

    unit: int
    equipment_id: int
    key: str
    value: str
    age_us: int | None
    freshness: Freshness
    validity: Validity
    status: ObsStatus
    #: Observation sequence, with the controller epoch in its high 32 bits (9.7).
    seq: int | None = None
    #: ``time.monotonic()`` when the client received the message.
    received: float = 0.0

    @property
    def number(self) -> Decimal | None:
        """The value as a number (S1); ``None`` when not decimal text or when
        the reading is ``invalid`` (8.2)."""
        if self.validity is Validity.INVALID:
            return None
        return parse_decimal(self.value)

    @property
    def is_on(self) -> bool | None:
        """An on/off reading compared without case (S13); ``None`` for any
        other word or an ``invalid`` reading."""
        if self.validity is Validity.INVALID:
            return None
        word = self.value.lower()
        if word == "on":
            return True
        if word == "off":
            return False
        return None

    @property
    def word(self) -> str | None:
        """A word reading in lower case; ``None`` when ``invalid``."""
        if self.validity is Validity.INVALID:
            return None
        return self.value.lower()

    @property
    def known(self) -> bool:
        """Whether the key is one the Common API names (section 8)."""
        return self.key in READING_KEYS

    @property
    def is_current(self) -> bool:
        return self.freshness is Freshness.CURRENT and self.validity is Validity.VALID


@dataclass(frozen=True, slots=True, kw_only=True)
class SeenMessage(StreamMessage):
    seen_seq: int


@dataclass(frozen=True, slots=True, kw_only=True)
class CondMessage(StreamMessage):
    """``cond``: one issue (contract 9.8, 11)."""

    def_: str
    #: Original numeric subject to use when clearing this issue (S28).
    subject: int
    state: str
    occurrence_id: int
    #: On ``unit_fault_recorded`` while the controller holds the evidence (S22).
    fault_code: str | None = None
    subject_kind: str | None = None

    @property
    def present(self) -> bool:
        return self.state == "present"


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundaryMessage(StreamMessage):
    """``boundary`` (contract 9.5)."""

    phase: str
    adm: str
    adm_ms: int | None
    #: ``up`` or ``down``. A hint only: availability comes from ``bus_down`` (N1).
    bus: str
    crev: int
    received: float = 0.0

    @property
    def replay_end(self) -> bool:
        return self.phase == "replay_end"


@dataclass(frozen=True, slots=True, kw_only=True)
class OutcomeMessage(StreamMessage):
    """``command`` or ``refused``: a command's outcome (contract 9.9)."""

    request_id: str
    kind: str
    value: CommandValue
    outcome: Outcome
    ns_reason: str
    zone_id: str | None = None
    unit: int | None = None
    confirmed: int | None = None
    targeted: int | None = None


def _value(doc: Mapping[str, Any], what: str) -> CommandValue:
    value = _req(doc, "value", (str, dict), what)
    if isinstance(value, dict):
        if not all(isinstance(v, str) for v in value.values()):
            raise SerinProtocolError(f"{what}: value object holds a non-string")
        return {str(k): str(v) for k, v in value.items()}
    return cast(str, value)


def parse_message(data: Any, *, received: float | None = None) -> StreamMessage:
    """One stream message. A kind outside the Common API is an
    :class:`UnknownMessage`; a known kind without a required member raises
    :class:`~aioserin.exceptions.SerinProtocolError`."""
    doc = _obj(data, "stream message")
    t = _str(doc, "t", "stream message")
    n = _int(doc, "n", "stream message")
    when = time.monotonic() if received is None else received
    base: dict[str, Any] = {"t": t, "n": n, "raw": doc}
    what = "message"
    if t == "boundary":
        return BoundaryMessage(
            **base,
            phase=_str(doc, "phase", what),
            adm=_str(doc, "adm", what),
            adm_ms=_opt_int(doc, "adm_ms", what),
            bus=_str(doc, "bus", what),
            crev=_int(doc, "crev", what),
            received=when,
        )
    if t == "obs":
        seq = doc.get("seq")
        return ObsMessage(
            seq=seq if type(seq) is int and 0 <= seq < 1 << 64 else None,
            **base,
            unit=_int(doc, "unit", what),
            equipment_id=_int(doc, "equipment_id", what),
            key=_str(doc, "key", what),
            value=_str(doc, "value", what),
            age_us=_opt_int(doc, "age_us", what),
            freshness=Freshness(_str(doc, "freshness", what)),
            validity=Validity(_str(doc, "validity", what)),
            status=ObsStatus(_str(doc, "status", what)),
            received=when,
        )
    if t == "unit":
        cls = _str(doc, "cls", what)
        action = doc.get("climate_action")
        if cls == UnitClass.INDOOR:
            action = _opt_str(doc, "climate_action", what)
        return UnitMessage(
            **base,
            addr=_int(doc, "addr", what),
            equipment_id=_int(doc, "equipment_id", what),
            cls=cls,
            reach=Reach(_str(doc, "reach", what)),
            climate_action=action if isinstance(action, str) else None,
            crev=_int(doc, "crev", what),
        )
    if t == "zone":
        members = _list(doc, "members", what)
        equipment = _list(doc, "member_equipment", what)
        if not all(isinstance(a, int) for a in members + equipment):
            raise SerinProtocolError("message zone: members hold a non-integer")
        return ZoneMessage(
            **base,
            id=_str(doc, "id", what),
            name=_str(doc, "name", what),
            lead=_int(doc, "lead", what),
            shown=_int(doc, "shown", what),
            members=tuple(members),
            member_equipment=tuple(equipment),
            crev=_int(doc, "crev", what),
        )
    if t == "device":
        return DeviceMessage(
            **base,
            fw_version=_opt_str(doc, "fw_version", what),
            update=UpdateInfo.parse(_req(doc, "update", dict, what)),
        )
    if t == "cond":
        code = doc.get("fault_code")
        return CondMessage(
            **base,
            def_=_str(doc, "def", what),
            subject=_int(doc, "subject", what),
            state=_str(doc, "state", what),
            occurrence_id=_int(doc, "occurrence_id", what),
            fault_code=code if isinstance(code, str) else None,
            subject_kind=_str(doc, "subject_kind", what) if "subject_kind" in doc else None,
        )
    if t == "seen":
        return SeenMessage(**base, seen_seq=_int(doc, "seen_seq", what))
    if t in ("command", "refused"):
        zone_id = doc.get("zone_id")
        unit = doc.get("unit")
        confirmed = doc.get("confirmed")
        targeted = doc.get("targeted")
        return OutcomeMessage(
            **base,
            request_id=_str(doc, "request_id", what),
            kind=_str(doc, "kind", what),
            value=_value(doc, what),
            outcome=Outcome(_str(doc, "outcome", what)),
            ns_reason=_str(doc, "ns_reason", what),
            zone_id=zone_id if isinstance(zone_id, str) else None,
            unit=unit if isinstance(unit, int) and not isinstance(unit, bool) else None,
            confirmed=confirmed if isinstance(confirmed, int) else None,
            targeted=targeted if isinstance(targeted, int) else None,
        )
    return UnknownMessage(**base)


# ----- command results ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandResult:
    """A command's outcome, from the ``POST`` answer, the stream, or a read
    by id."""

    request_id: str
    outcome: Outcome
    ns_reason: str
    kind: str
    value: CommandValue
    zone_id: str | None = None
    unit: int | None = None
    confirmed: int | None = None
    targeted: int | None = None
    #: ``post`` (a ``200`` answer), ``stream``, or ``readback``.
    source: str = "stream"
    raw: JSON = field(default_factory=dict, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.CONFIRMED

    @property
    def category(self) -> NotSentCategory | None:
        """For ``not_sent``, what a user can do (contract 10.6)."""
        if self.outcome is not Outcome.NOT_SENT:
            return None
        return not_sent_category(self.ns_reason)

    @staticmethod
    def from_message(message: OutcomeMessage) -> CommandResult:
        return CommandResult(
            request_id=message.request_id,
            outcome=message.outcome,
            ns_reason=message.ns_reason,
            kind=message.kind,
            value=message.value,
            zone_id=message.zone_id,
            unit=message.unit,
            confirmed=message.confirmed,
            targeted=message.targeted,
            source="stream",
            raw=message.raw,
        )

    @staticmethod
    def from_document(
        doc: Any,
        *,
        source: str,
        kind: str,
        value: CommandValue,
        zone_id: str | None = None,
        unit: int | None = None,
    ) -> CommandResult:
        """A ``200`` answer or read-back. A unit command's document carries no
        ``kind``, ``value`` or counts (10.8); the request's fill them in."""
        body = _obj(doc, "command result")
        what = "command result"
        confirmed = body.get("confirmed")
        targeted = body.get("targeted")
        raw_value = body.get("value", value)
        result_value: CommandValue = raw_value if isinstance(raw_value, (str, dict)) else value
        body_zone = body.get("zone_id", zone_id)
        return CommandResult(
            request_id=_str(body, "request_id", what),
            outcome=Outcome(_str(body, "outcome", what)),
            ns_reason=_str(body, "ns_reason", what),
            kind=str(body.get("kind", kind)),
            value=result_value,
            zone_id=body_zone if isinstance(body_zone, str) else None,
            unit=unit,
            confirmed=confirmed if isinstance(confirmed, int) else None,
            targeted=targeted if isinstance(targeted, int) else None,
            source=source,
            raw=body,
        )


@dataclass(frozen=True, slots=True)
class MintedToken:
    """A token minted by the token flow (contract 5.2, step 3)."""

    name: str
    value: str = field(repr=False)
    scopes: str


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """What ``GET /api/v1/common`` without a credential said (contract 4.3)."""

    auth: AuthMode
    #: The document, in mode ``none``.
    common: CommonDocument | None = None
