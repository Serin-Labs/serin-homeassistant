"""Finding a controller: the mDNS TXT record and the DHCP host name
(contract section 4)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from .const import COMMON_API_VERSION, AuthMode

DEVICE_ID = re.compile(r"^[0-9a-f]{12}$")
DHCP_HOSTNAME = re.compile(r"^serin-", re.IGNORECASE)

#: Home Assistant's matchers (contract 4.1, 4.2), for a manifest.
ZEROCONF_MATCHER = {"type": "_http._tcp.local.", "properties": {"vendor": "serin"}}
DHCP_MATCHERS = ({"hostname": "serin-*"}, {"registered_devices": True})


class Offer(StrEnum):
    """Whether a client offers a discovered host, and if not, why."""

    #: A Serin controller that serves a Common API version the client knows.
    OFFER = "offer"
    #: No ``vendor=serin``: not a Serin controller.
    NOT_SERIN = "not_serin"
    #: ``vendor=serin`` without ``common``: a Serin controller that does not
    #: serve the Common API (serin-multi's Pro tier). Not offered (4.1).
    NO_COMMON_API = "no_common_api"
    #: No valid ``id``: not conforming (S2); a client cannot confirm it (4.4).
    NO_ID = "no_id"
    #: An ``auth`` word the client does not know (section 2).
    UNKNOWN_AUTH = "unknown_auth"
    #: A ``common`` version below the client's minimum: the user updates the
    #: controller's firmware (section 3).
    VERSION_TOO_LOW = "version_too_low"


def _text(value: str | bytes | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return value


@dataclass(frozen=True, slots=True)
class TxtRecord:
    """A controller's TXT record (contract 4.1). Every member is ``None`` when
    its key is absent or unreadable."""

    vendor: str | None
    id: str | None
    auth: str | None
    common: int | None
    txtvers: str | None = None
    api: str | None = None
    tier: str | None = None
    path: str | None = None

    @staticmethod
    def parse(properties: Mapping[str, str | None] | Mapping[bytes, bytes | None]) -> TxtRecord:
        """From Home Assistant's ``ZeroconfServiceInfo.properties`` (text) or
        python-zeroconf's ``ServiceInfo.properties`` (bytes). Keys are
        compared without case, as DNS-SD asks; values are kept as sent."""
        record: dict[str, str | None] = {}
        for key, value in properties.items():
            name = _text(key)
            if name is not None:
                record[name.lower()] = _text(value)
        common_text = record.get("common")
        common = None
        if common_text is not None and common_text.isascii() and common_text.isdigit():
            common = int(common_text)
        return TxtRecord(
            vendor=record.get("vendor"),
            id=record.get("id"),
            auth=record.get("auth"),
            common=common,
            txtvers=record.get("txtvers"),
            api=record.get("api"),
            tier=record.get("tier"),
            path=record.get("path"),
        )

    @property
    def auth_mode(self) -> AuthMode | None:
        try:
            return AuthMode(self.auth) if self.auth is not None else None
        except ValueError:
            return None

    def offer(self, min_version: int = COMMON_API_VERSION) -> Offer:
        """Whether a client offers this host (contract 4.1, section 3)."""
        if self.vendor != "serin":
            return Offer.NOT_SERIN
        if self.common is None:
            return Offer.NO_COMMON_API
        if self.id is None or not DEVICE_ID.match(self.id):
            return Offer.NO_ID
        if self.auth_mode is None:
            return Offer.UNKNOWN_AUTH
        if self.common < min_version:
            return Offer.VERSION_TOO_LOW
        return Offer.OFFER


def is_serin_hostname(hostname: str) -> bool:
    """A DHCP host name that starts with ``serin-`` in any case (4.2)."""
    return bool(DHCP_HOSTNAME.match(hostname))
