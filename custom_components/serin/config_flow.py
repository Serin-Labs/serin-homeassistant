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
    ProbeResult,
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
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_TOKEN
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import instance_id
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import CONF_FOLLOW_POLLING, CONF_MANAGED_READINGS, DEFAULT_PORT, DOMAIN, LOGGER
from .coordinator import SerinCoordinator
from .search import FoundController, async_find_controllers

HOST_SCHEMA = probatio.Schema({probatio.Required(CONF_HOST): TextSelector()})
CONF_CONTROLLER = "controller"
#: The pick list's choice that leads to the address form.
MANUAL = "manual"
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

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SerinOptionsFlow()

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        #: The identifier the controller must show: from discovery, or the
        #: entry's during reauthentication and reconfiguration (contract 4.4).
        self._expected_id: str | None = None
        self._client: SerinClient | None = None
        #: Controllers the user step found on the network, by identifier;
        #: ``None`` until it has looked.
        self._found: dict[str, FoundController] | None = None
        #: How a discovered or picked controller is known on its card: the
        #: name it announces or reports; its address when it gives none.
        self._name: str | None = None

    def _new_client(self, host: str, port: int, token: str | None = None) -> SerinClient:
        self._client = SerinClient(async_get_clientsession(self.hass), host, port=port, token=token)
        return self._client

    # ----- the user's address ----------------------------------------------------

    @override
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offer the controllers on the network that have no entry; with none,
        or after **Enter an address**, the user types the address. Home
        Assistant reads an integration's discovery matchers only when it
        starts, so this step looks for controllers itself."""
        if user_input is None and self._found is None:
            configured = self._async_current_ids(include_ignore=False)
            self._found = {
                c.device_id: c
                for c in await async_find_controllers(self.hass)
                if c.device_id not in configured
            }
            if self._found:
                return await self.async_step_pick_controller()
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

    async def async_step_pick_controller(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The user picks a controller the search found, or chooses to enter
        an address. A picked controller goes on as a discovered one: the same
        unique ID, the same sign-in, the same identity checks (contract 4.4)."""
        if TYPE_CHECKING:
            assert self._found is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input[CONF_CONTROLLER]
            if choice not in self._found:
                # Enter an address: a controller picked before, whose probe
                # failed, is no longer expected there.
                self._expected_id = None
                return await self.async_step_user()
            picked = self._found[choice]
            self._name = picked.name
            result = await self._async_found(picked.device_id, picked.auth_mode, picked.host)
            if result is not None:
                return result
            self._set_flow_title()
            result, errors = await self._async_probe()
            if result is not None:
                return result
        options = [
            SelectOptionDict(value=c.device_id, label=f"{c.name} ({c.host})")
            for c in self._found.values()
        ]
        options.append(SelectOptionDict(value=MANUAL, label="Enter an address"))
        schema = probatio.Schema(
            {
                probatio.Required(CONF_CONTROLLER): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.LIST,
                        translation_key=CONF_CONTROLLER,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="pick_controller",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def _async_learn_mode(
        self,
    ) -> tuple[ProbeResult | None, ConfigFlowResult | None, dict[str, str]]:
        """Learn the authentication mode without a credential (contract 4.3):
        the probe, or the abort or the form error that ends this attempt."""
        client = self._new_client(self._host, self._port)
        try:
            return await client.probe(), None, {}
        except SerinConnectionError:
            return None, None, {"base": "cannot_connect"}
        except SerinNotCommonApiError:
            return None, None, {"base": "not_serin_device"}
        except SerinVersionError:
            return None, self.async_abort(reason="unsupported_version"), {}
        except SerinError:
            LOGGER.exception("Unexpected error from the controller")
            return None, None, {"base": "unknown"}

    async def _async_probe(self) -> tuple[ConfigFlowResult | None, dict[str, str]]:
        """Learn the mode, then go on to finish (mode ``none``) or to the
        token (mode ``token``)."""
        probe, result, errors = await self._async_learn_mode()
        if probe is None:
            return result, errors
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
        self._name = discovery_info.name.removesuffix(f".{discovery_info.type}") or None
        result = await self._async_found(record.id, record.auth_mode, str(address))
        if result is not None:
            return result
        return await self.async_step_discovery_confirm()

    async def _async_found(
        self, device_id: str, mode: AuthMode | None, host: str
    ) -> ConfigFlowResult | None:
        """A controller announced by zeroconf, found by discovery or by the user
        step's search: the flow takes its identifier as unique ID and expects
        it at the address. A configured controller ends the flow here."""
        # Every controller serves the Common API on port 80 (contract 2, 4.1);
        # the port in the record is not taken.
        self._host, self._port = host, DEFAULT_PORT
        self._expected_id = device_id
        await self.async_set_unique_id(device_id)
        if (entry := self._entry_of(device_id)) is not None:
            return self._async_update_known(entry, mode)
        return None

    @override
    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A controller found by its ``serin-`` host name, or a known
        controller at a new address (contract 4.2)."""
        self._host, self._port = discovery_info.ip, DEFAULT_PORT
        mac = (dr.CONNECTION_NETWORK_MAC, dr.format_mac(discovery_info.macaddress))
        registry = dr.async_get(self.hass)
        for entry in self._async_current_entries(include_ignore=False):
            if entry.data[CONF_HOST] == self._host:
                await self._async_record_mac(entry, mac)
                return self.async_abort(reason="already_configured")

        probe, result, errors = await self._async_learn_mode()
        if probe is None:
            return result or self.async_abort(reason=errors["base"])

        for entry in self._async_current_entries(include_ignore=False):
            if registry.async_get_device_by_connection(mac, entry.entry_id) is not None:
                # A known controller's MAC address at a new address. In mode
                # none the probe names the device there; in mode token only
                # the mode can be compared before a credential is sent, and
                # the entry's identity check (4.4) stays the backstop.
                if probe.common is not None and probe.common.device.device_id != entry.unique_id:
                    return self.async_abort(reason="already_configured")
                return self._async_update_known(entry, probe.auth)

        if probe.common is not None:
            # Mode none: the probe already names the controller (4.3).
            device_id = probe.common.device.device_id
            self._expected_id = device_id
            self._name = probe.common.name
            await self.async_set_unique_id(device_id)
            if (known := self._entry_of(device_id)) is not None:
                return self._async_update_known(known, AuthMode.NONE)
        elif any(
            flow["context"].get("title_placeholders", {}).get("host") == self._host
            for flow in self._async_in_progress(include_uninitialized=True)
        ):
            # Mode token names nobody before a token: one flow per address.
            return self.async_abort(reason="already_in_progress")
        return await self.async_step_discovery_confirm()

    def _entry_of(self, device_id: str) -> ConfigEntry | None:
        return self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, device_id)

    def _async_update_known(self, entry: ConfigEntry, mode: AuthMode | None) -> ConfigFlowResult:
        """A configured controller found by discovery. Its address is updated
        only when the device there uses the entry's authentication mode: an
        entry that holds a token is never moved to a device in mode none, and
        the reverse. The port is never taken from discovery."""
        if mode is not _entry_mode(entry):
            LOGGER.debug(
                "Not moving %s to %s: the device there uses another authentication mode",
                entry.title,
                self._host,
            )
            return self.async_abort(reason="already_configured")
        if entry.data[CONF_HOST] != self._host:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_HOST: self._host}
            )
            if entry.state in (
                ConfigEntryState.LOADED,
                ConfigEntryState.SETUP_RETRY,
                ConfigEntryState.SETUP_ERROR,
            ):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
        elif entry.state in (ConfigEntryState.SETUP_RETRY, ConfigEntryState.SETUP_ERROR) or (
            entry.state is ConfigEntryState.LOADED and entry.runtime_data.other_device
        ):
            # The controller is back at the entry's address.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="already_configured")

    async def _async_record_mac(self, entry: ConfigEntry, mac: tuple[str, str]) -> None:
        """Add the MAC address a DHCP discovery saw at a configured controller's
        address to its device, so Home Assistant follows it to a new address.
        Only while the entry is set up and the device at that address is the
        one the entry talks to: its static read, through the entry's own
        client, names the entry's controller (4.4)."""
        if entry.state is not ConfigEntryState.LOADED:
            return
        coordinator: SerinCoordinator = entry.runtime_data
        if coordinator.other_device:
            # Another device answered at this address: the entry's token is
            # not sent there. Zeroconf, which names the controller without a
            # credential, or Reconfigure brings it back.
            return
        try:
            await coordinator.client.get_common(expected_id=coordinator.device_id)
        except SerinError as err:
            LOGGER.debug("Not recording %s for %s: %s", mac[1], entry.title, err)
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device_by_identifier(
            (DOMAIN, coordinator.device_id), entry.entry_id
        )
        if device is not None and mac not in device.connections:
            registry.async_update_device(device.id, new_connections={*device.connections, mac})

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The user confirms a discovered controller."""
        self._set_flow_title()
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

    def _set_flow_title(self) -> None:
        """The placeholders of the card title (``flow_title``, ``{name}``) of
        a discovered or picked controller. ``host`` stays beside it: the DHCP
        step reads it to keep one flow per address in mode token."""
        self.context["title_placeholders"] = {"name": self._name or self._host, "host": self._host}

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
        if (known := self._entry_of(device_id)) is not None:
            mode = AuthMode.TOKEN if CONF_TOKEN in data else AuthMode.NONE
            if mode is not _entry_mode(known):
                # The entry keeps its address and credential; a token minted
                # here is not kept (5.4).
                await self._async_revoke()
                return self.async_abort(reason="already_configured")
            # A token minted here replaced one of the same name (owner ruling
            # R4), so a configured entry of this controller takes the new token.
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
        # The card title names the entry, as Home Assistant does for reauth.
        self.context["title_placeholders"] = {"name": entry.title}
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
        """The device at the new address must use the entry's authentication
        mode. The entry's token, when it has one, is then tried there; a
        controller that does not hold it gets a new one."""
        probe, result, errors = await self._async_learn_mode()
        if probe is None:
            return result, errors
        if probe.auth is not (AuthMode.NONE if token is None else AuthMode.TOKEN):
            return self.async_abort(reason="different_auth_mode"), {}
        if probe.common is not None:
            return await self._async_finish(probe.common), {}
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


def _entry_mode(entry: ConfigEntry) -> AuthMode:
    """The authentication mode an entry was set up in: with a token or not."""
    return AuthMode.TOKEN if entry.data.get(CONF_TOKEN) else AuthMode.NONE


class SerinOptionsFlow(OptionsFlow):
    """Let the user enroll existing diagnostics separately from the default for new ones."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        coordinator: SerinCoordinator = entry.runtime_data
        choices = coordinator.polling.choices()
        if user_input is not None:
            follow = user_input[CONF_FOLLOW_POLLING]
            selected = user_input.get(CONF_MANAGED_READINGS, [])
            return self.async_create_entry(
                title="",
                data={
                    **entry.options,
                    CONF_FOLLOW_POLLING: follow,
                    CONF_MANAGED_READINGS: {
                        uid: reg.disabled_by is None
                        for uid, reg in choices.items()
                        if follow and uid in selected
                    },
                },
            )

        fields: dict[Any, Any] = {
            probatio.Required(
                CONF_FOLLOW_POLLING, default=entry.options.get(CONF_FOLLOW_POLLING, False)
            ): bool
        }
        if choices:
            options = []
            for uid, reg in choices.items():
                state = self.hass.states.get(reg.entity_id)
                name = state.name if state is not None else reg.name or reg.original_name
                options.append(SelectOptionDict(value=uid, label=f"{name} ({reg.entity_id})"))
            selected = [uid for uid in coordinator.polling.managed if uid in choices]
            fields[probatio.Optional(CONF_MANAGED_READINGS, default=selected)] = SelectSelector(
                SelectSelectorConfig(options=options, multiple=True, mode=SelectSelectorMode.LIST)
            )
        return self.async_show_form(step_id="init", data_schema=probatio.Schema(fields))
