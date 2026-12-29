"""Every translation key the integration names has an English text."""

import ast
import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

FOLDER = Path(__file__).parents[3] / "custom_components" / "serin"
TEXTS = json.loads((FOLDER / "translations" / "en.json").read_text(encoding="utf-8"))


def literal_keys(argument: str) -> set[str]:
    """String constants passed as ``argument=`` anywhere in the integration."""
    found: set[str] = set()
    for path in FOLDER.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.keyword)
                and node.arg == argument
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                found.add(node.value.value)
    return found


def entity_and_device_keys() -> set[str]:
    keys = set(TEXTS["device"])
    for platform in TEXTS["entity"].values():
        keys.update(platform)
    return keys


def test_every_key_has_a_text() -> None:
    known = set(TEXTS["exceptions"]) | set(TEXTS["issues"]) | entity_and_device_keys()
    missing = literal_keys("translation_key") - known
    assert not missing
    reasons = (
        literal_keys("reason") - set(TEXTS["config"]["abort"]) - set(TEXTS["options"]["abort"])
    )
    assert not reasons


@pytest.mark.parametrize(
    "reason", ["bad_arg", "outside_limit", "unsupported", "listen_only", "fault", "retry"]
)
def test_not_sent_reasons_have_texts(reason: str) -> None:
    """The not_sent reasons of contract 10.6 that name their own text."""
    assert f"not_sent_{reason}" in TEXTS["exceptions"]


async def test_home_assistant_loads_the_texts(hass: HomeAssistant) -> None:
    texts = await async_get_translations(hass, "en", "exceptions", ["serin"])
    assert texts["component.serin.exceptions.command_unconfirmed.message"]


async def test_entity_labels(hass: HomeAssistant) -> None:
    """The English equipment labels and control words served by HA."""
    texts = await async_get_translations(hass, "en", "entity", ["serin"])
    labels = {
        "binary_sensor.bus_down.name": "Bus down",
        "binary_sensor.bus_degraded.name": "Bus errors",
        "binary_sensor.state_persist_failed.name": "Device storage error",
        "binary_sensor.ctl_addr_occupied.name": "Controller address in use",
        "binary_sensor.group_map_changed.name": "Group map changed",
        "binary_sensor.unit_unreachable.name": "Unit unreachable",
        "binary_sensor.unit_fault_recorded.name": "Recorded fault",
        "binary_sensor.filter.name": "Filter",
        "binary_sensor.power_report.name": "Power (status report)",
        "binary_sensor.running.name": "Running",
        "button.filter_reset.name": "Reset filter sign",
        "sensor.room_temperature.name": "Room temperature",
        "sensor.outdoor_temperature.name": "Outdoor air temperature",
        "sensor.compressor_frequency.name": "Compressor frequency",
        "sensor.wifi_signal.name": "Wi-Fi signal",
        "sensor.last_restart.name": "Last restart",
        "sensor.restart_reason.name": "Restart reason",
        "sensor.restart_reason.state.task_wdt": "Task watchdog",
        "climate.zone.state_attributes.fan_mode.state.mid_high": "Medium high",
        "climate.zone.state_attributes.swing_mode.state.pos1": "Ceiling",
        "climate.zone.state_attributes.swing_mode.state.pos2": "High",
        "climate.zone.state_attributes.swing_mode.state.pos3": "Middle",
        "climate.zone.state_attributes.swing_mode.state.pos4": "Low",
        "climate.zone.state_attributes.swing_mode.state.pos5": "Floor",
        "climate.zone.state_attributes.swing_horizontal_mode.state.stopped": "Stopped",
    }
    for key, label in labels.items():
        assert texts[f"component.serin.entity.{key}"] == label


async def test_stage_captions(hass: HomeAssistant) -> None:
    """Only speed captions change in each zone variant. Keep vane translations and icons."""
    texts = await async_get_translations(hass, "en", "entity", ["serin"])
    climate = TEXTS["entity"]["climate"]
    icons = json.loads((FOLDER / "icons.json").read_text(encoding="utf-8"))["entity"]["climate"]
    for variant, speeds in {
        "zone_three_speed": {"low": "Low", "mid_high": "Med", "high": "High"},
        "zone_four_speed": {"low": "Low", "mid_low": "Med", "mid_high": "High", "high": "Max"},
    }.items():
        for word, label in speeds.items():
            key = f"component.serin.entity.climate.{variant}.state_attributes.fan_mode.state.{word}"
            assert texts[key] == label
        for vane in ("swing_mode", "swing_horizontal_mode"):
            assert (
                climate[variant]["state_attributes"][vane]
                == climate["zone"]["state_attributes"][vane]
            )
        assert icons[variant] == icons["zone"]


def test_every_restart_reason_has_a_text() -> None:
    """Each state the restart reason sensor can take (contract 6.1)."""
    from custom_components.serin.sensor import HEALTH_SENSORS

    description = next(d for d in HEALTH_SENSORS if d.key == "restart_reason")
    assert description.options
    assert set(TEXTS["entity"]["sensor"]["restart_reason"]["state"]) == set(description.options)
