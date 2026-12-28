"""Tests of the config flow: against the mock controller on loopback, and
with patched library calls for the errors the mock does not make."""

from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aioserin import (
    AuthMode,
    SerinBadCredentialsError,
    SerinConnectionError,
    SerinDraftVersionError,
    SerinError,
    SerinHostNotRecognizedError,
    SerinIdentityMismatchError,
    SerinNotCommonApiError,
    SerinRateLimitedError,
    SerinTokenNameInUseError,
    SerinTokenStoreFullError,
    SerinUnavailableError,
    SerinVersionError,
    token_name_for,
)
from custom_components.serin.const import DOMAIN
from custom_components.serin.search import FoundController
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_USER,
    SOURCE_ZEROCONF,
    ConfigEntryState,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import instance_id
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from serin_mock import RunningMock

from .conftest import HUB_ID, HUB_PASSWORD, SINGLE_ID, MockFactory, mock_hook, setup_entry

pytestmark = pytest.mark.usefixtures("port_of")

CLIENT = "custom_components.serin.config_flow.SerinClient"
MAC = "02:00:5e:00:53:01"


def zeroconf_info(mock: RunningMock, **txt: str | None) -> ZeroconfServiceInfo:
    """What zeroconf reports of the mock, with TXT keys changed or removed."""
    properties = mock.controller.txt()
    for key, value in txt.items():
        if value is None:
            properties.pop(key, None)
        else:
            properties[key] = value
    return ZeroconfServiceInfo(
        ip_address=ip_address(mock.host),
        ip_addresses=[ip_address("fe80::1"), ip_address(mock.host)],
        hostname="serin-c0f1.local.",
        name="Serin._http._tcp.local.",
        port=mock.port,
        type="_http._tcp.local.",
        properties=properties,
    )


def dhcp_info(mock: RunningMock, mac: str = MAC) -> DhcpServiceInfo:
    return DhcpServiceInfo(ip=mock.host, hostname="serin-c0f1", macaddress=mac.replace(":", ""))


async def token_names(hass: HomeAssistant, mock: RunningMock) -> set[str]:
    del hass
    return set(mock.server.auth.tokens)


async def our_token_name(hass: HomeAssistant) -> str:
    return token_name_for(await instance_id.async_get(hass))


# ----- user ------------------------------------------------------------------


async def test_user_token_mode(hass: HomeAssistant, hub: RunningMock) -> None:
    """The password is asked once, exchanged for a token, and not kept."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: f" {hub.host} "}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "auth"
    assert result["errors"] == {}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: "not-the-password"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Example House"
    assert result["result"].unique_id == HUB_ID
    data = result["data"]
    assert data[CONF_HOST] == hub.host
    assert data[CONF_PORT] == hub.port
    assert data[CONF_TOKEN]
    assert CONF_PASSWORD not in data
    assert await token_names(hass, hub) == {await our_token_name(hass)}


async def test_user_password_free(hass: HomeAssistant, make_mock: MockFactory) -> None:
    """A controller in mode token without a password needs no form."""
    mock = await make_mock("hub", password=None)
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", mock.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: mock.host}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN]


async def test_user_mode_none(hass: HomeAssistant, single: RunningMock) -> None:
    """A controller in mode none needs no credential."""
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SINGLE_ID
    assert result["data"] == {CONF_HOST: single.host, CONF_PORT: single.port}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinConnectionError("down"), "cannot_connect"),
        (SerinNotCommonApiError("no"), "not_serin_device"),
        (SerinError("odd"), "unknown"),
    ],
)
async def test_user_probe_errors(
    hass: HomeAssistant, hub: RunningMock, error: Exception, reason: str
) -> None:
    """A probe that fails shows an error, and the flow recovers."""
    with patch(f"{CLIENT}.probe", side_effect=error):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_version_too_low(hass: HomeAssistant, hub: RunningMock) -> None:
    with patch(f"{CLIENT}.probe", side_effect=SerinVersionError(0, 1)):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unsupported_version"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinBadCredentialsError("no"), "invalid_auth"),
        (SerinRateLimitedError("wait", retry_after=30), "rate_limited"),
        (SerinRateLimitedError("wait"), "rate_limited"),
        (SerinUnavailableError("busy"), "temporarily_unavailable"),
        (SerinConnectionError("down"), "cannot_connect"),
        (SerinError("odd"), "unknown"),
    ],
)
async def test_auth_errors(
    hass: HomeAssistant, hub: RunningMock, error: Exception, reason: str
) -> None:
    """Each sign-in error shows on the password form, and the flow recovers."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    with patch(f"{CLIENT}.obtain_token", side_effect=error) as obtain:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
        )
    # One attempt per submission: never a retry on its own (contract 5.2).
    assert obtain.call_count == 1
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinHostNotRecognizedError("421"), "host_not_recognized"),
        (SerinTokenStoreFullError("507"), "token_store_full"),
        (SerinTokenNameInUseError("409"), "token_name_in_use"),
    ],
)
async def test_auth_aborts(
    hass: HomeAssistant, hub: RunningMock, error: Exception, reason: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    with patch(f"{CLIENT}.obtain_token", side_effect=error):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinDraftVersionError(0, 1), "unsupported_version"),
        (SerinIdentityMismatchError(HUB_ID, SINGLE_ID), "wrong_device"),
        (SerinConnectionError("down"), "cannot_connect"),
    ],
)
async def test_token_revoked_when_not_kept(
    hass: HomeAssistant, hub: RunningMock, error: Exception, reason: str
) -> None:
    """A token minted on a controller the flow does not keep is revoked: a
    draft (version 0) seen only after the token, another controller, or a
    controller that stopped answering (contract 5)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    with patch(f"{CLIENT}.get_common", side_effect=error):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert await token_names(hass, hub) == set()


async def test_revoke_failure_is_logged(
    hass: HomeAssistant, hub: RunningMock, caplog: pytest.LogCaptureFixture
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    with (
        patch(f"{CLIENT}.get_common", side_effect=SerinDraftVersionError(0, 1)),
        patch(f"{CLIENT}.revoke_token", side_effect=SerinConnectionError("down")),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
        )
    assert result["reason"] == "unsupported_version"
    assert "Could not revoke the new token" in caplog.text


async def test_user_already_configured(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A second setup of a configured controller aborts, and the entry takes
    the new token: minting replaced the old one of the same name (R4)."""
    old_token = hub_entry.data[CONF_TOKEN]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_TOKEN] != old_token


# ----- user: controllers found on the network ------------------------------------

OTHER_ID = "02c0ffee0009"


def pick_options(result: Any) -> list[tuple[str, str]]:
    """The pick list's choices, as (value, label)."""
    [selector] = result["data_schema"].schema.values()
    return [(o["value"], o["label"]) for o in selector.config["options"]]


async def test_user_picks_found_controller(
    hass: HomeAssistant, hub: RunningMock, found_controllers: list[FoundController]
) -> None:
    """A found controller goes on as a discovered one: its identifier is the
    unique ID, and the password step follows."""
    found_controllers[:] = [
        FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN),
        FoundController(OTHER_ID, "Garage", "192.0.2.20", AuthMode.NONE),
    ]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_controller"
    assert pick_options(result) == [
        (HUB_ID, f"Example House ({hub.host})"),
        (OTHER_ID, "Garage (192.0.2.20)"),
        ("manual", "Enter an address"),
    ]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": HUB_ID}
    )
    assert result["step_id"] == "auth"
    assert result["description_placeholders"] == {"host": hub.host}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == HUB_ID
    assert result["data"][CONF_HOST] == hub.host
    assert result["data"][CONF_PORT] == hub.port


async def test_user_picks_controller_in_mode_none(
    hass: HomeAssistant, single: RunningMock, found_controllers: list[FoundController]
) -> None:
    found_controllers.append(FoundController(SINGLE_ID, "Den", single.host, AuthMode.NONE))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"controller": SINGLE_ID}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SINGLE_ID
    assert CONF_TOKEN not in result["data"]


async def test_user_found_controllers_with_entry_left_out(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    found_controllers: list[FoundController],
) -> None:
    """A controller with an entry is not offered; with nothing else found,
    the address form shows as before. An ignored controller is offered:
    picking it is how a person sets it up after all."""
    found_controllers.append(FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "user"

    MockConfigEntry(domain=DOMAIN, unique_id=OTHER_ID, source=SOURCE_IGNORE).add_to_hass(hass)
    found_controllers.append(FoundController(OTHER_ID, "Garage", "192.0.2.20", AuthMode.NONE))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "pick_controller"
    assert [value for value, _ in pick_options(result)] == [OTHER_ID, "manual"]


async def test_user_enter_an_address(
    hass: HomeAssistant, single: RunningMock, found_controllers: list[FoundController]
) -> None:
    """**Enter an address** leads to the address form, which works as before
    and does not search again."""
    found_controllers.append(FoundController(OTHER_ID, "Garage", "192.0.2.20", AuthMode.NONE))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": "manual"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SINGLE_ID


async def test_user_pick_error_shows_the_list_again(
    hass: HomeAssistant, hub: RunningMock, found_controllers: list[FoundController]
) -> None:
    found_controllers.append(FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(f"{CLIENT}.probe", side_effect=SerinConnectionError("down")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"controller": HUB_ID}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "pick_controller"
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": HUB_ID}
    )
    assert result["step_id"] == "auth"


async def test_user_enter_an_address_after_a_failed_pick(
    hass: HomeAssistant,
    hub: RunningMock,
    single: RunningMock,
    found_controllers: list[FoundController],
) -> None:
    """A controller picked first is not expected at an address typed later."""
    found_controllers.append(FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(f"{CLIENT}.probe", side_effect=SerinConnectionError("down")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"controller": HUB_ID}
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": "manual"}
    )
    assert result["step_id"] == "user"
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SINGLE_ID


async def test_user_pick_wrong_device(
    hass: HomeAssistant,
    hub: RunningMock,
    single: RunningMock,
    found_controllers: list[FoundController],
) -> None:
    """The picked controller's identifier must answer at its address, as for
    discovery: in mode token after the token (which is then revoked), in mode
    none at once."""
    found_controllers[:] = [
        FoundController(OTHER_ID, "Garage", hub.host, AuthMode.TOKEN),
        FoundController("02c0ffee000a", "Loft", single.host, AuthMode.NONE),
    ]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": OTHER_ID}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert await token_names(hass, hub) == set()

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"controller": "02c0ffee000a"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"


async def test_user_pick_configured_meanwhile(
    hass: HomeAssistant, hub: RunningMock, found_controllers: list[FoundController]
) -> None:
    """A controller that got an entry after the search ends the flow as a
    discovery of a known controller does."""
    found_controllers.append(FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HUB_ID,
        data={CONF_HOST: "192.0.2.30", CONF_PORT: hub.port, CONF_TOKEN: "t"},
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": HUB_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == hub.host


async def test_user_pick_discovery_in_progress(
    hass: HomeAssistant, hub: RunningMock, found_controllers: list[FoundController]
) -> None:
    """The unique ID is set as for discovery: a flow already in progress for
    the controller ends this one."""
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )
    found_controllers.append(FoundController(HUB_ID, "Example House", hub.host, AuthMode.TOKEN))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"controller": HUB_ID}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


# ----- zeroconf ----------------------------------------------------------------


async def test_zeroconf(hass: HomeAssistant, hub: RunningMock) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"host": hub.host}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == HUB_ID
    assert result["data"][CONF_PORT] == hub.port


async def test_zeroconf_confirm_error(hass: HomeAssistant, hub: RunningMock) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )
    with patch(f"{CLIENT}.probe", side_effect=SerinConnectionError("down")):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "auth"


@pytest.mark.parametrize(
    ("txt", "reason"),
    [
        ({"vendor": "acme"}, "not_serin_device"),
        ({"vendor": None}, "not_serin_device"),
        ({"common": None}, "not_supported"),
        ({"id": None}, "not_supported"),
        ({"auth": "magic"}, "not_supported"),
        ({"common": "0"}, "unsupported_version"),
    ],
)
async def test_zeroconf_not_offered(
    hass: HomeAssistant, hub: RunningMock, txt: dict[str, str | None], reason: str
) -> None:
    """A host with vendor=serin and no common key is not offered (4.1)."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub, **txt)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_zeroconf_no_ipv4(hass: HomeAssistant, hub: RunningMock) -> None:
    info = zeroconf_info(hub)
    info.ip_addresses = [ip_address("fe80::1"), ip_address("2001:db8::1")]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=info
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_ipv4_address"


async def test_zeroconf_updates_known_host(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Discovery of a known controller at a new address updates the entry's
    host; the port in the record is not taken."""
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: "192.0.2.1", CONF_PORT: 81}
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_HOST] == hub.host
    assert hub_entry.data[CONF_PORT] == 81


async def _assert_record_keeps_entry(
    hass: HomeAssistant, entry: MockConfigEntry, info: ZeroconfServiceInfo
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST: "192.0.2.1"})
    before = dict(entry.data)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=info
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == before
    reload.assert_not_called()


async def test_zeroconf_mode_none_keeps_token_entry(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A record in mode none does not move an entry that holds a token."""
    await _assert_record_keeps_entry(hass, hub_entry, zeroconf_info(hub, auth="none"))


async def test_zeroconf_mode_token_keeps_mode_none_entry(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    """A record in mode token does not move an entry in mode none."""
    await _assert_record_keeps_entry(hass, single_entry, zeroconf_info(single, auth="token"))


async def test_zeroconf_known_host_reloads_entry_not_set_up(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """An entry waiting to be set up again is set up when its controller is
    found, at a new address or at its own."""
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: "192.0.2.1"}
    )
    hub_entry.mock_state(hass, ConfigEntryState.SETUP_ERROR)
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
        )
        assert hub_entry.data[CONF_HOST] == hub.host
        reload.assert_called_once_with(hub_entry.entry_id)
        reload.reset_mock()
        await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
        )
        reload.assert_called_once_with(hub_entry.entry_id)


async def test_zeroconf_other_controller_at_address(hass: HomeAssistant, hub: RunningMock) -> None:
    """The record names one controller and another answers: the token is
    revoked."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub, id="02c0ffee00ff")
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert await token_names(hass, hub) == set()


# ----- DHCP --------------------------------------------------------------------


async def test_dhcp_token_mode(hass: HomeAssistant, hub: RunningMock) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"

    # Mode token names no controller before a token: one flow per address.
    second = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_in_progress"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == HUB_ID


async def test_dhcp_mode_none(hass: HomeAssistant, single: RunningMock) -> None:
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(single)
        )
        assert result["step_id"] == "discovery_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == SINGLE_ID


async def test_dhcp_mode_none_known(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    """Mode none names the controller in the probe: a known one at a new
    address is updated."""
    hass.config_entries.async_update_entry(
        single_entry, data={**single_entry.data, CONF_HOST: "192.0.2.1"}
    )
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(single)
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert single_entry.data[CONF_HOST] == single.host


async def test_dhcp_mode_none_does_not_move_token_entry(
    hass: HomeAssistant, single: RunningMock
) -> None:
    """A device in mode none that names an entry holding a token does not
    take that entry's address."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SINGLE_ID,
        data={CONF_HOST: "192.0.2.1", CONF_PORT: single.port, CONF_TOKEN: "kept"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(single)
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {CONF_HOST: "192.0.2.1", CONF_PORT: single.port, CONF_TOKEN: "kept"}


async def test_user_mode_none_does_not_retarget_token_entry(
    hass: HomeAssistant, single: RunningMock
) -> None:
    """The user's address answers in mode none as a controller whose entry
    holds a token: the entry keeps its address and token."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=SINGLE_ID,
        data={CONF_HOST: "192.0.2.1", CONF_PORT: single.port, CONF_TOKEN: "kept"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.1"
    assert entry.data[CONF_TOKEN] == "kept"


async def test_user_token_does_not_retarget_mode_none_entry(
    hass: HomeAssistant, hub: RunningMock
) -> None:
    """A token minted for a controller whose entry is in mode none is revoked,
    and the entry is not changed."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=HUB_ID, data={CONF_HOST: "192.0.2.1", CONF_PORT: hub.port}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={CONF_HOST: hub.host}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data == {CONF_HOST: "192.0.2.1", CONF_PORT: hub.port}
    assert await token_names(hass, hub) == set()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinConnectionError("down"), "cannot_connect"),
        (SerinNotCommonApiError("no"), "not_serin_device"),
        (SerinVersionError(0, 1), "unsupported_version"),
        (SerinError("odd"), "unknown"),
    ],
)
async def test_dhcp_probe_errors(
    hass: HomeAssistant, hub: RunningMock, error: Exception, reason: str
) -> None:
    with patch(f"{CLIENT}.probe", side_effect=error):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_dhcp_records_mac_then_follows_it(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """DHCP at a working controller's address records its MAC address; DHCP
    with that MAC address at a new address then updates the entry."""
    await setup_entry(hass, hub_entry)
    initial = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert initial is not None
    existing = (dr.CONNECTION_NETWORK_MAC, "02:00:5e:00:53:02")
    device_registry.async_update_device(initial.id, new_connections={existing})

    # Keep the other interface and write only once across repeated discoveries.
    with patch.object(
        device_registry, "async_update_device", wraps=device_registry.async_update_device
    ) as update:
        for _ in range(2):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
            )
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "already_configured"
    expected = {existing, (dr.CONNECTION_NETWORK_MAC, MAC)}
    update.assert_called_once_with(initial.id, new_connections=expected)
    device = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert device is not None
    assert device.connections == expected
    assert device.identifiers == initial.identifiers

    # The entry's address goes stale; the MAC address shows up at the
    # controller's address, where the probe finds mode token, as the entry's.
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: "192.0.2.7"}
    )
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_HOST] == hub.host
    reload.assert_called_once_with(hub_entry.entry_id)


async def test_controller_back_at_address_sets_up_again(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """An entry stopped for another device at its address is set up again
    when zeroconf names the controller there."""
    await setup_entry(hass, hub_entry)
    hub_entry.runtime_data.other_device = True
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
        )
    reload.assert_called_once_with(hub_entry.entry_id)


async def test_dhcp_sends_no_token_after_other_device(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """After another device answered at the entry's address, a DHCP sighting
    there sends the entry's token nowhere and records nothing."""
    await setup_entry(hass, hub_entry)
    coordinator = hub_entry.runtime_data
    coordinator.other_device = True
    with (
        patch.object(coordinator.client, "get_common") as get_common,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
        )
    assert result["reason"] == "already_configured"
    get_common.assert_not_called()
    reload.assert_not_called()
    device = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert device is not None
    assert (dr.CONNECTION_NETWORK_MAC, MAC) not in device.connections


async def test_dhcp_mac_not_recorded_for_another_device(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """The entry's own client finds another device at the entry's address:
    the MAC address is not recorded."""
    await setup_entry(hass, hub_entry)
    with patch.object(
        hub_entry.runtime_data.client,
        "get_common",
        side_effect=SerinIdentityMismatchError(HUB_ID, "02c0ffee00ff"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
        )
    assert result["reason"] == "already_configured"
    device = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert device is not None
    assert (dr.CONNECTION_NETWORK_MAC, MAC) not in device.connections


async def test_dhcp_mac_match_other_mode_does_not_move(
    hass: HomeAssistant,
    hub: RunningMock,
    single: RunningMock,
    hub_entry: MockConfigEntry,
) -> None:
    """A token entry's MAC address at an address where the device uses mode
    none does not move the entry."""
    await setup_entry(hass, hub_entry)
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: "192.0.2.7"}
    )
    # The hub's MAC address at the single controller's address (mode none).
    with (
        patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=dhcp_info(single),
        )
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_HOST] == "192.0.2.7"
    reload.assert_not_called()


async def test_dhcp_mac_match_mode_none_other_controller(
    hass: HomeAssistant, make_mock: MockFactory
) -> None:
    """A mode-none entry's MAC address at an address where a mode-none
    device names another controller: the entry stays."""
    other = await make_mock("single")
    other.controller.device["device_id"] = "02c0ffee00ff"
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=SINGLE_ID, data={CONF_HOST: "192.0.2.1", CONF_PORT: other.port}
    )
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, SINGLE_ID)},
        connections={(dr.CONNECTION_NETWORK_MAC, MAC)},
    )
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", other.port):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(other)
        )
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.0.2.1"


async def test_dhcp_mac_not_recorded_while_not_loaded(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """At the address of an entry that is not set up, nothing is learned."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    assert result["reason"] == "already_configured"
    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id) is None
    )


# ----- reauthentication ---------------------------------------------------------


async def test_reauth(hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry) -> None:
    await mock_hook(hub, "tokens/revoke")
    old_token = hub_entry.data[CONF_TOKEN]
    result = await hub_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert hub_entry.data[CONF_TOKEN] != old_token


async def test_reauth_other_controller(
    hass: HomeAssistant, make_mock: MockFactory, hub_entry: MockConfigEntry
) -> None:
    """Another controller now answers at the entry's address."""
    other = await make_mock("hub")
    other.controller.device["device_id"] = "02c0ffee00ff"
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: other.host, CONF_PORT: other.port}
    )
    result = await hub_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert set(other.server.auth.tokens) == set()


# ----- reconfiguration ----------------------------------------------------------


async def test_reconfigure_keeps_token(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """At the new address the controller still holds the token."""
    token = hub_entry.data[CONF_TOKEN]
    hass.config_entries.async_update_entry(hub_entry, data={**hub_entry.data, CONF_HOST: "x"})
    result = await hub_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert hub_entry.data[CONF_HOST] == hub.host
    assert hub_entry.data[CONF_TOKEN] == token


async def test_reconfigure_new_token(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A controller that no longer holds the token gets a new one."""
    await mock_hook(hub, "tokens/revoke")
    result = await hub_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_mode_none(
    hass: HomeAssistant, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    with patch("custom_components.serin.config_flow.DEFAULT_PORT", single.port):
        result = await single_entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_mode_none_other_controller(
    hass: HomeAssistant, hub: RunningMock, single: RunningMock, single_entry: MockConfigEntry
) -> None:
    """The single entry pointed at the hub, which uses a token: the flow
    stops before it asks for a password, and no token is minted."""
    hass.config_entries.async_update_entry(
        single_entry, data={**single_entry.data, CONF_PORT: hub.port}
    )
    result = await single_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_auth_mode"
    assert set(hub.server.auth.tokens) == set()


async def test_reconfigure_token_entry_to_mode_none(
    hass: HomeAssistant, single: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """A token entry pointed at a device in mode none: the token is not sent
    there and the entry is not changed."""
    before = dict(hub_entry.data)
    hass.config_entries.async_update_entry(hub_entry, data={**before, CONF_PORT: single.port})
    result = await hub_entry.start_reconfigure_flow(hass)
    with patch(f"{CLIENT}.get_common") as get_common:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: single.host}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_auth_mode"
    get_common.assert_not_called()
    assert hub_entry.data[CONF_TOKEN] == before[CONF_TOKEN]
    assert hub_entry.data[CONF_HOST] == before[CONF_HOST]


async def test_reconfigure_mode_none_wrong_device(
    hass: HomeAssistant, make_mock: MockFactory, single_entry: MockConfigEntry
) -> None:
    """Another controller in mode none at the new address."""
    other = await make_mock("single")
    other.controller.device["device_id"] = "02c0ffee00ff"
    hass.config_entries.async_update_entry(
        single_entry, data={**single_entry.data, CONF_PORT: other.port}
    )
    result = await single_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: other.host}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinIdentityMismatchError(HUB_ID, SINGLE_ID), "wrong_device"),
        (SerinVersionError(0, 1), "unsupported_version"),
    ],
)
async def test_reconfigure_aborts(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    error: Exception,
    reason: str,
) -> None:
    result = await hub_entry.start_reconfigure_flow(hass)
    with patch(f"{CLIENT}.get_common", side_effect=error):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: hub.host}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (SerinConnectionError("down"), "cannot_connect"),
        (SerinNotCommonApiError("no"), "not_serin_device"),
        (SerinError("odd"), "unknown"),
    ],
)
async def test_reconfigure_errors(
    hass: HomeAssistant,
    hub: RunningMock,
    hub_entry: MockConfigEntry,
    error: Exception,
    reason: str,
) -> None:
    result = await hub_entry.start_reconfigure_flow(hass)
    with patch(f"{CLIENT}.get_common", side_effect=error):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: hub.host}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": reason}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_probe_error(
    hass: HomeAssistant, hub: RunningMock, hub_entry: MockConfigEntry
) -> None:
    """Nothing answers at the new address: the form shows the error."""
    result = await hub_entry.start_reconfigure_flow(hass)
    with patch(f"{CLIENT}.probe", side_effect=SerinConnectionError("down")):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: hub.host}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_reconfigure_wrong_device_after_new_token(
    hass: HomeAssistant, make_mock: MockFactory, hub_entry: MockConfigEntry
) -> None:
    """The new address answers as another controller only after a new token."""
    other = await make_mock("hub")
    other.controller.device["device_id"] = "02c0ffee00ff"
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_PORT: other.port}
    )
    result = await hub_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: other.host}
    )
    assert result["step_id"] == "auth"
    mocked: Any = AsyncMock(return_value=None)
    with patch(f"{CLIENT}.revoke_token", mocked):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
        )
    assert result["reason"] == "wrong_device"
    mocked.assert_awaited_once()


async def test_follow_polling_options(hass: HomeAssistant, hub_entry: MockConfigEntry) -> None:
    """Opt in to following new detailed readings, even before any have arrived."""
    await setup_entry(hass, hub_entry)
    flow = hass.config_entries.options
    step = await flow.async_init(hub_entry.entry_id)
    assert step["type"] is FlowResultType.FORM
    assert step["data_schema"] is not None
    assert step["data_schema"]({}) == {"follow_detailed_polling": False}
    result = await flow.async_configure(step["flow_id"], {"follow_detailed_polling": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert hub_entry.options == {"follow_detailed_polling": True, "managed_readings": {}}
    assert await hass.config_entries.async_unload(hub_entry.entry_id)
    step = await flow.async_init(hub_entry.entry_id)
    assert step["type"] is FlowResultType.ABORT
    assert step["reason"] == "not_loaded"
