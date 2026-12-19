"""Discovery: the TXT record and the DHCP host name (contract section 4)."""

from __future__ import annotations

import json
from pathlib import Path

import aiohttp
import pytest

from aioserin import DHCP_MATCHERS, ZEROCONF_MATCHER, Offer, TxtRecord, is_serin_hostname
from aioserin.const import AuthMode
from serin_mock import RunningMock

WIRE = Path(__file__).resolve().parents[3] / "fixtures" / "wire"

GOOD = {
    "txtvers": "1",
    "api": "1",
    "path": "/",
    "id": "02c0ffee0001",
    "vendor": "serin",
    "auth": "token",
    "common": "1",
}


@pytest.mark.parametrize("fixture", ["hub", "single"])
def test_the_fixtures_records_are_offered(fixture: str) -> None:
    properties = json.loads((WIRE / fixture / "txt.json").read_text())
    record = TxtRecord.parse(properties)
    assert record.offer() is Offer.OFFER
    assert record.common == 1
    assert record.id == properties["id"]
    assert record.auth_mode is AuthMode(properties["auth"])


async def test_the_mocks_record_is_offered(
    session: aiohttp.ClientSession, hub: RunningMock
) -> None:
    async with session.get(f"{hub.url}/_mock/txt") as resp:
        txt = (await resp.json())["txt"]
    record = TxtRecord.parse(txt)
    assert record.offer() is Offer.OFFER
    assert record.tier == txt.get("tier")
    assert (record.txtvers, record.api, record.path) == ("1", "1", "/")


def test_bytes_from_python_zeroconf_and_key_case() -> None:
    props: dict[bytes, bytes | None] = {k.upper().encode(): v.encode() for k, v in GOOD.items()}
    props[b"extra"] = None
    props[b"bad"] = b"\xff"
    record = TxtRecord.parse(props)
    assert record.offer() is Offer.OFFER
    assert record.vendor == "serin"


@pytest.mark.parametrize(
    ("change", "offer"),
    [
        ({"vendor": "other"}, Offer.NOT_SERIN),
        ({"vendor": None}, Offer.NOT_SERIN),
        ({"common": None}, Offer.NO_COMMON_API),  # serin-multi's Pro tier (4.1)
        ({"common": "x"}, Offer.NO_COMMON_API),
        ({"id": None}, Offer.NO_ID),  # S2: not conforming
        ({"id": "02C0FFEE0001"}, Offer.NO_ID),
        ({"id": "02c0ffee"}, Offer.NO_ID),
        ({"auth": "oauth"}, Offer.UNKNOWN_AUTH),
        ({"auth": None}, Offer.UNKNOWN_AUTH),
        ({"common": "0"}, Offer.VERSION_TOO_LOW),
    ],
)
def test_offer_decisions(change: dict[str, str | None], offer: Offer) -> None:
    props = dict(GOOD)
    for key, value in change.items():
        if value is None:
            props.pop(key)
        else:
            props[key] = value
    assert TxtRecord.parse(props).offer() is offer


def test_minimum_version_is_the_callers() -> None:
    record = TxtRecord.parse({**GOOD, "common": "2"})
    assert record.offer(min_version=2) is Offer.OFFER
    assert record.offer(min_version=3) is Offer.VERSION_TOO_LOW


def test_dhcp_host_name_and_matchers() -> None:
    assert is_serin_hostname("serin-3f2a")
    assert is_serin_hostname("Serin-3F2A")
    assert not is_serin_hostname("myserin-3f2a")
    assert ZEROCONF_MATCHER["properties"] == {"vendor": "serin"}
    assert {"hostname": "serin-*"} in DHCP_MATCHERS
