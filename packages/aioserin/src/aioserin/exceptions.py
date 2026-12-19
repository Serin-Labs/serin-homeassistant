"""The exceptions aioserin raises.

Every exception is a :class:`SerinError`. An error that came from a Problem
Details answer (contract Appendix B) carries its HTTP ``status``, the
``slug`` of its type (the part after the last ``:``, or after ``#`` in an
IANA URI) and the parsed ``problem`` body. A client branches on the class or
on ``slug``, never on the problem's ``title``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .models import CommandResult


class SerinError(Exception):
    """The base of every aioserin error."""

    def __init__(
        self,
        message: str = "",
        *,
        status: int | None = None,
        slug: str | None = None,
        problem: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or self.__class__.__name__)
        self.status = status
        self.slug = slug
        self.problem = problem


class SerinConnectionError(SerinError):
    """The controller did not answer: refused, unreachable, reset or timed out."""


class SerinTimeoutError(SerinConnectionError):
    """A request or the stream timed out."""


class SerinProtocolError(SerinError):
    """The controller sent something this contract does not allow: a document
    or message without a required member, an answer of an unexpected status,
    or a stream without the ``serin.v1`` subprotocol."""


class SerinNotCommonApiError(SerinError):
    """The host is not a Serin controller that serves the Common API
    (contract 4.3), or its TXT record is not one a client offers (4.1)."""


class SerinIdentityMismatchError(SerinError):
    """``device.device_id`` differs from the identifier the client expected
    (contract 4.4)."""

    def __init__(self, expected: str, actual: str) -> None:
        super().__init__(f"expected controller {expected}, found {actual}")
        self.expected = expected
        self.actual = actual


class SerinVersionError(SerinError):
    """The controller serves a Common API version below the client's minimum
    (contract section 3). The user updates the controller's firmware."""

    def __init__(self, version: int, minimum: int) -> None:
        super().__init__(f"Common API version {version} is below the minimum {minimum}")
        self.version = version
        self.minimum = minimum


class SerinDraftVersionError(SerinVersionError):
    """The controller serves a draft: ``common.version`` is ``0`` (contract 7.1)."""


# ----- authentication -----------------------------------------------------------


class SerinAuthError(SerinError):
    """A problem with authentication or authorization."""


class SerinAuthenticationError(SerinAuthError):
    """The credential is missing, invalid, expired or revoked: an HTTP ``401``
    or stream close ``4002``. Sending the same token again cannot succeed;
    the client reauthenticates (contract 5.3)."""


class SerinBadCredentialsError(SerinAuthenticationError):
    """The password was wrong (``401 bad-credentials``). The library never
    retries: the sign-in limit is device-wide (contract 5.2)."""


class SerinPasswordRequiredError(SerinAuthError):
    """The controller has a password; ask the user for it once (contract 5.2,
    step 1 answered ``400``)."""


class SerinRateLimitedError(SerinAuthError):
    """Too many wrong passwords on this controller (``429 rate-limited``)."""

    def __init__(self, message: str = "", *, retry_after: float | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.retry_after = retry_after


class SerinHostNotRecognizedError(SerinAuthError):
    """A password-free controller did not recognize the ``Host`` the client
    used (``421 host-not-recognized``). The user enters the controller's IP
    address or its ``serin-xxxx.local`` name."""


class SerinInsufficientScopeError(SerinAuthError):
    """The token lacks a scope (``403 insufficient-scope`` or stream close
    ``4003``): a setup error. Reauthenticating mints a token with the scopes."""

    def __init__(self, message: str = "", *, required_scope: str | None = None, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.required_scope = required_scope


class SerinTokenNameInUseError(SerinAuthError):
    """A token of the client's name still exists after the client deleted it
    and minted again (the second ``409 token-name-in-use``, contract 5.2)."""


class SerinTokenStoreFullError(SerinAuthError):
    """The controller holds as many tokens as it can (``507``). The user
    deletes one in the controller's settings."""


# ----- answers ------------------------------------------------------------------


class SerinApiError(SerinError):
    """A Problem Details answer with no more specific class. Branch on
    ``slug``."""


class SerinUnavailableError(SerinApiError):
    """The controller cannot serve now (``503 temporary-reduced-capacity``)."""


# ----- commands -----------------------------------------------------------------


class SerinCommandError(SerinError):
    """A command was not carried out. ``result`` holds the outcome when one
    is known."""

    def __init__(
        self, message: str = "", *, result: CommandResult | None = None, **kw: Any
    ) -> None:
        super().__init__(message, **kw)
        self.result = result


class SerinValidationError(SerinCommandError):
    """The library refused to send a command: a kind the target does not
    offer now, a word outside its ``enum``, a setpoint off the grid or out of
    range, or a setpoint in ``fan`` mode (contract R6). Nothing was sent."""


class SerinCommandNotSentError(SerinCommandError):
    """The outcome was ``not_sent``. ``reason`` is the ``ns_reason`` word and
    ``category`` says what a user can do (contract 10.6)."""

    def __init__(self, message: str = "", *, reason: str, category: str, **kw: Any) -> None:
        super().__init__(message, **kw)
        self.reason = reason
        self.category = category


class SerinCommandUnconfirmedError(SerinCommandError):
    """The outcome was ``unconfirmed``: a frame went out and a member did not
    confirm. The write may have landed; do not retry blindly (contract 10.5)."""


class SerinCommandBusyError(SerinCommandError):
    """Another command was running, also after the one retry (``409
    command-busy``)."""


class SerinStaleRequestIdError(SerinCommandError):
    """The request id's admission generation had retired, also after the one
    retry with a new id (``409 stale-request-id``)."""


class SerinControllerRestartingError(SerinCommandError):
    """The controller is about to restart; nothing was admitted (``409
    device-restarting``)."""


class SerinCommandTimeoutError(SerinCommandError):
    """No outcome arrived within the wait and none could be read by id
    (contract 10.6). The stream is attached again."""


class SerinNotReadyError(SerinCommandError):
    """The stream has not delivered an admission prefix (``adm``) yet, so no
    request id can be made."""


# ----- the stream ---------------------------------------------------------------


class SerinStreamError(SerinError):
    """The stream ended or could not be used."""


class SerinStreamClosedError(SerinStreamError):
    """The controller closed the stream. ``code`` and ``reason`` are those of
    the CLOSE frame; ``1006`` when the connection ended without one."""

    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(f"stream closed {code} {reason}".strip())
        self.code = code
        self.reason = reason


class SerinStreamGapError(SerinStreamError):
    """A message number ``n`` was missing or out of order: a message was lost
    (contract 9.3)."""

    def __init__(self, expected: int, got: object) -> None:
        super().__init__(f"expected message n={expected}, got {got!r}")
        self.expected = expected
        self.got = got


class SerinHeartbeatTimeoutError(SerinStreamError, SerinTimeoutError):
    """No ``boundary`` for the heartbeat timeout (75 s, contract S18)."""
