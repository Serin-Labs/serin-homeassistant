"""Tests of the config flow: against the mock controller on loopback, and
with patched library calls for the errors the mock does not make."""

from ipaddress import ip_address
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from aioserin import (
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
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_USER, SOURCE_ZEROCONF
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
    """Discovery of a known controller at a new address updates the entry."""
    hass.config_entries.async_update_entry(
        hub_entry, data={**hub_entry.data, CONF_HOST: "192.0.2.1", CONF_PORT: 80}
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info(hub)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_HOST] == hub.host
    assert hub_entry.data[CONF_PORT] == hub.port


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
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    device = device_registry.async_get_device_by_identifier((DOMAIN, HUB_ID), hub_entry.entry_id)
    assert device is not None
    assert (dr.CONNECTION_NETWORK_MAC, MAC) in device.connections

    # The same discovery again changes nothing.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=dhcp_info(hub)
    )
    assert result["reason"] == "already_configured"

    moved = DhcpServiceInfo(ip="192.0.2.7", hostname="serin-c0f1", macaddress=MAC.replace(":", ""))
    with patch("homeassistant.config_entries.ConfigEntries.async_schedule_reload"):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_DHCP}, data=moved
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert hub_entry.data[CONF_HOST] == "192.0.2.7"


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
    """The single entry pointed at the hub, which needs a token: the token
    the flow mints there is revoked."""
    hass.config_entries.async_update_entry(
        single_entry, data={**single_entry.data, CONF_PORT: hub.port}
    )
    result = await single_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: hub.host}
    )
    assert result["step_id"] == "auth"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PASSWORD: HUB_PASSWORD}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert set(hub.server.auth.tokens) == set()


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
