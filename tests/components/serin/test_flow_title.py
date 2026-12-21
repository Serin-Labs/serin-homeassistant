"""Every flow that can show a card on Devices & services has a title that
renders: its ``title_placeholders`` hold every key of ``flow_title``. The
frontend shows a formatjs error in place of a title with a missing value,
and the integration's name when a flow has no placeholders at all."""

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from string import Formatter
from typing import Any
from unittest.mock import patch

import pytest
from aioserin import AuthMode
from custom_components.serin.const import DOMAIN
from custom_components.serin.search import FoundController
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_USER, SOURCE_ZEROCONF
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from serin_mock import RunningMock

from .conftest import HUB_ID
from .test_config_flow import dhcp_info, zeroconf_info

pytestmark = pytest.mark.usefixtures("port_of")

TEXTS = json.loads(
    (Path(__file__).parents[3] / "custom_components/serin/translations/en.json").read_text(
        encoding="utf-8"
    )
)
FLOW_TITLE: str = TEXTS["config"]["flow_title"]


def template_keys() -> set[str]:
    """The placeholders ``flow_title`` names, read from the text itself."""
    return {field for _, field, _, _ in Formatter().parse(FLOW_TITLE) if field}


def card_title(hass: HomeAssistant) -> str:
    """The title of the one Serin flow in progress, as the frontend makes it:
    the integration's name without placeholders, else ``flow_title`` with
    them; a missing key fails here."""
    [flow] = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    placeholders: dict[str, str] = dict(flow["context"].get("title_placeholders") or {})
    if not placeholders:
        return "Serin"
    missing = template_keys() - set(placeholders)
    assert not missing, f"{flow['context']['source']} flow lacks {missing}"
    return FLOW_TITLE.format(**placeholders)


async def zeroconf_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del single
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )


async def dhcp_token_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del single
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )


async def dhcp_none_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del hub
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(single)
        )


async def pick_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del single
    found = [FoundController(HUB_ID, "Plant room", hub.host, AuthMode.TOKEN)]
    with patch("custom_components.serin.config_flow.async_find_controllers", return_value=found):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    await hass.config_entries.flow.async_configure(result["flow_id"], {"controller": HUB_ID})


async def user_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del hub, single
    await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


async def reauth_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del single
    entry = hub_entry_of(hass, hub)
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()


async def reconfigure_flow(hass: HomeAssistant, hub: RunningMock, single: RunningMock) -> None:
    del single
    await hub_entry_of(hass, hub).start_reconfigure_flow(hass)


def hub_entry_of(hass: HomeAssistant, hub: RunningMock) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, title="Example House", unique_id=HUB_ID, data={"host": hub.host}
    )
    entry.add_to_hass(hass)
    return entry


type Start = Callable[[HomeAssistant, RunningMock, RunningMock], Awaitable[None]]


@pytest.mark.parametrize(
    ("start", "title"),
    [
        (zeroconf_flow, "Serin"),  # the announced instance name
        (dhcp_token_flow, "{host}"),  # mode token names nobody before a token
        (dhcp_none_flow, "{single_name}"),
        (pick_flow, "Plant room"),
        (user_flow, "Serin"),  # no placeholders: the integration's name
        (reauth_flow, "Example House"),
        (reconfigure_flow, "Example House"),
    ],
)
async def test_card_title_renders(
    hass: HomeAssistant, hub: RunningMock, single: RunningMock, start: Start, title: str
) -> None:
    await start(hass, hub, single)
    expected = title.format(host=hub.host, single_name=single.controller.name)
    assert card_title(hass) == expected


def test_template_has_keys() -> None:
    """The check above compares against the template's keys; it has some."""
    assert template_keys()


def test_card_title_check_fails_on_a_missing_key(hass: HomeAssistant) -> None:
    """The check itself: a flow whose placeholders lack a template key fails."""
    flow: dict[str, Any] = {"context": {"source": "reauth", "title_placeholders": {"host": "x"}}}
    with (
        patch.object(hass.config_entries.flow, "async_progress_by_handler", return_value=[flow]),
        pytest.raises(AssertionError, match="lacks"),
    ):
        card_title(hass)
