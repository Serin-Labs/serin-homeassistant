"""Sessions, tokens and the sign-in limit of a controller in mode `token`
(contract/common-api-v1.md section 5)."""

from __future__ import annotations

import hmac
import re
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

SCOPES = ("read", "respond", "control", "admin")
TOKEN_NAME = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
MAX_SESSIONS = 4
MAX_TOKENS = 8
LIMIT_FAILURES = 5
LIMIT_WINDOW_S = 60.0


@dataclass
class Token:
    name: str
    value: str
    scopes: frozenset[str]
    created_us: int


@dataclass
class Principal:
    """Who made a request: a token, a session, or nobody (mode `none`)."""

    kind: str  # "token", "session" or "none"
    scopes: frozenset[str]
    token: Token | None = None
    sid: str | None = None
    csrf: str | None = None


class Auth:
    def __init__(self, password: str | None) -> None:
        self.password = password
        self.sessions: OrderedDict[str, str] = OrderedDict()  # sid -> csrf
        self.tokens: dict[str, Token] = {}
        self.failures: deque[float] = deque()

    # ----- sign-in limit --------------------------------------------------------

    def limited(self) -> float | None:
        """Seconds to wait when the device-wide limit is armed, else None."""
        now = time.monotonic()
        while self.failures and now - self.failures[0] > LIMIT_WINDOW_S:
            self.failures.popleft()
        if len(self.failures) >= LIMIT_FAILURES:
            return LIMIT_WINDOW_S - (now - self.failures[0])
        return None

    def check_password(self, candidate: str) -> bool:
        assert self.password is not None
        ok = hmac.compare_digest(candidate.encode(), self.password.encode())
        if ok:
            self.failures.clear()
        else:
            self.failures.append(time.monotonic())
        return ok

    # ----- sessions -------------------------------------------------------------

    def open_session(self) -> tuple[str, str]:
        sid = secrets.token_hex(16)
        csrf = secrets.token_hex(16)
        self.sessions[sid] = csrf
        while len(self.sessions) > MAX_SESSIONS:
            self.sessions.popitem(last=False)  # the least recently used goes
        return sid, csrf

    def session(self, sid: str | None) -> str | None:
        if sid is None or sid not in self.sessions:
            return None
        self.sessions.move_to_end(sid)
        return self.sessions[sid]

    def close_session(self, sid: str) -> None:
        self.sessions.pop(sid, None)

    # ----- tokens ---------------------------------------------------------------

    def mint(self, name: str, scopes: frozenset[str], now_us: int) -> Token:
        token = Token(name, secrets.token_hex(32), scopes, now_us)
        self.tokens[name] = token
        return token

    def find_token(self, value: str) -> Token | None:
        for token in self.tokens.values():
            if hmac.compare_digest(token.value.encode(), value.encode()):
                return token
        return None

    def revoke(self, name: str) -> None:
        self.tokens.pop(name, None)

    def revoke_all(self) -> None:
        self.tokens.clear()

    def set_password(self, password: str | None) -> None:
        """Setting or changing the password revokes every token (section 5.1)."""
        self.password = password
        self.revoke_all()
        self.sessions.clear()


def parse_scopes(text: str) -> frozenset[str] | None:
    words = text.split(" ")
    if not text or any(w not in SCOPES for w in words) or len(set(words)) != len(words):
        return None
    return frozenset(words)
