"""Described readings (contract 7.7): the models, their lenient reading
(N11), and the stream's state against the mock."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import aiohttp

from aioserin import (
    READING_KEYS,
    CommonDocument,
    DescribedReading,
    EventType,
    ObsMessage,
    Quantity,
    ReadingDescription,
    ReadingKind,
    SerinClient,
    UnitReading,
)
from serin_mock import RunningMock
from support import ControllerFactory, hook

WIRE = Path(__file__).resolve().parents[3] / "fixtures" / "wire"


def wire_common(name: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads((WIRE / name / "common.json").read_text())
    return doc


def test_hub_descriptions_and_unit_lists() -> None:
    common = CommonDocument.parse(wire_common("hub"))
    assert len(common.readings) == 28
    pressure = common.readings["pressure_high"]
    assert pressure == ReadingDescription(
        key="pressure_high",
        name="High pressure",
        kind=ReadingKind.NUMBER,
        unit="MPa",
        quantity=Quantity.PRESSURE,
        quantity_word="pressure",
    )
    # A quantity word this library does not know is number or text by kind.
    duty = common.readings["comp_duty"]
    assert (duty.quantity, duty.quantity_word) == (Quantity.NUMBER, "duty_cycle")
    assert common.readings["defrost"].kind is ReadingKind.ONOFF
    assert common.readings["op_stage"].kind is ReadingKind.ENUM

    north = common.units[51]
    assert UnitReading("lev1", polled=False) in north.readings
    assert common.units[6].readings == ()  # a unit with none
    described = common.described(51)
    assert described[0] == DescribedReading(common.readings["compressor_hz"], polled=True)
    assert described[0].key == "compressor_hz"
    assert [d.key for d in common.described(1)] == [
        "power",
        "mode",
        "target_temp",
        "fan",
        "vane",
        "hvane",
        "intake_temp",
        "pipe_temp",
        "liquid_pipe_temp",
        "remote_temp",
    ]
    assert common.described(99) == ()
    # Named keys may be listed (7.7 rule 2), the command kinds' keys too.
    assert {"power", "mode", "target_temp", "fan", "vane", "hvane"} <= set(common.readings)
    assert READING_KEYS & set(common.readings) >= {"intake_temp", "compressor_hz", "power"}


def test_unit_label_override() -> None:
    """A unit's name and presentation never leak to another unit sharing the key."""
    doc = wire_common("hub")
    top = next(d for d in doc["readings"] if d["key"] == "pipe_temp")
    top["name"] = "Pipe temperature"
    indoor = next(u for u in doc["units"] if u["addr"] == 1)
    outdoor = next(u for u in doc["units"] if u["addr"] == 51)
    indoor["readings"] = [
        {
            "key": "pipe_temp",
            "polled": True,
            "name": "Gas pipe temperature",
            "presentation": "normal",
        }
    ]
    context = {
        "key": "pipe_temp",
        "polled": True,
        "name": "Liquid pipe temperature",
        "presentation": "conditional",
        "poll_controlled": True,
    }
    outdoor["readings"] = [context]
    common = CommonDocument.parse(doc)
    assert common.described(1)[0].description.name == "Gas pipe temperature"
    assert common.described(51)[0].description.name == "Liquid pipe temperature"
    assert common.readings["pipe_temp"].name == "Pipe temperature"
    assert common.units[1].readings[0].presentation == "normal"
    assert common.described(51)[0].presentation == "conditional"
    assert common.described(51)[0].polled
    assert common.described(51)[0].poll_controlled
    assert not common.described(1)[0].poll_controlled
    context["polled"] = None
    assert not CommonDocument.parse(doc).described(51)[0].poll_controlled
    context["polled"] = False
    assert CommonDocument.parse(doc).described(51)[0].poll_controlled
    context["poll_controlled"] = 1
    assert not CommonDocument.parse(doc).described(51)[0].poll_controlled
    del context["name"]
    context["presentation"] = "service_only"
    unnamed = CommonDocument.parse(doc).described(51)[0]
    assert unnamed.description.name == "Pipe temperature"
    assert unnamed.presentation == "service_only"
    bad_overrides: tuple[object, ...] = ("", "   ", None, 7, {}, [])
    for bad in bad_overrides:
        context["name"] = bad
        context["presentation"] = bad
        fallback = CommonDocument.parse(doc).described(51)[0]
        assert fallback.description.name == "Pipe temperature"
        assert fallback.presentation is None


def test_power_report_role() -> None:
    doc = wire_common("hub")
    unit = doc["units"][0]
    data = {"key": "operation_on", "polled": True}
    unit["readings"] = [data]
    for role in (None, 42, "future", "power_report"):
        data["role"] = role
        parsed = CommonDocument.parse(doc).units[1].readings[0]
        assert parsed.role == ("power_report" if role == "power_report" else None)


def test_running_role_is_per_unit() -> None:
    doc = wire_common("hub")
    outdoor = next(u for u in doc["units"] if u["addr"] == 51)
    field = {"key": "pump_active", "polled": True, "role": "running"}
    outdoor["readings"] = [field]
    sibling = next(u for u in doc["units"] if u["addr"] == 52)
    sibling["readings"] = [{**field, "role": "other"}]
    doc["readings"].append(
        {
            "key": "pump_active",
            "name": "Pump running",
            "kind": "onoff",
            "unit": "",
            "quantity": "boolean",
        }
    )
    common = CommonDocument.parse(doc)
    assert common.described(51)[0].role == "running"
    assert common.described(52)[0].role is None


def test_a_controller_that_sends_none_has_none() -> None:
    common = CommonDocument.parse(wire_common("single"))
    assert common.readings == {}
    assert common.units[1].readings == ()
    assert common.described(1) == ()


def test_malformed_readings_are_skipped_not_fatal() -> None:
    """N11: element by element; a malformed member never fails the read."""
    doc = wire_common("hub")
    broken = copy.deepcopy(doc)
    broken["readings"] = [
        "not an object",
        {"key": "", "name": "Empty key", "kind": "number", "unit": "", "quantity": "number"},
        {"key": "no_name", "kind": "number", "unit": "", "quantity": "number"},
        {"key": "no_kind", "name": "No kind", "unit": "", "quantity": "number"},
        {"key": "odd", "name": "Odd", "kind": "gauge", "unit": 3},
        {"key": "flag", "name": "Flag", "kind": "onoff", "unit": "", "quantity": "lamp"},
        {"key": "flag", "name": "Again", "kind": "text", "unit": "", "quantity": "text"},
    ]
    north = next(u for u in broken["units"] if u["addr"] == 51)
    north["readings"] = [
        {"key": "flag", "polled": "yes"},
        {"key": "flag", "polled": True},
        {"key": "odd", "polled": True},
        {"key": "ghost", "polled": True},
        {"polled": True},
        7,
    ]
    next(u for u in broken["units"] if u["addr"] == 52)["readings"] = {"not": "a list"}
    common = CommonDocument.parse(broken)
    assert set(common.readings) == {"odd", "flag"}
    odd = common.readings["odd"]
    assert (odd.kind, odd.unit, odd.quantity, odd.quantity_word) == (
        ReadingKind.UNKNOWN,
        "",
        Quantity.TEXT,
        "",
    )
    flag = common.readings["flag"]
    assert (flag.name, flag.quantity) == ("Flag", Quantity.BOOLEAN)
    assert common.units[51].readings == (
        UnitReading("flag", polled=False),
        UnitReading("odd", polled=True),
        UnitReading("ghost", polled=True),
    )
    assert [d.key for d in common.described(51)] == ["flag", "odd"]  # no "ghost"
    assert common.units[52].readings == ()

    broken["readings"] = "not a list"
    assert CommonDocument.parse(broken).readings == {}


async def test_state_keeps_described_readings_and_follows_the_lists(
    session: aiohttp.ClientSession,
    hub: RunningMock,
    hub_client: SerinClient,
    make_controller: ControllerFactory,
) -> None:
    controller, events = await make_controller(hub_client)
    assert controller.common is not None
    reading = controller.state.reading(51, "pressure_high")
    assert isinstance(reading, ObsMessage)
    assert reading.number is not None
    assert str(reading.number) == "2.71"
    assert not reading.known  # not a named key
    assert controller.state.reading(51, "oil_recovery") is None  # no value yet

    start = len(events.events)
    await hook(session, hub, "obs", {"unit": 51, "key": "superheat", "value": "20.5"})
    await events.wait_for(
        lambda e: isinstance(e.message, ObsMessage) and e.message.key == "superheat",
        start=start,
    )
    superheat = controller.state.reading(51, "superheat")
    assert superheat is not None
    assert superheat.value == "20.5"

    start = len(events.events)
    await hook(session, hub, "reading/polled", {"unit": 51, "key": "lev1", "polled": True})
    await events.wait_for(lambda e: e.type is EventType.COMMON, start=start)
    assert UnitReading("lev1", polled=True) in controller.common.units[51].readings

    start = len(events.events)
    description = {"name": "Gas pipe temperature", "kind": "number", "unit": "°C",
                   "quantity": "temperature"}  # fmt: skip
    await hook(
        session,
        hub,
        "reading/add",
        {"unit": 4, "key": "gas_pipe_temp", "polled": False, "description": description},
    )
    await events.wait_for(lambda e: e.type is EventType.COMMON, start=start)
    assert controller.common.readings["gas_pipe_temp"].quantity is Quantity.TEMPERATURE
    assert controller.common.described(4)[-1] == DescribedReading(
        controller.common.readings["gas_pipe_temp"], polled=False
    )
