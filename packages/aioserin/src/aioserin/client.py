"""The HTTP side of the Common API: the probe, the token flow, the static read,
commands and their read-back, clearing an issue, and revoking the token.

One :class:`SerinClient` sends one HTTP request at a time to its controller
(contract section 2). Use one client per controller.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote

import aiohttp
from yarl import URL

from .const import COMMON_API_VERSION, DEFAULT_PORT, SUBPROTOCOL, TOKEN_SCOPES, AuthMode, Kind
from .exceptions import (
    SerinApiError,
    SerinAuthenticationError,
    SerinBadCredentialsError,
    SerinCommandBusyError,
    SerinConnectionError,
    SerinControllerRestartingError,
    SerinDraftVersionError,
    SerinError,
    SerinHostNotRecognizedError,
    SerinIdentityMismatchError,
    SerinInsufficientScopeError,
    SerinNotCommonApiError,
    SerinPasswordRequiredError,
    SerinProtocolError,
    SerinRateLimitedError,
    SerinStaleRequestIdError,
    SerinTimeoutError,
    SerinTokenNameInUseError,
    SerinTokenStoreFullError,
    SerinUnavailableError,
    SerinVersionError,
)
from .models import (
    CommandResult,
    CommandValue,
    CommonDocument,
    ControllerHealth,
    MintedToken,
    ProbeResult,
)

_LOGGER = logging.getLogger(__name__)

TOKEN_NAME = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
ADM = re.compile(r"^[0-9a-f]{16}-[0-9a-f]{8}-$")
REQUEST_ID = re.compile(r"^[0-9a-f]{16}-[0-9a-f]{8}-[0-9a-f]{16}$")
SESSION_COOKIE = "serin_sid"
CSRF_HEADER = "X-Serin-CSRF"
DEFAULT_REQUEST_TIMEOUT_S = 10.0


def problem_slug(problem_type: object) -> str | None:
    """The slug of a Problem's ``type``: after ``#`` in an IANA URI, else
    after the last ``:`` (contract Appendix B). ``None`` for ``about:blank``
    or a type that is not text."""
    if not isinstance(problem_type, str) or not problem_type:
        return None
    if problem_type == "about:blank":
        return None
    if "#" in problem_type:
        return problem_type.rsplit("#", 1)[1] or None
    return problem_type.rsplit(":", 1)[-1] or None


def make_request_id(adm: str) -> str:
    """A fresh request id: the admission prefix and 16 random hex digits (10.2)."""
    if not ADM.match(adm):
        raise SerinProtocolError(f"malformed admission prefix {adm!r}")
    return adm + secrets.token_hex(8)


def token_name_for(instance_id: str, prefix: str = "ha") -> str:
    """A token name of the form ``<prefix>-<first 8 hex digits>`` (contract
    5.2, step 3), e.g. ``ha-0f1e2d3c`` from Home Assistant's instance id."""
    digits = "".join(c for c in instance_id.lower() if c in "0123456789abcdef")[:8]
    if len(digits) < 8:
        raise ValueError("the instance id holds fewer than 8 hex digits")
    name = f"{prefix}-{digits}"
    if not TOKEN_NAME.match(name):
        raise ValueError(f"not a valid token name: {name!r}")
    return name


@dataclass(frozen=True, slots=True)
class Answer:
    """One HTTP answer, read in full."""

    status: int
    headers: Mapping[str, str]
    body: Any
    cookies: Mapping[str, str]

    @property
    def slug(self) -> str | None:
        if isinstance(self.body, dict):
            return problem_slug(self.body.get("type"))
        return None

    @property
    def problem(self) -> dict[str, Any] | None:
        return self.body if isinstance(self.body, dict) and "type" in self.body else None


class SerinClient:
    """HTTP access to one controller.

    ``session`` is the caller's :class:`aiohttp.ClientSession`; the client
    never closes it. ``host`` is an IPv4 address or a host name such as
    ``serin-3f2a.local``. ``token`` is the API token in mode ``token``, or
    ``None`` in mode ``none``.

    The session's cookie jar does not matter: the token flow carries its
    session cookie itself, so a jar that refuses cookies of IP hosts (the
    aiohttp default) works, and the flow removes the cookie from the jar when
    it signs out.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        *,
        port: int = DEFAULT_PORT,
        token: str | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
        min_version: int = COMMON_API_VERSION,
    ) -> None:
        self._session = session
        self.host = host
        self.port = port
        self.token = token
        self.request_timeout = request_timeout
        self.min_version = min_version
        self._lock = asyncio.Lock()
        self.base_url = URL.build(scheme="http", host=host, port=port)

    @property
    def session(self) -> aiohttp.ClientSession:
        return self._session

    @property
    def stream_url(self) -> URL:
        return URL.build(scheme="ws", host=self.host, port=self.port, path="/api/v1/stream")

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    # ----- transport ----------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        empty_body: bool = False,
        bearer: bool = True,
        headers: Mapping[str, str] | None = None,
        cookies: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> Answer:
        """One request, under the client's one-request-at-a-time lock."""
        hdrs: dict[str, str] = dict(headers or {})
        if bearer:
            hdrs.update(self.auth_headers())
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            hdrs["Content-Type"] = "application/json"
        elif empty_body:
            data = b""
        url = self.base_url.with_path(path)
        if params:
            url = url.with_query(params)
        async with self._lock:
            try:
                async with self._session.request(
                    method,
                    url,
                    data=data,
                    headers=hdrs,
                    cookies=dict(cookies) if cookies else None,
                    timeout=aiohttp.ClientTimeout(total=self.request_timeout),
                    allow_redirects=False,
                ) as resp:
                    raw = await resp.read()
                    jar = {name: morsel.value for name, morsel in resp.cookies.items()}
                    parsed: Any = None
                    if raw:
                        with contextlib.suppress(ValueError):
                            parsed = json.loads(raw)
                    return Answer(resp.status, dict(resp.headers), parsed, jar)
            except TimeoutError as err:
                raise SerinTimeoutError(f"{method} {path}: timed out") from err
            except aiohttp.ClientError as err:
                raise SerinConnectionError(f"{method} {path}: {err}") from err

    def raise_for(self, answer: Answer, what: str) -> NoReturn:
        """Raise the exception an error answer stands for."""
        status, slug, problem = answer.status, answer.slug, answer.problem
        kw: dict[str, Any] = {"status": status, "slug": slug, "problem": problem}
        message = f"{what}: {status}" + (f" {slug}" if slug else "")
        if status == 401:
            # The body of a 401 is not read (Appendix B).
            raise SerinAuthenticationError(message, **kw)
        if status == 403 and slug == "insufficient-scope":
            scope = problem.get("required_scope") if problem else None
            raise SerinInsufficientScopeError(
                message, required_scope=scope if isinstance(scope, str) else None, **kw
            )
        if status == 429:
            raise SerinRateLimitedError(
                message, retry_after=_retry_after(answer.headers.get("Retry-After")), **kw
            )
        if status == 421 or slug == "host-not-recognized":
            raise SerinHostNotRecognizedError(message, **kw)
        if status == 503:
            raise SerinUnavailableError(message, **kw)
        if status == 507 or slug == "token-store-full":
            raise SerinTokenStoreFullError(message, **kw)
        if slug == "command-busy":
            raise SerinCommandBusyError(message, **kw)
        if slug == "stale-request-id":
            raise SerinStaleRequestIdError(message, **kw)
        if slug == "device-restarting":
            raise SerinControllerRestartingError(message, **kw)
        raise SerinApiError(message, **kw)

    # ----- finding the controller (4.3, 4.4) ---------------------------------

    async def probe(self) -> ProbeResult:
        """``GET /api/v1/common`` with no credential: learn the mode (4.3).

        Raises :class:`SerinNotCommonApiError` for any other answer, and
        :class:`SerinConnectionError` when there is no HTTP answer."""
        answer = await self.request("GET", "/api/v1/common", bearer=False)
        if answer.status == 401:
            challenge = answer.headers.get("WWW-Authenticate", "")
            if challenge.split(" ", 1)[0].lower() == "bearer":
                return ProbeResult(AuthMode.TOKEN)
            raise SerinNotCommonApiError("401 without WWW-Authenticate: Bearer", status=401)
        if answer.status != 200:
            raise SerinNotCommonApiError(f"GET /api/v1/common answered {answer.status}",
                                         status=answer.status)  # fmt: skip
        try:
            document = CommonDocument.parse(answer.body)
        except SerinProtocolError as err:
            raise SerinNotCommonApiError(f"not a Common API document: {err}") from err
        self.check_version(document)
        return ProbeResult(AuthMode.NONE, document)

    def check_version(self, document: CommonDocument) -> None:
        """Raise when the document's version is a draft or below the minimum."""
        if document.version == 0:
            raise SerinDraftVersionError(0, self.min_version)
        if document.version < self.min_version:
            raise SerinVersionError(document.version, self.min_version)

    async def get_common(self, *, expected_id: str | None = None) -> CommonDocument:
        """``GET /api/v1/common`` (section 7). With ``expected_id``, checks
        that ``device.device_id`` equals it (4.4)."""
        answer = await self.request("GET", "/api/v1/common")
        if answer.status != 200:
            self.raise_for(answer, "GET /api/v1/common")
        document = CommonDocument.parse(answer.body)
        self.check_version(document)
        if expected_id is not None and document.device.device_id != expected_id:
            raise SerinIdentityMismatchError(expected_id, document.device.device_id)
        return document

    # ----- the controller's health (6.1) -------------------------------------

    async def get_health(self) -> ControllerHealth | None:
        """``GET /api/v1/device`` (6.1): the controller's health, an optional
        route. ``None`` when the controller does not serve it (``404``).

        The contract asks a client to read it at most once a minute, and
        once when its stream attaches again, and only while its stream is
        attached; the caller keeps to that. ``503`` raises
        :class:`SerinUnavailableError`."""
        answer = await self.request("GET", "/api/v1/device")
        if answer.status == 404:
            return None
        if answer.status != 200:
            self.raise_for(answer, "GET /api/v1/device")
        return ControllerHealth.parse(answer.body)

    # ----- the token flow (5.2, 5.4) -----------------------------------------

    async def obtain_token(self, name: str, password: str | None = None) -> MintedToken:
        """Mint a token named ``name`` with the scopes ``read respond control``
        (contract 5.2) and keep it as this client's token.

        ``password`` is used for one sign-in attempt and not kept. Without one,
        a controller with a password raises :class:`SerinPasswordRequiredError`
        and the caller asks the user once. A wrong password raises
        :class:`SerinBadCredentialsError`; the library never tries again. On
        ``409 token-name-in-use`` it deletes the token of exactly ``name`` and
        mints once more (owner ruling R4). It always signs out of a session it
        opened (S4).
        """
        if not TOKEN_NAME.match(name):
            raise ValueError(f"not a valid token name: {name!r}")
        session = await self._sign_in(password)
        del password  # discarded (5.2, step 5)
        try:
            minted = await self._mint(name, session)
        finally:
            await self._sign_out(session)
        self.token = minted.value
        return minted

    async def _sign_in(self, password: str | None) -> tuple[str, str]:
        answer = await self.request("POST", "/api/v1/auth/login", empty_body=True, bearer=False)
        if answer.status == 400:
            if password is None:
                raise SerinPasswordRequiredError("the controller has a password", status=400)
            answer = await self.request(
                "POST", "/api/v1/auth/login", body={"password": password}, bearer=False
            )
            if answer.status == 401:
                raise SerinBadCredentialsError(
                    "wrong password", status=401, slug=answer.slug, problem=answer.problem
                )
        if answer.status != 200:
            self.raise_for(answer, "POST /api/v1/auth/login")
        sid = answer.cookies.get(SESSION_COOKIE)
        csrf = answer.body.get("csrf") if isinstance(answer.body, dict) else None
        if not sid or not isinstance(csrf, str):
            # The session may be open; without its cookie it cannot be closed.
            raise SerinProtocolError("sign-in answered 200 without serin_sid or csrf")
        return sid, csrf

    def _session_args(self, session: tuple[str, str]) -> dict[str, Any]:
        sid, csrf = session
        return {"bearer": False, "cookies": {SESSION_COOKIE: sid}, "headers": {CSRF_HEADER: csrf}}

    async def _mint(self, name: str, session: tuple[str, str]) -> MintedToken:
        body = {"name": name, "scopes": TOKEN_SCOPES}
        args = self._session_args(session)
        answer = await self.request("POST", "/api/v1/tokens", body=body, **args)
        if answer.status == 409 and answer.slug == "token-name-in-use":
            # R4: delete the token of exactly this name, then mint once more.
            deleted = await self.request("DELETE", f"/api/v1/tokens/{quote(name)}", **args)
            if deleted.status not in (204, 404):
                self.raise_for(deleted, f"DELETE /api/v1/tokens/{name}")
            answer = await self.request("POST", "/api/v1/tokens", body=body, **args)
            if answer.status == 409 and answer.slug == "token-name-in-use":
                raise SerinTokenNameInUseError(
                    f"a token named {name} exists", status=409, slug=answer.slug,
                    problem=answer.problem,
                )  # fmt: skip
        if answer.status != 201:
            self.raise_for(answer, "POST /api/v1/tokens")
        doc = answer.body if isinstance(answer.body, dict) else {}
        value = doc.get("value")
        if not isinstance(value, str) or not value:
            raise SerinProtocolError("token minted without a value")
        scopes = doc.get("scopes")
        return MintedToken(
            name=str(doc.get("name", name)),
            value=value,
            scopes=scopes if isinstance(scopes, str) else TOKEN_SCOPES,
        )

    async def _sign_out(self, session: tuple[str, str]) -> None:
        """5.2 step 4, also after a failed mint (S4). A failure is logged."""
        try:
            answer = await self.request(
                "POST", "/api/v1/auth/logout", **self._session_args(session)
            )
            if answer.status != 204:
                _LOGGER.debug("sign-out answered %s", answer.status)
        except SerinError as err:
            _LOGGER.debug("sign-out failed: %s", err)
        finally:
            self._forget_session_cookie()

    def _forget_session_cookie(self) -> None:
        jar = self._session.cookie_jar
        with contextlib.suppress(Exception):
            jar.clear(lambda m: m.key == SESSION_COOKIE and m["domain"] in (self.host, ""))

    async def revoke_token(self) -> bool:
        """``DELETE /api/v1/token`` (5.4): revoke this client's own token.

        ``True`` when revoked; ``False`` when there is no token or the
        controller no longer holds it (``401``). The client forgets the token
        either way. Not called in mode ``none``."""
        if not self.token:
            return False
        answer = await self.request("DELETE", "/api/v1/token")
        if answer.status == 204:
            self.token = None
            return True
        if answer.status == 401:
            self.token = None
            return False
        self.raise_for(answer, "DELETE /api/v1/token")

    # ----- commands (10, 10.7, 10.8) -----------------------------------------

    async def post_zone_command(
        self, zone_id: str, request_id: str, kind: str, value: CommandValue
    ) -> CommandResult | None:
        """``POST /api/v1/zones/{zone_id}/commands``. The result when the answer
        is ``200``; ``None`` when admitted (``202``) and the outcome follows on
        the stream."""
        path = f"/api/v1/zones/{quote(zone_id, safe='')}/commands"
        body = {"request_id": request_id, "kind": kind, "value": value}
        answer = await self.request("POST", path, body=body)
        return self._command_answer(answer, f"POST {path}", kind, value, zone_id=zone_id)

    async def get_zone_command(
        self, zone_id: str, request_id: str, *, kind: str = "", value: CommandValue = ""
    ) -> CommandResult | None:
        """``GET /api/v1/zones/{zone_id}/commands/{request_id}`` (10.7). ``None``
        while the command runs."""
        path = f"/api/v1/zones/{quote(zone_id, safe='')}/commands/{quote(request_id)}"
        answer = await self.request("GET", path)
        return self._command_answer(
            answer, f"GET {path}", kind, value, zone_id=zone_id, source="readback"
        )

    async def post_unit_command(
        self,
        addr: int,
        request_id: str,
        kind: str = Kind.FILTER_RESET,
        value: str = "confirmed",
    ) -> CommandResult | None:
        """``POST /api/v1/units/{addr}/commands`` (10.8)."""
        path = f"/api/v1/units/{int(addr)}/commands"
        body = {"request_id": request_id, "kind": str(kind), "value": value}
        answer = await self.request("POST", path, body=body)
        return self._command_answer(answer, f"POST {path}", str(kind), value, unit=addr)

    async def get_unit_command(
        self,
        addr: int,
        request_id: str,
        kind: str = Kind.FILTER_RESET,
        value: str = "confirmed",
    ) -> CommandResult | None:
        """``GET /api/v1/commands/{request_id}?unit=&kind=&value=`` (10.8)."""
        path = f"/api/v1/commands/{quote(request_id)}"
        params = {"unit": str(int(addr)), "kind": str(kind), "value": value}
        answer = await self.request("GET", path, params=params)
        return self._command_answer(
            answer, f"GET {path}", str(kind), value, unit=addr, source="readback"
        )

    def _command_answer(
        self,
        answer: Answer,
        what: str,
        kind: str,
        value: CommandValue,
        *,
        zone_id: str | None = None,
        unit: int | None = None,
        source: str = "post",
    ) -> CommandResult | None:
        if answer.status == 202:
            return None
        if answer.status == 200:
            return CommandResult.from_document(
                answer.body, source=source, kind=kind, value=value, zone_id=zone_id, unit=unit
            )
        self.raise_for(answer, what)

    # ----- issues (11.3) ------------------------------------------------------

    async def clear_issue(self, definition: str, subject: int) -> int | None:
        """``POST /api/v1/conditions/{def}/{subject}/clear``. Returns ``seq``.
        Only ``unit_fault_recorded`` is cleared this way; a ``cond`` message
        with ``state`` ``cleared`` follows. ``404 no-such-condition``, ``409
        verb-not-legal`` and ``409 wrong-state`` raise :class:`SerinApiError`
        with that ``slug``."""
        path = f"/api/v1/conditions/{quote(definition, safe='')}/{int(subject)}/clear"
        answer = await self.request("POST", path, empty_body=True)
        if answer.status != 200:
            self.raise_for(answer, f"POST {path}")
        seq = answer.body.get("seq") if isinstance(answer.body, dict) else None
        return seq if isinstance(seq, int) else None

    # ----- the stream handshake ----------------------------------------------

    async def ws_connect(
        self, *, heartbeat: float | None = None
    ) -> aiohttp.ClientWebSocketResponse:
        """Open the stream's WebSocket (9.1): subprotocol ``serin.v1``, the
        bearer token on the handshake, and no query string (S14)."""
        try:
            ws = await self._session.ws_connect(
                self.stream_url,
                protocols=(SUBPROTOCOL,),
                headers=self.auth_headers(),
                autoping=True,
                heartbeat=heartbeat,
                max_msg_size=64 * 1024,
                timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=self.request_timeout),
            )
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise SerinAuthenticationError("stream handshake: 401", status=401) from err
            raise SerinNotCommonApiError(
                f"stream handshake answered {err.status}", status=err.status
            ) from err
        except TimeoutError as err:
            raise SerinTimeoutError("stream handshake timed out") from err
        except aiohttp.ClientError as err:
            raise SerinConnectionError(f"stream handshake: {err}") from err
        if ws.protocol != SUBPROTOCOL:
            await ws.close()
            raise SerinProtocolError(f"stream subprotocol {ws.protocol!r}, not {SUBPROTOCOL}")
        return ws


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None
