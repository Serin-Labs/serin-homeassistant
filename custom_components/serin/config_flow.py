"""Config flow of the Serin integration.

A controller in authentication mode ``token`` gets a token of its own named
for this Home Assistant: the password, when the controller has one, is typed
once, used for one sign-in, and not kept (contract 5.2). A controller in mode
``none`` needs no credential.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, override

import probatio
from aioserin import (
    AuthMode,
    CommonDocument,
    Offer,
    SerinAuthenticationError,
    SerinBadCredentialsError,
    SerinClient,
    SerinConnectionError,
    SerinError,
    SerinHostNotRecognizedError,
    SerinIdentityMismatchError,
    SerinNotCommonApiError,
    SerinPasswordRequiredError,
    SerinRateLimitedError,
    SerinTokenNameInUseError,
    SerinTokenStoreFullError,
    SerinUnavailableError,
    SerinVersionError,
    TxtRecord,
    token_name_for,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import instance_id
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import DEFAULT_PORT, DOMAIN, LOGGER

HOST_SCHEMA = probatio.Schema({probatio.Required(CONF_HOST): TextSelector()})
PASSWORD_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        )
    }
)

#: Why a discovered host is not offered (contract 4.1, section 3).
OFFER_ABORTS = {
    Offer.NOT_SERIN: "not_serin_device",
    Offer.NO_COMMON_API: "not_supported",
    Offer.NO_ID: "not_supported",
    Offer.UNKNOWN_AUTH: "not_supported",
    Offer.VERSION_TOO_LOW: "unsupported_version",
}


class SerinConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up a Serin controller."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        #: The identifier the controller must show: from discovery, or the
        #: entry's during reauthentication and reconfiguration (contract 4.4).
        self._expected_id: str | None = None
        self._client: SerinClient | None = None

    def _new_client(self, host: str, port: int, token: str | None = None) -> SerinClient:
        self._client = SerinClient(async_get_clientsession(self.hass), host, port=port, token=token)
        return self._client

    # ----- the user's address ----------------------------------------------------

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The user types the controller's address."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            self._host, self._port = host, DEFAULT_PORT
            result, errors = await self._async_probe()
            if result is not None:
                return result
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(HOST_SCHEMA, user_input),
            errors=errors,
        )

    async def _async_probe(self) -> tuple[ConfigFlowResult | None, dict[str, str]]:
        """Learn the authentication mode without a credential (contract 4.3),
        then go on to finish (mode ``none``) or to the token (mode ``token``)."""
        client = self._new_client(self._host, self._port)
        try:
            probe = await client.probe()
        except SerinConnectionError:
            return None, {"base": "cannot_connect"}
        except SerinNotCommonApiError:
            return None, {"base": "not_serin_device"}
        except SerinVersionError:
            return self.async_abort(reason="unsupported_version"), {}
        except SerinError:
            LOGGER.exception("Unexpected error from the controller")
            return None, {"base": "unknown"}
        if probe.auth is AuthMode.NONE:
            if TYPE_CHECKING:
                assert probe.common is not None
            return await self._async_finish(probe.common), {}
        return await self.async_step_auth(), {}

    # ----- discovery ---------------------------------------------------------------

    @override
    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        """A controller found by its ``_http._tcp`` record (contract 4.1)."""
        record = TxtRecord.parse(discovery_info.properties)
        if (offer := record.offer()) is not Offer.OFFER:
            return self.async_abort(reason=OFFER_ABORTS[offer])
        if TYPE_CHECKING:
            assert record.id is not None
        address = next(
            (a for a in discovery_info.ip_addresses if a.version == 4 and not a.is_link_local),
            None,
        )
        if address is None:
            return self.async_abort(reason="no_ipv4_address")
        self._host = str(address)
        self._port = discovery_info.port or DEFAULT_PORT
        self._expected_id = record.id
        await self.async_set_unique_id(record.id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: self._host, CONF_PORT: self._port})
        return await self.async_step_discovery_confirm()

    @override
    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A controller found by its ``serin-`` host name, or a known
        controller at a new address (contract 4.2)."""
        self._host, self._port = discovery_info.ip, DEFAULT_PORT
        mac = (dr.CONNECTION_NETWORK_MAC, dr.format_mac(discovery_info.macaddress))
        registry = dr.async_get(self.hass)
        for entry in self._async_current_entries(include_ignore=False):
            if TYPE_CHECKING:
                assert entry.unique_id is not None
            if registry.async_get_device_by_connection(mac, entry.entry_id) is not None:
                # A known controller at a new address.
                await self.async_set_unique_id(entry.unique_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
            if entry.data[CONF_HOST] == self._host:
                # Only while the controller answers there as itself.
                if (
                    entry.state is ConfigEntryState.LOADED
                    and entry.runtime_data.last_update_success
                ):
                    _record_mac(self.hass, entry.entry_id, entry.unique_id, mac)
                return self.async_abort(reason="already_configured")

        client = self._new_client(self._host, self._port)
        try:
            probe = await client.probe()
        except SerinConnectionError:
            return self.async_abort(reason="cannot_connect")
        except SerinNotCommonApiError:
            return self.async_abort(reason="not_serin_device")
        except SerinVersionError:
            return self.async_abort(reason="unsupported_version")
        except SerinError:
            LOGGER.exception("Unexpected error from the controller")
            return self.async_abort(reason="unknown")
        if probe.common is not None:
            # Mode none: the probe already names the controller (4.3).
            device_id = probe.common.device.device_id
            self._expected_id = device_id
            await self.async_set_unique_id(device_id)
            self._abort_if_unique_id_configured(updates={CONF_HOST: self._host})
        elif any(
            flow["context"].get("title_placeholders", {}).get("host") == self._host
            for flow in self._async_in_progress(include_uninitialized=True)
        ):
            # Mode token names nobody before a token: one flow per address.
            return self.async_abort(reason="already_in_progress")
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The user confirms a discovered controller."""
        self.context["title_placeholders"] = {"host": self._host}
        errors: dict[str, str] = {}
        if user_input is not None:
            result, errors = await self._async_probe()
            if result is not None:
                return result
        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders={"host": self._host},
            errors=errors,
        )

    # ----- the token -----------------------------------------------------------------

    async def async_step_auth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Mint this Home Assistant's token (contract 5.2). The first attempt
        sends no password, which a password-free controller accepts; a
        controller with a password asks for it here, once per attempt."""
        if TYPE_CHECKING:
            assert self._client is not None
        password = user_input[CONF_PASSWORD] if user_input is not None else None
        name = token_name_for(await instance_id.async_get(self.hass))
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {"host": self._host}
        try:
            await self._client.obtain_token(name, password)
        except SerinPasswordRequiredError:
            pass
        except SerinBadCredentialsError:
            errors["base"] = "invalid_auth"
        except SerinRateLimitedError as err:
            errors["base"] = "rate_limited"
            placeholders["seconds"] = str(int(err.retry_after or 60))
        except SerinUnavailableError:
            errors["base"] = "temporarily_unavailable"
        except SerinHostNotRecognizedError:
            return self.async_abort(reason="host_not_recognized")
        except SerinTokenStoreFullError:
            return self.async_abort(reason="token_store_full")
        except SerinTokenNameInUseError:
            return self.async_abort(reason="token_name_in_use")
        except SerinConnectionError:
            errors["base"] = "cannot_connect"
        except SerinError:
            LOGGER.exception("Unexpected error while getting a token")
            errors["base"] = "unknown"
        else:
            return await self._async_with_token()
        return self.async_show_form(
            step_id="auth",
            data_schema=PASSWORD_SCHEMA,
            description_placeholders=placeholders,
            errors=errors,
        )

    async def _async_with_token(self) -> ConfigFlowResult:
        """The token is minted: confirm the controller and finish. A token
        minted on a controller this flow does not keep is revoked (contract
        5.4), so it does not hold one of the controller's token places."""
        if TYPE_CHECKING:
            assert self._client is not None
        try:
            document = await self._client.get_common(expected_id=self._expected_id)
        except SerinIdentityMismatchError:
            await self._async_revoke()
            return self.async_abort(reason="wrong_device")
        except SerinVersionError:
            # A draft (version 0) shows only after the token is minted.
            await self._async_revoke()
            return self.async_abort(reason="unsupported_version")
        except SerinError:
            await self._async_revoke()
            return self.async_abort(reason="cannot_connect")
        return await self._async_finish(document)

    async def _async_revoke(self) -> None:
        if TYPE_CHECKING:
            assert self._client is not None
        try:
            await self._client.revoke_token()
        except SerinError as err:
            LOGGER.warning("Could not revoke the new token on %s: %s", self._host, err)

    async def _async_finish(self, document: CommonDocument) -> ConfigFlowResult:
        """Create the entry, or update the one being reauthenticated or
        reconfigured."""
        if TYPE_CHECKING:
            assert self._client is not None
        data: dict[str, Any] = {CONF_HOST: self._host, CONF_PORT: self._port}
        if self._client.token is not None:
            data[CONF_TOKEN] = self._client.token
        device_id = document.device.device_id
        if self._expected_id is not None and device_id != self._expected_id:
            await self._async_revoke()
            return self.async_abort(reason="wrong_device")
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            entry = (
                self._get_reauth_entry()
                if self.source == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            return self.async_update_reload_and_abort(entry, data=data)
        await self.async_set_unique_id(device_id, raise_on_progress=False)
        # A token minted here replaced one of the same name (owner ruling R4),
        # so a configured entry of this controller takes the new token.
        self._abort_if_unique_id_configured(updates=data)
        return self.async_create_entry(title=document.name, data=data)

    # ----- reauthentication and reconfiguration ----------------------------------

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The controller refused the token: get a new one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before signing in, since a reauthentication starts on its own."""
        entry = self._get_reauth_entry()
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm", description_placeholders={"name": entry.title}
            )
        self._host = entry.data[CONF_HOST]
        self._port = entry.data.get(CONF_PORT, DEFAULT_PORT)
        self._expected_id = entry.unique_id
        self._new_client(self._host, self._port)
        return await self.async_step_auth()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The user types the controller's new address."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = entry.data.get(CONF_PORT, DEFAULT_PORT)
            self._expected_id = entry.unique_id
            result, errors = await self._async_reconfigure(entry.data.get(CONF_TOKEN))
            if result is not None:
                return result
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                HOST_SCHEMA, user_input or {CONF_HOST: entry.data[CONF_HOST]}
            ),
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def _async_reconfigure(
        self, token: str | None
    ) -> tuple[ConfigFlowResult | None, dict[str, str]]:
        """The entry's token, when it has one, is tried at the new address
        first; a controller that does not hold it gets a new one."""
        if token is None:
            return await self._async_probe()
        client = self._new_client(self._host, self._port, token)
        try:
            document = await client.get_common(expected_id=self._expected_id)
        except SerinAuthenticationError:
            # The controller there does not hold this token: mint one.
            client.token = None
            return await self.async_step_auth(), {}
        except SerinIdentityMismatchError:
            return self.async_abort(reason="wrong_device"), {}
        except SerinVersionError:
            return self.async_abort(reason="unsupported_version"), {}
        except SerinConnectionError:
            return None, {"base": "cannot_connect"}
        except SerinNotCommonApiError:
            return None, {"base": "not_serin_device"}
        except SerinError:
            LOGGER.exception("Unexpected error from the controller")
            return None, {"base": "unknown"}
        return await self._async_finish(document), {}


def _record_mac(hass: HomeAssistant, entry_id: str, device_id: str, mac: tuple[str, str]) -> None:
    """Add the MAC address a DHCP discovery saw at a configured controller's
    address to its device, so Home Assistant follows it to a new address."""
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, device_id), entry_id)
    if device is not None and mac not in device.connections:
        registry.async_update_device(device.id, merge_connections={mac})
