"""Native filter sign reset results as real Home Assistant event triggers."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import Mock, patch

import pytest
from aioserin import CommandResult, Event, EventType, Outcome, SerinCommandTimeoutError
from custom_components.serin.const import DOMAIN
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import trigger
from pytest_homeassistant.common import MockConfigEntry

from serin_mock import RunningMock

from .conftest import HUB_ID, drop_stream, mock_hook, pass_grace, setup_entry, wait_for

EVENT_ID = "event.example_house_filter_sign_reset"
BUTTON_ID = "button.kitchen_reset_filter_sign"


async def press(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: BUTTON_ID}, blocking=True
    )


async def test_disabled_by_default(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Five supported buttons share one opt-in event. The button and sign work without it."""
    for addr, unit in hub.controller.units.items():
        if addr not in (1, 2, 3, 4, 7):
            unit.obs.pop("filter_sign", None)
    await setup_entry(hass, hub_entry)
    entries = er.async_entries_for_config_entry(entity_registry, hub_entry.entry_id)
    assert len([e for e in entries if e.domain == Platform.BUTTON]) == 5
    (event,) = [e for e in entries if e.domain == Platform.EVENT]
    assert event.entity_id == EVENT_ID
    assert event.disabled_by == er.RegistryEntryDisabler.INTEGRATION
    assert event.device_id == hub_entry.runtime_data.controller_device
    assert event.original_device_class is None
    await press(hass)
    await wait_for(lambda: hass.states.is_state("binary_sensor.kitchen_filter", STATE_OFF))
    assert hass.states.get(EVENT_ID) is None


async def test_first_supported_reset(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A controller that gains its first reset offers the event then."""
    for unit in hub.controller.units.values():
        unit.obs.pop("filter_sign", None)
    await setup_entry(hass, hub_entry)
    assert entity_registry.async_get(EVENT_ID) is None
    await mock_hook(hub, "obs", {"unit": 4, "key": "filter_sign", "value": "ON"})
    await wait_for(lambda: entity_registry.async_get(EVENT_ID) is not None)
    assert hass.states.get(EVENT_ID) is None


@pytest.fixture
async def received(
    hass: HomeAssistant, hub_entry: MockConfigEntry, entity_registry: er.EntityRegistry
) -> AsyncIterator[list[State]]:
    """Enable the controller event and observe HA's Event received trigger."""
    entity_registry.async_get_or_create(
        Platform.EVENT,
        DOMAIN,
        f"{HUB_ID}_filter_sign_reset",
        config_entry=hub_entry,
        suggested_object_id="example_house_filter_sign_reset",
    )
    await setup_entry(hass, hub_entry)
    assert hass.states.is_state(EVENT_ID, STATE_UNKNOWN)
    states: list[State] = []

    async def capture(variables: dict[str, Any], context: Context | None = None) -> None:
        states.append(variables["trigger"]["to_state"])

    config = await trigger.async_validate_trigger_config(
        hass,
        [
            {
                "platform": "event.received",
                "target": {"entity_id": [EVENT_ID]},
                "options": {"event_type": ["confirmed", "not_sent", "unconfirmed"]},
            }
        ],
    )
    remove = await trigger.async_initialize_triggers(
        hass, config, capture, "automation", "reset test", Mock()
    )
    assert remove is not None
    try:
        yield states
    finally:
        remove()


async def test_confirmed(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry, received: list[State]
) -> None:
    """A repeated press counts twice. A duplicated command and a replay add no events."""
    await press(hass)
    await press(hass)
    await wait_for(lambda: len(received) == 2)
    assert received[0].state != received[1].state
    for state in received:
        assert state.attributes["event_type"] == "confirmed"
        assert state.attributes["unit_key"] == "u4"
        assert state.attributes["unit_name"] == "Kitchen"
        assert "request_id" not in state.attributes
    assert len(hub.controller.records) == 2
    record = next(iter(hub.controller.records.values()))
    hub.controller.publish(hub.controller.outcome_message("command", record))
    hub.controller.set_reading(4, "filter_sign", "ON")
    await wait_for(lambda: hass.states.is_state("binary_sensor.kitchen_filter", STATE_ON))
    await drop_stream(hub, hub_entry)
    await wait_for(lambda: hub_entry.runtime_data.controller.available)
    await hass.async_block_till_done()
    assert len(received) == 2


@pytest.mark.parametrize(
    ("outcome", "error"),
    [("not_sent", "not_sent_unsupported"), ("unconfirmed", "command_unconfirmed")],
)
async def test_failure(
    hass: HomeAssistant, hub: RunningMock, received: list[State], outcome: str, error: str
) -> None:
    """A terminal failure both triggers once and reaches the caller as the button error."""
    if outcome == "not_sent":
        # The controller loses support between validation and execution.
        del hub.controller.units[4].obs["filter_sign"]
    else:
        hub.controller.unconfirm_next = True
    with pytest.raises(HomeAssistantError) as caught:
        await press(hass)
    assert caught.value.translation_key == error
    await hass.async_block_till_done()
    assert [state.attributes["event_type"] for state in received] == [outcome]


def result(outcome: Outcome = Outcome.CONFIRMED) -> CommandResult:
    return CommandResult(
        request_id="private",
        outcome=outcome,
        ns_reason="none",
        kind="filter_reset",
        value="confirmed",
        unit=4,
        source="readback",
    )


async def test_no_terminal_result(hass: HomeAssistant, received: list[State]) -> None:
    with patch(
        "aioserin.SerinController.filter_reset",
        side_effect=[SerinCommandTimeoutError("timeout"), result(Outcome.UNKNOWN)],
    ):
        for error in ("command_timeout", "command_failed"):
            with pytest.raises(HomeAssistantError) as caught:
                await press(hass)
            assert caught.value.translation_key == error
    await hass.async_block_till_done()
    assert received == []


async def test_readback_during_reconnect(
    hass: HomeAssistant,
    hub_entry: MockConfigEntry,
    received: list[State],
    device_registry: dr.DeviceRegistry,
) -> None:
    """A result recovered while the stream is lost for longer than its grace
    fires after the available baseline, once."""
    coordinator = hub_entry.runtime_data
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, coordinator.data.topology.units[4]), hub_entry.entry_id
    )
    assert device is not None
    device_registry.async_update_device(device.id, name_by_user="Kitchen east")

    async def recover(addr: int, *, check: bool) -> CommandResult:
        assert addr == 4
        assert not check
        device_registry.async_update_device(device.id, name_by_user="Kitchen west")
        coordinator._on_event(Event(EventType.DISCONNECTED))
        await pass_grace(hass)
        return result()

    with patch("aioserin.SerinController.filter_reset", side_effect=recover):
        await press(hass)
    assert hass.states.is_state(EVENT_ID, STATE_UNAVAILABLE)
    assert received == []
    coordinator._on_event(Event(EventType.SYNCED))
    await hass.async_block_till_done()
    assert [state.attributes["event_type"] for state in received] == ["confirmed"]
    assert received[0].attributes["unit_name"] == "Kitchen east"
    coordinator._on_event(Event(EventType.DISCONNECTED))
    coordinator._on_event(Event(EventType.SYNCED))
    await hass.async_block_till_done()
    assert len(received) == 1


async def test_unloaded(
    hass: HomeAssistant, hub_entry: MockConfigEntry, received: list[State]
) -> None:
    """A result that resolves after unload has no listener."""
    pending = asyncio.Event()
    finish = asyncio.Event()

    async def recover(addr: int, *, check: bool) -> CommandResult:
        pending.set()
        await finish.wait()
        return result()

    with patch("aioserin.SerinController.filter_reset", side_effect=recover):
        task = hass.async_create_task(press(hass))
        async with asyncio.timeout(5):
            await pending.wait()
            assert await hass.config_entries.async_unload(hub_entry.entry_id)
            finish.set()
            await task
    await hass.async_block_till_done()
    assert received == []
