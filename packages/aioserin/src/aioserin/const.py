"""Words and numbers of the Serin Common API, version 1."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

#: The Common API version this library is written to (contract section 3).
COMMON_API_VERSION: Final = 1
#: The WebSocket subprotocol of the stream (contract 9.1).
SUBPROTOCOL: Final = "serin.v1"
DEFAULT_PORT: Final = 80

#: The scopes a client of this API asks for (contract 5.1).
TOKEN_SCOPES: Final = "read respond control"

#: A boundary at least every 30 s; 75 s without one means a dead stream (S18).
HEARTBEAT_TIMEOUT_S: Final = 75.0
#: A zone command finishes within 20 s; a client waits 25 s (contract 10.6).
OUTCOME_TIMEOUT_S: Final = 25.0
#: The wait before the one retry of a ``409 command-busy`` (contract 10.6).
BUSY_RETRY_S: Final = 5.0
#: The kept time of the controller's last start is worked out again once a
#: new read's is later by more than this plus ``START_DRIFT`` of the uptime
#: (contract 6.1).
START_TOLERANCE_S: Final = 60.0
#: How far the controller's uptime counter and the client's clock may run
#: apart, as a share of the uptime, before it counts as a new start: one
#: part in a thousand, many times the error of a crystal (contract 6.1).
START_DRIFT: Final = 0.001


class AuthMode(StrEnum):
    """The authentication mode (contract section 5)."""

    TOKEN = "token"
    NONE = "none"


class UnitClass(StrEnum):
    INDOOR = "I"
    OUTDOOR = "O"
    UNCLASSIFIED = ""


class Reach(StrEnum):
    REACHABLE = "reachable"
    UNREACHABLE = "unreachable"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> Reach:
        return cls.UNKNOWN


class Freshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> Freshness:
        return cls.UNKNOWN


class Validity(StrEnum):
    VALID = "valid"
    SUSPECT = "suspect"
    INVALID = "invalid"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> Validity:
        return cls.UNKNOWN


class ObsStatus(StrEnum):
    DOWN = "down"
    UNKNOWN = "unknown"
    STALE = "stale"
    OK = "ok"

    @classmethod
    def _missing_(cls, value: object) -> ObsStatus:
        return cls.UNKNOWN


class UpdateState(StrEnum):
    UNKNOWN = "unknown"
    CURRENT = "current"
    AVAILABLE = "available"

    @classmethod
    def _missing_(cls, value: object) -> UpdateState:
        return cls.UNKNOWN


class ResetReason(StrEnum):
    """Why the controller last started (contract 6.1). A word this library
    does not know is ``UNKNOWN``."""

    POWER_ON = "poweron"
    EXTERNAL = "ext"
    SOFTWARE = "sw"
    PANIC = "panic"
    INTERRUPT_WATCHDOG = "int_wdt"
    TASK_WATCHDOG = "task_wdt"
    WATCHDOG = "wdt"
    BROWNOUT = "brownout"
    POWER_GLITCH = "pwr_glitch"
    CPU_LOCKUP = "cpu_lockup"
    DEEP_SLEEP = "deepsleep"
    SDIO = "sdio"
    USB = "usb"
    JTAG = "jtag"
    EFUSE = "efuse"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> ResetReason:
        return cls.UNKNOWN


class IssueState(StrEnum):
    PRESENT = "present"
    CLEARED = "cleared"


class Outcome(StrEnum):
    CONFIRMED = "confirmed"
    UNCONFIRMED = "unconfirmed"
    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> Outcome:
        return cls.UNKNOWN


class NotSentCategory(StrEnum):
    """What a user can do about a ``not_sent`` outcome (contract 10.6, S27)."""

    #: ``bad_arg``, ``outside_limit``, ``unsupported``: a value the target cannot take.
    INVALID = "invalid"
    #: ``listen_only``, ``fault``: the controller's state; a retry will not help.
    CONTROLLER = "controller"
    #: everything else, including words this library does not know: try again.
    RETRY = "retry"


NS_INVALID: Final = frozenset({"bad_arg", "outside_limit", "unsupported"})
NS_CONTROLLER: Final = frozenset({"listen_only", "fault"})


def not_sent_category(reason: str) -> NotSentCategory:
    """The category of an ``ns_reason`` word; an unknown word is ``RETRY``."""
    if reason in NS_INVALID:
        return NotSentCategory.INVALID
    if reason in NS_CONTROLLER:
        return NotSentCategory.CONTROLLER
    return NotSentCategory.RETRY


class Kind(StrEnum):
    """Command kinds (contract 7.5)."""

    POWER = "power"
    MODE = "mode"
    SETPOINT = "setpoint"
    SETPOINT_BAND = "setpoint_band"
    FAN = "fan"
    VANE = "vane"
    HVANE = "hvane"
    FILTER_RESET = "filter_reset"


#: The zone command kinds; ``filter_reset`` is a unit command (R3).
ZONE_KINDS: Final = frozenset(
    {Kind.POWER, Kind.MODE, Kind.SETPOINT, Kind.SETPOINT_BAND, Kind.FAN, Kind.VANE, Kind.HVANE}
)

#: The words of each enumerated kind, in the contract's order (7.5).
KIND_WORDS: Final[dict[str, tuple[str, ...]]] = {
    "power": ("on", "off"),
    "mode": ("cool", "heat", "dry", "fan", "auto"),
    "fan": ("quiet", "low", "mid_low", "mid_high", "high", "auto"),
    "vane": ("auto", "pos1", "pos2", "pos3", "pos4", "pos5", "swing"),
    "hvane": ("stopped", "far_left", "left", "center", "right", "far_right", "split", "swing"),
    "filter_reset": ("confirmed",),
}

#: Modes that take a setpoint (contract S10); ``fan`` never does (R6).
SETPOINT_MODES: Final = ("cool", "heat", "dry", "auto")

#: The ``mode`` reading's words; ``auto_heat`` and ``auto_cool`` are ``auto``.
MODE_READING_WORDS: Final = ("cool", "heat", "dry", "fan", "auto", "auto_heat", "auto_cool")

#: The live ``climate_action`` words (contract 8.1).
CLIMATE_ACTIONS: Final = (
    "off",
    "idle",
    "heating",
    "cooling",
    "drying",
    "fan",
    "preheating",
    "defrosting",
)


class ReadingKey(StrEnum):
    """The reading keys of the Common API (contract section 8). A controller
    may send others; a client ignores them."""

    POWER = "power"
    MODE = "mode"
    TARGET_TEMP = "target_temp"
    TARGET_TEMP_HEAT = "target_temp_heat"
    TARGET_TEMP_COOL = "target_temp_cool"
    FAN = "fan"
    VANE = "vane"
    HVANE = "hvane"
    INTAKE_TEMP = "intake_temp"
    OPERATION_ON = "operation_on"
    FAULT = "fault"
    FILTER_SIGN = "filter_sign"
    AMBIENT_TEMP = "ambient_temp"
    COMPRESSOR_HZ = "compressor_hz"
    POWER_W = "power_w"
    ENERGY_KWH = "energy_kwh"


READING_KEYS: Final = frozenset(k.value for k in ReadingKey)


class ReadingKind(StrEnum):
    """A described reading's ``kind`` (contract 7.7)."""

    NUMBER = "number"
    ONOFF = "onoff"
    ENUM = "enum"
    TEXT = "text"
    #: A word this library does not know; a client shows the value as text.
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> ReadingKind:
        return cls.UNKNOWN


class Quantity(StrEnum):
    """What a described reading measures (contract 7.7). A word this library
    does not know is :attr:`NUMBER` for a ``number`` reading and
    :attr:`TEXT` otherwise (:attr:`BOOLEAN` for ``onoff``)."""

    ROOM_TEMPERATURE = "room_temperature"
    TEMPERATURE = "temperature"
    TEMPERATURE_DELTA = "temperature_delta"
    FREQUENCY = "frequency"
    VOLTAGE = "voltage"
    CURRENT = "current"
    PRESSURE = "pressure"
    PERCENT = "percent"
    PULSE = "pulse"
    STEP = "step"
    NUMBER = "number"
    BOOLEAN = "boolean"
    TEXT = "text"


class IssueDef(StrEnum):
    """The issue definitions of the Common API (contract 11.1)."""

    BUS_DOWN = "bus_down"
    BUS_DEGRADED = "bus_degraded"
    STATE_PERSIST_FAILED = "state_persist_failed"
    CTL_ADDR_OCCUPIED = "ctl_addr_occupied"
    GROUP_MAP_CHANGED = "group_map_changed"
    UNIT_UNREACHABLE = "unit_unreachable"
    UNIT_FAULT_RECORDED = "unit_fault_recorded"


ISSUE_DEFS: Final = frozenset(d.value for d in IssueDef)
CONTROLLER_ISSUES: Final = frozenset(
    {
        IssueDef.BUS_DOWN.value,
        IssueDef.BUS_DEGRADED.value,
        IssueDef.STATE_PERSIST_FAILED.value,
        IssueDef.CTL_ADDR_OCCUPIED.value,
        IssueDef.GROUP_MAP_CHANGED.value,
    }
)

#: Stream close codes (contract 9.2).
CLOSE_AUTHENTICATION_REQUIRED: Final = 4002
CLOSE_INSUFFICIENT_SCOPE: Final = 4003
CLOSE_TRY_AGAIN_LATER: Final = 1013
CLOSE_ABNORMAL: Final = 1006
