"""Custom exceptions for business logic.

This module defines domain-specific exceptions that represent business errors.
These exceptions are caught by global exception handlers and converted to
appropriate HTTP responses with consistent error codes.
"""

from __future__ import annotations

import ipaddress
import json
import re
from typing import TYPE_CHECKING, Any

import aiohttp

from serving.utils import context as req_ctx
from serving.utils.errors import TRUNCATED_SUFFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


class HybridInferenceError(Exception):
    """Base exception for all business errors."""

    pass


class SelfDeleteRefused(Exception):
    """The account could no longer delete itself when its deletion ran.

    Raised from inside the soft-delete transaction when, under the row lock,
    the account is no longer active or has become an administrator since the
    route checked it. Nothing has been changed when it is raised.
    """


class JoinCodeUnavailableError(Exception):
    """The join code had no use left when the account was being created.

    Raised from inside the account's transaction, so nothing was stored: the
    code expired, was revoked, lost its tag, or gave its last use to another
    sign-up after the route looked it up.
    """


class HardDeleteStateChanged(Exception):
    """The target account's state changed during hard-delete.

    Raised when the erasure-fence status revalidation (issue #1421) detects
    that a concurrent resume reactivated the account after the router-level
    soft-deleted check. The hard-delete workflow must abort without purging
    responses or operationally-linked rows, leaving the account active.
    """

    pass


class UserFacingError(HybridInferenceError):
    """Marker base for exceptions whose message is safe to surface verbatim.

    Subclasses' str(exc) is passed through scrub_error_for_user unchanged
    (with a request_id suffix appended).
    """

    pass


# Authentication errors
class AuthenticationError(UserFacingError):
    """Authentication related errors."""

    pass


class LoginNameTakenError(UserFacingError):
    """Another account already holds this login name (compared case-insensitively)."""

    def __init__(self, login_name: str):
        self.login_name = login_name
        super().__init__(f"Login name '{login_name}' is already in use")


class AccountSuspendedError(AuthenticationError):
    """Account is suspended.

    ``suspension_message`` is an optional admin-authored note explaining the
    suspension; it is surfaced to the user (e.g. on the login page) when set.
    """

    def __init__(self, status: str, suspension_message: str | None = None):
        self.status = status
        self.suspension_message = suspension_message
        super().__init__(f"Account is {status}")


#: What a sign-in with a wrong name or password is told, whatever was wrong.
WRONG_CREDENTIALS_DETAIL = "Invalid email or password"


class SsoSignInRequiredError(AuthenticationError):
    """A password sign-in failed for an address whose organization signs in through SSO.

    Raised in place of the plain refusal of a wrong name or password, with the
    same status and the same message, for every address of such a domain: it
    adds the name of the connection the organization's accounts sign in
    through, and says nothing about the account that was tried.
    """

    def __init__(self, provider_name: str):
        self.provider_name = provider_name
        super().__init__(WRONG_CREDENTIALS_DETAIL)


class TwoFactorRequiredError(AuthenticationError):
    """The session has to give a code from the account's authenticator first.

    ``reason`` says what is missing, in the words of
    ``serving.auth.two_factor``: ``enrollment`` (the account has no
    authenticator yet), ``unverified`` (this session has never given a code),
    ``environment_changed`` (it gave one from a different kind of client) or
    ``stale`` (too long ago for a change that outlasts the session).
    """

    def __init__(self, reason: str, action: str | None = None):
        self.reason = reason
        self.action = action
        super().__init__(f"Two-factor verification required ({reason})")


class AdminConfirmationRequiredError(AuthenticationError):
    """A change needs the signed-in administrator to confirm it, and the request did not.

    Raised before any proof is checked, so asking costs no sign-in attempt. The
    console then asks for a password, or for the code or fresh single sign-on
    the account confirms with instead, and sends the request again with it.
    ``action`` names the change, as the start of a sentence.
    """

    def __init__(self, action: str):
        self.action = action
        super().__init__(f"{action} needs the administrator's confirmation")


# User management errors
class UserNotFoundError(UserFacingError):
    """User not found."""

    pass


class ProjectNotFoundError(UserFacingError):
    """The project is absent, archived, or owned by another account."""


class ProjectLimitReachedError(UserFacingError):
    """The account already holds as many active projects as it may."""

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(f"An account may hold at most {limit} active projects")


class APIKeyLimitReachedError(UserFacingError):
    """The account already holds as many active API keys as it may."""

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(f"An account may hold at most {limit} active API keys")


class ApplicationAccountLimitReachedError(UserFacingError):
    """The application made as many accounts in the last hour as the deployment allows."""

    def __init__(self, limit: int):
        self.limit = limit
        super().__init__(f"An application may make at most {limit} accounts an hour")


class KeyOwnerSuspendedError(UserFacingError):
    """The account is suspended, so it gets no new API key."""

    #: What a route answers with. Fixed text: a response never carries the
    #: text of an exception.
    MESSAGE = "This account is suspended and cannot be given an API key."

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


class KeyOwnerDeletedError(KeyOwnerSuspendedError):
    """The account is deleted, so it gets no new API key."""

    MESSAGE = "This account is deleted and cannot be given an API key."


class AccountKeysSuspendedError(KeyOwnerSuspendedError):
    """An administrator suspended the account's API keys, so it gets no new one.

    The status an administrator sets on an account's keys is the account's
    (``update_key``): until they are resumed or revoked, no key is added to the
    account, none of its keys is given a new secret, and its owner revokes none
    of the suspended ones, by archiving their project either.
    """

    MESSAGE = (
        "This account's API keys are suspended, so it cannot be given a new one until "
        "an administrator resumes or revokes them."
    )


class AccountKeysExpiredError(UserFacingError):
    """The expiry an administrator set on the account's API keys has passed, so it gets no new one.

    That expiry is the account's (``update_key``), and a key the account gets
    later expires no later than it. Once it has passed, a key added to the
    account, or one given a new secret, would be expired from the start, so
    none is until an administrator extends the account's keys. The account
    itself is not suspended.
    """

    #: What a route answers with. Fixed text, as for :class:`KeyOwnerSuspendedError`.
    MESSAGE = (
        "This account's API keys have expired, so it cannot be given a new one until "
        "an administrator extends them."
    )

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


class AmbiguousAPIKeyError(UserFacingError):
    """The account holds several active API keys and the request named none."""

    def __init__(self) -> None:
        super().__init__("The account holds several active API keys; name one by its prefix")


#: The error ``code`` an on-demand deployment answers 503 with while the model
#: it serves is waiting for capacity it does not have yet (a cluster job queued
#: for a node). See :class:`UpstreamModelQueued`.
MODEL_QUEUED_CODE = "model_queued"


class UpstreamModelQueued(aiohttp.ClientResponseError):
    """The upstream answered 503 ``model_queued``: the model is waiting for capacity.

    An on-demand deployment (a cluster job, for instance) says this while the
    model it serves is queued and nothing is wrong with it. It is not a failure
    of the endpoint: the breaker does not count it, the failed-request alerts
    leave it out, and a batch request answered with it goes back to the queue
    without spending an attempt. The caller still gets the 503 and its message.

    ``retry_after`` is the upstream's ``Retry-After`` in seconds, ``None`` when
    it sent none or one this does not read (an HTTP date).
    """

    retry_after: float | None = None


#: How the ``api_logs.error`` of a request answered :class:`UpstreamModelQueued`
#: starts: ``utils.errors.format_exception_for_db`` prefixes the class name. Any
#: other 503 starts otherwise and is still an error.
MODEL_QUEUED_ERROR_PREFIX = f"{UpstreamModelQueued.__name__}:"


def is_model_queued_log_error(error: str | None) -> bool:
    """Return whether a stored ``api_logs.error`` is a "model queued" answer.

    Such a request waited for capacity and nothing ran: a log display shows it
    as a wait, not as a failed request.
    """
    return error is not None and error.startswith(MODEL_QUEUED_ERROR_PREFIX)


def not_model_queued_log_sql(column_prefix: str = "") -> str:
    """Return SQL that is true for an ``api_logs`` row not logged from a "model queued" answer.

    ``column_prefix`` is the table alias with its dot (``"l."``), or empty. A row
    with no ``error`` is not one.
    """
    error = f"{column_prefix}error"
    return f"({error} IS NULL OR {error} NOT LIKE '{MODEL_QUEUED_ERROR_PREFIX}%')"


#: The error ``code`` an on-demand deployment's proxy answers 504 with when the
#: backend took longer than the proxy waits for one request. See
#: :class:`UpstreamRequestTimedOut`.
UPSTREAM_TIMEOUT_CODE = "upstream_timeout"


class UpstreamRequestTimedOut(aiohttp.ClientResponseError):
    """The upstream proxy answered 504 ``upstream_timeout``: one request ran too long.

    The proxy in front of an on-demand deployment gives each request a fixed
    time to finish. A request that asks for a long generation can outrun it
    while the backend keeps serving everything else, so this says the request
    was too long, not that the endpoint is down: the breaker does not count it.
    The caller still gets the 504, and a batch item answered with it fails
    without a retry.
    """


def _upstream_error_code(body: str | None) -> str | None:
    """Return the ``error.code`` of an OpenAI-style upstream error body, if any."""
    if not body:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        # RecursionError: nested deeper than the parser goes (_message_from_json).
        return None
    error = data.get("error") if isinstance(data, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def is_model_queued_body(body: str | None) -> bool:
    """Return whether an upstream error body is the ``model_queued`` answer."""
    return _upstream_error_code(body) == MODEL_QUEUED_CODE


def is_upstream_timeout_body(body: str | None) -> bool:
    """Return whether an upstream error body is the proxy's ``upstream_timeout`` answer."""
    return _upstream_error_code(body) == UPSTREAM_TIMEOUT_CODE


def model_queued_cause(exc: BaseException | None) -> UpstreamModelQueued | None:
    """Return the :class:`UpstreamModelQueued` behind ``exc``, if there is one.

    Follows ``__cause__``: a route answers the upstream's failure as an
    ``HTTPException`` raised from it. Not ``__context__``, which on a fallback's
    error is the failure of the route tried before it.
    """
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, UpstreamModelQueued):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__
    return None


def _refused_outright(status: object, error: BaseException | str | None) -> bool:
    """A queued model or a failed connect ran nothing; a 408 may have run."""
    # Key rotation has the exception. Failed-attempt telemetry keeps only
    # the concrete class name (including DNS, proxy and TLS subclasses).
    if isinstance(error, str):
        if error == UpstreamModelQueued.__name__:
            return True
        kind = vars(aiohttp.client_exceptions).get(error)
    else:
        kind = type(error)
    if isinstance(kind, type) and issubclass(
        kind, (UpstreamModelQueued, aiohttp.ConnectionTimeoutError, aiohttp.ClientConnectorError)
    ):
        return True
    return isinstance(status, int) and 400 <= status < 500 and status != 408


def mark_lost_answer(exc: BaseException, earlier: Iterable[BaseException]) -> None:
    """Mark ``exc``, one key's failure, when an ``earlier`` key's call may have been charged.

    Rotation raises only the last key's error, so what the others lost goes with
    it. An earlier error of the gateway's own (no free slot) sent nothing.
    """
    if any(
        isinstance(error, (TimeoutError, aiohttp.ClientError))
        and (lost_answer(error) or not _refused_outright(getattr(error, "status", None), error))
        for error in earlier
    ):
        exc.earlier_answer_lost = True  # type: ignore[attr-defined]


def lost_answer(exc: BaseException) -> bool:
    """Return whether :func:`mark_lost_answer` marked ``exc``."""
    return getattr(exc, "earlier_answer_lost", False) is True


def upstreams_only_refused(exc: aiohttp.ClientResponseError) -> bool:
    """Return whether every upstream attempt behind ``exc`` was answered with a refusal.

    A provider that refused the request or queued the model ran nothing. One that
    timed out or failed may have run, and charged, before its answer was lost; the
    attempts a router made besides the one it reports are in ``_routing``, and
    those of the other keys of a route in :func:`mark_lost_answer`'s mark.
    """
    routing = getattr(exc, "_routing", None)
    attempts = (routing.get("failed_attempts") if isinstance(routing, dict) else None) or ()
    return (
        _refused_outright(exc.status, exc)
        and not lost_answer(exc)
        and all(
            not attempt.get("earlier_answer_lost")
            and (
                _refused_outright(attempt.get("status_code"), attempt.get("error_type"))
                # A local refusal (no key or slot) has no provider status. A
                # proxy's 504 can also be exempt from the breaker, but may cost.
                or (attempt.get("uncharged") and attempt.get("status_code") is None)
            )
            for attempt in attempts
        )
    )


# Upstream streaming faults
class UpstreamStreamIdleError(aiohttp.ClientError):
    """An upstream committed to a stream, then stopped sending data mid-generation.

    Deliberately distinct from the end-of-body check in ``openai_compat``
    (``_INCOMPLETE_STREAM_ERROR``): that one fires when the body *closed* with no
    terminal marker, which on a local route is what the deployment proxy's own
    read timeout produces once it gives up. This one fires while the connection
    is still open and the upstream has simply gone quiet -- the wedge itself,
    observed before anything downstream notices. Keeping the two apart is what
    lets an operator tell "the backend stalled" from "the proxy cut us off".

    Subclasses ``aiohttp.ClientError`` on purpose so the streaming consumer's
    existing mid-stream I/O handling applies unchanged: the leased key is muted,
    the exception propagates, and the router charges the endpoint a
    ``stream_exception`` (opening its circuit) instead of capping a truncated
    answer with a fabricated terminal chunk.
    """

    def __init__(self, idle_seconds: float, *, endpoint_id: str | None = None, frames: int = 0):
        self.idle_seconds = idle_seconds
        self.endpoint_id = endpoint_id
        self.frames = frames
        where = f" endpoint={endpoint_id}" if endpoint_id else ""
        super().__init__(
            f"Upstream stopped sending stream data for {idle_seconds:.0f}s "
            f"after {frames} frame(s){where}"
        )


# ----------------------------------------------------------------------
# User-facing error scrubbing
# ----------------------------------------------------------------------

_GENERIC_MESSAGES_BY_STATUS: dict[int, str] = {
    400: "Invalid request",
    401: "Authentication failed",
    403: "Authentication failed",
    413: "Request too large",
    422: "Invalid request",
    429: "Rate limit exceeded",
}

# Vendor/provider identity tokens that must never appear in user-facing output.
# The human-readable upstream *message* is surfaced, but the identity of the
# upstream provider (name, host, URL) is scrubbed out.
_PROVIDER_NAME_TOKENS: tuple[str, ...] = (
    "anthropic",
    "openai",
    "openrouter",
    "opencode",
    "deepseek",
    "minimax",
    "sglang",
    "vllm",
    "ollama",
    "gemini",
    "google",
    "googleapis",
    "zhipu",
    "zai",
    "glm",
    "claude",
    "mistral",
    "groq",
    "together",
    "fireworks",
    "qwen",
    "moonshot",
    "kimi",
    "perplexity",
    "xai",
    "grok",
)

# Every pattern below runs over text a caller can make long (an upstream's
# message quoting the request, a stored "Model '...' not found"), so each finds
# its matches in one pass over the text. A pattern that can start anywhere in a
# run of spaces or of dotted labels, and scans the rest of the run before it
# fails, takes time quadratic in the run's length; such a pattern starts only
# where the run starts (``(?<!\s)``), or consumes a run it found nothing in.

# Full URLs, e.g. https://api.anthropic.com/v1/messages
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
# aiohttp's ClientResponseError renders the request URL as ", url='https://...'"
# (and occasionally ", url=URL('https://...')"). Drop the whole segment, with
# the comma and spaces before it.
_AIOHTTP_URL_RE = re.compile(
    r"(?:,|(?<!\s))\s*url=(?:URL\()?['\"]?[^'\"\s)]+['\"]?\)?", re.IGNORECASE
)
# Bare hostnames (no scheme), restricted to common TLDs to avoid mangling
# model names / file references that merely contain a dot; the second
# alternative matches any other run of labels. Use it only through
# :func:`_strip_public_hostnames`.
_HOSTNAME_OR_LABELS_RE = re.compile(
    r"\b(?:[a-z0-9-]+\.)+(?:com|ai|org|net|io|co|dev|app|cloud|gov|cn|us|me|xyz)\b"
    r"|(\b[a-z0-9-]+(?:\.[a-z0-9-]+)*)",
    re.IGNORECASE,
)
_PROVIDER_NAME_RE = re.compile(
    r"(?i)\b(?:" + "|".join(re.escape(t) for t in _PROVIDER_NAME_TOKENS) + r")\b"
)
# The value group consumes an optional ``Bearer`` before the value, as the
# stored rows' writer does (``serving.utils.errors._SECRET_RE``): redacting
# only the word left the credential after it, where _BEARER_RE could no longer
# find it.
_SECRET_RE = re.compile(
    r'(?i)("?(?:api[ _-]?key|access[ _-]?token|refresh[ _-]?token|secret|token|authorization)"?'
    r'\s*[:=]\s*)("?)(?:bearer\s+)?[^"\s,}]+("?)'
)
_BEARER_RE = re.compile(r"(?i)bearer\s+[a-z0-9._~+/=-]+")
# Provider API-key token shapes, redacted by value regardless of the surrounding
# phrasing. Upstream 401 bodies commonly echo the key without an ``api_key=``
# separator, e.g. OpenAI's ``Incorrect API key provided: sk-...`` — which the
# assignment-based _SECRET_RE above does not catch.
_API_KEY_TOKEN_RE = re.compile(
    # OpenAI / Anthropic / DeepSeek / OpenRouter (sk-…, sk-ant-…, sk-proj-…),
    # Groq (gsk_…), xAI (xai-…), Stripe-style restricted keys (rk_…).
    r"(?i)\b(?:sk|gsk|xai|rk)[-_][a-z0-9._-]{6,}"
    # Google / Gemini API keys (AIza…).
    r"|\bAIza[0-9A-Za-z_-]{10,}"
)

# Upstream messages that reveal the operator's own upstream account has hit a
# quota, balance, billing, or credit limit. Surfacing these verbatim would tell
# end users that *our* provider account is out of quota/funds — an internal
# operational detail. When an upstream message matches, the user-facing path
# suppresses it in favour of a generic status-based message; operators still get
# the full text via ``operator_safe_error`` / ``api_logs.error``.
# Plural forms are enumerated explicitly (rather than via a regex ``s?`` suffix,
# which produces malformed patterns on multi-word markers). ``billing`` is kept
# specific ("billing hard limit" / "billing limit") so ordinary billing-related
# messages ("Invalid billing address") are not suppressed; ``quota`` is left bare
# on purpose — providers phrase exhaustion many ways ("exceeded your current
# quota", "monthly quota depleted") and missing one would leak the very fact we
# must hide, whereas an occasional false positive only yields a safe generic
# message.
_UPSTREAM_QUOTA_MARKERS: tuple[str, ...] = (
    "quota",
    "quotas",
    "insufficient balance",
    "insufficient balances",
    "insufficient funds",
    "insufficient credit",
    "insufficient credits",
    "not enough balance",
    "balance is too low",
    "account balance",
    "account balances",
    "out of credit",
    "out of credits",
    "no credit",
    "no credits",
    "credit balance",
    "credit balances",
    "credit limit",
    "credit limits",
    "billing hard limit",
    "billing limit",
    "payment required",
    "add funds",
    "top up",
    "recharge",
    "arrearage",
    "spending limit",
    "spending limits",
    "usage limit",
    "usage limits",
    "purchase more",
)
# Word-boundary anchored so "quota" does not match "quotation".
_UPSTREAM_QUOTA_RE = re.compile(
    r"(?i)\b(?:" + "|".join(re.escape(m) for m in _UPSTREAM_QUOTA_MARKERS) + r")\b"
)


def _reveals_upstream_quota(text: str) -> bool:
    """Return True if ``text`` exposes an upstream quota/balance/billing limit."""
    # ``_`` is a regex word character (and multi-word markers are space-separated),
    # so the ``\b`` anchored markers never match across machine-style tokens like
    # ``insufficient_quota`` / ``payment-required`` / ``billing_hard_limit_reached``.
    # Fold ``_`` and ``-`` separators to spaces for the detection pass (the
    # surfaced message itself is left untouched).
    normalized = text.replace("_", " ").replace("-", " ")
    return bool(_UPSTREAM_QUOTA_RE.search(normalized))


# What names the operator's own account in an upstream's message, or says how
# much of the account's rate limit is used. Such a message is suppressed as one
# about a quota is. An account counts only with its id or name, in the form a
# provider writes it: a message that merely speaks of a project, an organization
# or a limit, or that quotes the caller's own JSON, is still shown.
_UPSTREAM_ACCOUNT_RE = re.compile(
    r"\b(?:"
    # OpenAI and those that follow it: "in organization org-AbCdEfGhIjKl on
    # tokens per min (TPM): Limit 30000, Used 29480", "Project `proj_AbCdEfGh`".
    # An id has a digit or a capital, unlike the end of "org-specific".
    r"(?-i:(?:org[-_]|proj_)(?=[a-z]*[A-Z0-9])[A-Za-z0-9]{8,})"
    r"|limit \d[\d,]*, used \d"
    # Anthropic: "your organization's rate limit of 30,000 input tokens per
    # minute (org: 0a1b2c3d-1111-...)". Google: "project 123456789012",
    # "project_number:123456789012".
    r"|your organization['\u2019]s rate limit"
    r"|(?:org(?:anization)?|team|account|projects?|project_number)(?:[ :/]|: | [(#])"
    r"(?:\d{9,}|[0-9a-f]{8}-[0-9a-f]{4}-)"
    # Google, by the project's name: "projects/my-project/locations/global",
    # "Consumer 'project:my-project'", "enable billing on project #my-project".
    r"|projects/[^/\s]+/locations/"
    r"|consumer '?project:\S"
    r"|(?:denied on resource|not been used in|permission to use|billing on) project \S"
    # AWS: "arn:aws:sts::123456789012:assumed-role/gateway".
    r"|arn:aws[a-z-]*:[^:\s]*:[^:\s]*:\d{12}"
    r")",
    re.IGNORECASE,
)


# Upstream error string shapes we know how to unwrap into a bare message.
# Addresses on the gateway's own network, which a user is never shown
# (``_strip_internal_addresses``): a socket address as Python prints one,
# ``('10.0.0.12', 12003)``; IP literals, bracketed or not, with a port or a zone;
# ``localhost`` or a dotted host name with a port; a name only an internal
# resolver answers; and the location part of an endpoint id (``local-12003``,
# ``12-api``).
#
# A name without a dot is kept, with a port or without: by shape,
# ``gpu-node-12:12003`` is also ``max_tokens:16384`` or the ``2026-12-07T10:30``
# of a timestamp, which upstream limit messages quote and a user needs. It is
# removed only where the words before it say it is a host: aiohttp's ``Cannot
# connect to host engine-a:8000``, for a Compose or Kubernetes service, an
# upstream's ``connect to`` or ``upstream at``, and a ``Host: engine-a:8000``
# header, with or without the space. A public name is kept too: only suffixes
# no public resolver answers count as internal.
#
# urllib3, and requests on top of it, names the host as a keyword in a pool's
# text and again in a connection's: ``HTTPConnectionPool(host='engine-a',
# port=8000)``. That quoted value is blanked, whatever it holds, also where JSON
# or ``repr()`` escaped its quotes, once or more; the port is kept. Two of its
# causes name the host once more, outside the keyword. ``Failed to resolve
# 'engine-a'``, for a name that does not resolve (a stopped Compose service),
# loses the quoted name the same way, and ``Connection to engine-a timed out``
# loses the name between those words.
_SOCKADDR_RE = re.compile(r"\(\s*'[^']*'\s*,\s*\d{1,5}(?:\s*,\s*\d+){0,2}\s*\)")
_BRACKETED_IP_RE = re.compile(r"\[(?P<ip>[0-9A-Fa-f:.]+)(?:%[\w.-]+)?\](?::\d{1,5})?")
_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?!\.?\w)")
_IPV6_CANDIDATE_RE = re.compile(
    r"(?<![\w:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?:%[\w.-]+)?(?![\w:])"
)
_HOST_PORT_RE = re.compile(
    # The last label starts with a letter, as a top-level domain does, so a
    # model's version is not a host (``gpt-3.5-turbo:16385``). A sentence's
    # full stop may follow the port.
    r"(?<![\w.-])(?:localhost|(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*):\d{2,5}(?!\.?\w)"
)
_NAMED_HOST_RE = re.compile(
    r"(?:(?<=\bhost )|(?<=\bhost: )|(?<=\bhost:)|(?<=\bconnect to )|(?<=\bupstream at ))"
    r"[A-Za-z][\w-]*:\d{2,5}(?!\.?\w)",
    re.IGNORECASE,
)
_URLLIB3_HOST_RE = re.compile(
    r"(?:(?<=Connection\(host=)|(?<=ConnectionPool\(host=)|(?<=\bFailed to resolve ))"
    r"(\\*['\"])[^'\"\\]*\1"
)
_URLLIB3_TIMED_OUT_HOST_RE = re.compile(r"(?<=\bConnection to )\S+(?= timed out)")
_INTERNAL_HOSTNAME_RE = re.compile(
    r"(?<![\w.-])(?:[A-Za-z0-9-]+\.)+"
    r"(?:local|localdomain|internal|svc|lan|corp|intranet|home\.arpa)(?![\w-])",
    re.IGNORECASE,
)
_ENDPOINT_LOCATION_RE = re.compile(r"(?<![\w-])(?:local-\d{2,5}|\d{1,3}-api)(?![\w-])")
# What the removals leave behind: spaces before a closing bracket or before
# punctuation, matched from where the spaces start.
_SPACE_BEFORE_CLOSE_RE = re.compile(r"(?<!\s)\s+([\])])")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"(?<!\s)\s+([.,:;])")


def _drop_ip_literal(match: re.Match[str]) -> str:
    """Return "" for an IP literal, and the text unchanged for anything else.

    The candidates are found by shape, which an index (``content[1]``) or a time
    (``12:30:45``) can have too; only a real address is dropped.
    """
    candidate = (match.groupdict().get("ip") or match.group(0)).split("%", 1)[0]
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return match.group(0)
    return ""


def _strip_internal_addresses(text: str) -> str:
    """Remove the addresses and internal names an error can quote.

    A connection error names the host and port it tried, and an upstream on the
    gateway's own network (a local engine, its proxy) can quote its own address
    or another one behind it. None of it is the user's business. The removal is
    by shape, so it is a backstop: the text it runs on is already an upstream's
    message, never a gateway exception's own (:func:`scrub_error_for_user`,
    :func:`user_safe_error_for_log`).
    """
    text = _AIOHTTP_URL_RE.sub("", text)
    text = _URL_RE.sub("", text)
    text = _SOCKADDR_RE.sub("", text)
    text = _BRACKETED_IP_RE.sub(_drop_ip_literal, text)
    text = _IPV4_RE.sub("", text)
    text = _IPV6_CANDIDATE_RE.sub(_drop_ip_literal, text)
    text = _HOST_PORT_RE.sub("", text)
    text = _NAMED_HOST_RE.sub("", text)
    text = _URLLIB3_HOST_RE.sub(r"\1\1", text)
    text = _URLLIB3_TIMED_OUT_HOST_RE.sub("", text)
    text = _INTERNAL_HOSTNAME_RE.sub("", text)
    text = _ENDPOINT_LOCATION_RE.sub("", text)
    # What the removals leave between the words they stood among.
    text = _SPACE_BEFORE_CLOSE_RE.sub(r"\1", text)
    return re.sub(r"([,;])(?:\s*[,;])+", r"\1", text)


_UPSTREAM_BODY_MARKER = "upstream_body="
_AIOHTTP_MESSAGE_START = "message="
# Where the message of aiohttp's ``message='...', url=...`` ends, for each quote.
_AIOHTTP_MESSAGE_END_RE = {
    quote: re.compile(re.escape(quote) + r"(?:,\s*url=|$)") for quote in ("'", '"')
}
_CLAUDE_WRAPPER_PREFIX = "Upstream API error:"


def _aiohttp_message(text: str) -> str | None:
    """Return the message of an aiohttp ``ClientResponseError`` text, or None.

    The first ``message='`` (or ``message="``) whose closing quote is followed by
    ``, url=`` or ends the text; the message runs to the first such quote. A
    later ``message=`` with the same quote cannot end where the first did not,
    so only the first of each quote is tried: one pass over the text, however
    often it repeats ``message='``.
    """
    found: tuple[int, str] | None = None
    for quote, end_re in _AIOHTTP_MESSAGE_END_RE.items():
        start = text.find(_AIOHTTP_MESSAGE_START + quote)
        if start < 0 or (found is not None and found[0] < start):
            continue
        body = start + len(_AIOHTTP_MESSAGE_START) + 1
        end = end_re.search(text, body)
        if end is not None:
            found = (start, text[body : end.start()])
    return found[1] if found is not None else None


def _message_from_json(text: str) -> str | None:
    """Pull the human-readable message out of a JSON error body, if present.

    Handles the common OpenAI/Anthropic-style shapes:
    ``{"error": {"message": ...}}``, ``{"error": "..."}``, ``{"message": ...}``,
    or an array that starts with one of them, which Google's APIs can send.
    Text that is not JSON has none, and neither has text nested deeper than the
    parser goes, which raises ``RecursionError``. The parser stops at about a
    thousand levels on Python 3.11 and ten thousand on 3.12 and 3.13: an
    upstream's 64 KiB body can nest that deep on any of them, and a stored row
    of 4096 characters on 3.11.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    if isinstance(err, dict):
        for key in ("message", "msg", "detail"):
            val = err.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    for key in ("message", "detail", "msg"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_upstream_message(raw: str) -> str:
    """Reduce a raw/wrapped upstream error string to its human-readable message.

    Unwraps the shapes we persist or raise internally:
      * streaming DB format: ``"<exc> | upstream_body=<body>"``
      * aiohttp ``ClientResponseError`` str: ``"<status>, message='<body>', url='<url>'"``
      * claude adapter wrapper: ``"Upstream API error: <msg>"``
      * JSON bodies: ``{"error": {"message": "..."}}`` and friends

    Falls back to the input text when nothing more specific is found.
    """
    text = raw.strip()

    if _UPSTREAM_BODY_MARKER in text:
        text = text.split(_UPSTREAM_BODY_MARKER, 1)[1].strip()

    message = _aiohttp_message(text)
    if message is not None:
        text = message.strip()

    if text.startswith(_CLAUDE_WRAPPER_PREFIX):
        text = text[len(_CLAUDE_WRAPPER_PREFIX) :].strip()

    json_msg = _message_from_json(text)
    if json_msg:
        text = json_msg

    return text.strip()


def _strip_public_hostnames(text: str) -> str:
    """Remove from *text* the bare host names that end in a common top-level domain.

    One pass, however long the runs of labels in *text*. Where the first
    alternative of :data:`_HOSTNAME_OR_LABELS_RE` finds no name at the start of
    a run, the second matches the whole run, which the substitution puts back:
    a search that failed at a run's first label would otherwise start again at
    each later one, and none of those can match where the first did not. The
    pattern is right for this substitution only: a ``search`` or ``findall``
    with it also finds every run of labels it keeps.
    """
    return _HOSTNAME_OR_LABELS_RE.sub(r"\1", text)


def scrub_provider_identity(text: str, *, strip_vendor_names: bool = True) -> str:
    """Strip provider identity (URLs, hostnames, vendor names) and secrets.

    Leaves the human-readable substance of the message intact.

    ``strip_vendor_names`` controls the ``_PROVIDER_NAME_RE`` pass, which
    blanks out bare tokens like "zai" or "openai" wherever they appear —
    including inside our own internal diagnostic text (e.g. ``KeyPoolExhausted``:
    "All 1 keys for provider 'zai' are muted"), not just upstream response
    bodies. That's correct for user-facing output (customers should never
    learn which upstream vendor we route to), but wrong for operator-facing
    surfaces like Slack alerts, which exist specifically so operators can see
    which provider is failing. Callers writing to an operator surface should
    pass ``strip_vendor_names=False``.
    """
    text = _AIOHTTP_URL_RE.sub("", text)
    text = _URL_RE.sub("", text)
    text = _strip_public_hostnames(text)
    if strip_vendor_names:
        text = _PROVIDER_NAME_RE.sub("", text)
    text = _SECRET_RE.sub(r"\1\2[REDACTED]\3", text)
    text = _API_KEY_TOKEN_RE.sub("[REDACTED]", text)
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    # Tidy up artefacts left behind by the removals above.
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip(_TIDIED_EDGE_CHARS)


#: What the scrubbers trim from both ends of a message.
_TIDIED_EDGE_CHARS = " \t\n\r,:;-"
#: Longest message scrubbed whole for a user, in characters: as long as the
#: longest error a row of the request log keeps
#: (``serving.storage.bounded_log.LOGGED_ERROR_MAX_CHARS``), so that a row
#: within that bound shows what scrubbing all of it shows. Scrubbing that much
#: takes a few milliseconds at worst. A longer message is scrubbed from its
#: start (:func:`_scrub_start`).
_USER_SCRUB_MAX_CHARS = 4096
#: Words a cut text loses once it is scrubbed (:func:`_scrub_start`): a word a
#: pattern removes, and the three words after it that can decide whether it
#: does, in the shapes the patterns are written for.
_CUT_WORDS_DROPPED = 4
#: Characters a cut text loses once it is scrubbed, where its last
#: :data:`_CUT_WORDS_DROPPED` words are longer (:func:`_scrub_start`): more
#: than a pattern reads of a name, an address or a key it removes, with the
#: words that decide whether it goes, in the shapes the patterns are written
#: for.
_CUT_CHARS_DROPPED = 512
#: How much of a long text :func:`operator_safe_error` scrubs: this many times
#: the longest message it returns, room for what the scrubbing removes, and
#: :data:`_CUT_CHARS_DROPPED` more, the most a cut loses.
_OPERATOR_SCRUB_FACTOR = 4
#: Longest quota marker: how far past a cut the quota check reads.
_QUOTA_MARKER_MAX_CHARS = max(len(marker) for marker in _UPSTREAM_QUOTA_MARKERS)


def _scrub_start(text: str, limit: int, scrub: Callable[[str], str], *, cut: bool = False) -> str:
    """Return what *scrub* shows of *text*, scrubbing at most its first *limit* characters.

    Only the start of a long text can be shown, and scrubbing all of it would
    cost time in proportion to what a caller sent or an upstream quoted, on the
    event loop. A text no longer than *limit* is scrubbed whole, unless it is
    *cut*: the start of a longer text, which ends where a length fell rather
    than where the text did (a stored error its writer cut,
    :func:`user_safe_error_for_log`). A longer text is cut here. Once scrubbed,
    a cut text loses what the cut leaves in doubt: its last
    :data:`_CUT_WORDS_DROPPED` words, or its last :data:`_CUT_CHARS_DROPPED`
    characters where those words are longer, as in a text of a few long words.
    Whether a pattern removes a word can depend on what follows it. A name, an
    address or a key the cut falls in can lose the shape that removes it;
    ``Connection to engine-a`` loses its host only when ``timed out`` follows,
    and a socket address as Python prints one, ``('fe80::1', 8000, 0, 0)``,
    goes whole only once it is closed.

    Scrubbing never splits a word in two, so what the last words of a cut text
    become is among the last words it scrubs to. In the shapes the patterns are
    written for, whether a pattern removes a word depends on at most the three
    words after it, and what the pattern reads of the name, address or key it
    removes, with those words, is shorter than :data:`_CUT_CHARS_DROPPED`
    characters: a host name has at most 253, and a key is known by its first
    few. What is left is then the start of what scrubbing the whole text shows;
    a pattern that reads further in its own shape needs more dropped. Text in a
    shape no library prints can still show what scrubbing it whole removes: a
    host name with spaces in it, quoted or in a socket address, or a name
    longer than :data:`_CUT_CHARS_DROPPED` characters. More whitespace than a
    library prints is no such shape. Scrubbing closes it up before the last
    words are counted, a run of it to one space and none before a comma, so a
    socket address padded with it still loses its host, though its opening
    bracket can stay. A host before ``timed out`` is removed only across a
    single space, in a whole text as in a cut one. A cut text that scrubs to
    no more than :data:`_CUT_WORDS_DROPPED` words and
    :data:`_CUT_CHARS_DROPPED` characters shows nothing.
    """
    if len(text) <= limit and not cut:
        return scrub(text)
    scrubbed = scrub(text[:limit])
    words = scrubbed.rsplit(None, _CUT_WORDS_DROPPED)
    without_words = words[0] if len(words) > _CUT_WORDS_DROPPED else ""
    without_chars = scrubbed[: max(0, len(scrubbed) - _CUT_CHARS_DROPPED)]
    return max(without_words, without_chars, key=len).rstrip(_TIDIED_EDGE_CHARS)


def _scrub_for_user(text: str) -> str:
    """Remove from *text* what no user is shown: addresses, provider identity, secrets."""
    return scrub_provider_identity(_strip_internal_addresses(text))


def user_safe_upstream_error(
    raw: str | None, *, max_len: int = 500, cut: bool = False
) -> str | None:
    """Return the upstream provider's message, with provider identity removed.

    Returns ``None`` when there is no usable message after scrubbing, or when the
    message would name the operator's own upstream account or reveal that it has
    hit a quota/balance/billing limit, so callers can fall back to a generic
    status-based message. A message longer than :data:`_USER_SCRUB_MAX_CHARS`
    is read from its start only: a quota is looked for there and in a marker the
    cut falls in, and the start is scrubbed without what the cut leaves in
    doubt (:func:`_scrub_start`).

    *cut* says that *raw* is itself only the start of a message, cut where a
    length fell (:func:`user_safe_error_for_log`). What follows that cut is
    gone, so a quota marker it split cannot be read whole; the end of *raw*
    loses what the cut leaves in doubt, as a long message's start does, and
    with it any part of such a marker.
    """
    if not raw:
        return None
    extracted = _extract_upstream_message(raw)
    # Never name the operator's upstream account, or reveal that it has hit a
    # quota/balance limit — fall back to the caller's generic status-based
    # message instead. A marker the cut falls in is read whole.
    head = extracted[: _USER_SCRUB_MAX_CHARS + _QUOTA_MARKER_MAX_CHARS]
    if _reveals_upstream_quota(head) or _UPSTREAM_ACCOUNT_RE.search(head):
        return None
    msg = _scrub_start(extracted, _USER_SCRUB_MAX_CHARS, _scrub_for_user, cut=cut)
    if not msg:
        return None
    if len(msg) > max_len:
        msg = msg[: max_len - 1].rstrip() + "…"
    return msg


def _upstream_error_raw(exc: BaseException | None) -> str | None:
    """Return the raw upstream error text if ``exc`` is an upstream API error.

    Internal/unexpected exceptions return ``None`` so they keep the generic,
    status-based message (we never surface internal error text to users).
    """
    if exc is None:
        return None
    body = getattr(exc, "error_body", None)
    if body:
        return body if isinstance(body, str) else str(body)
    if isinstance(exc, aiohttp.ClientResponseError):
        # Use the message (reason or upstream body) rather than str(exc): the
        # latter embeds the request URL and can also raise when request_info is
        # absent. The status code is surfaced separately by the caller.
        message = getattr(exc, "message", None)
        return str(message) if message else None
    return None


def generic_message_for_status(status_code: int) -> str:
    """Return the generic, provider-free message for an HTTP status code."""
    if status_code in _GENERIC_MESSAGES_BY_STATUS:
        return _GENERIC_MESSAGES_BY_STATUS[status_code]
    if 500 <= status_code < 600:
        return "Internal server error"
    return "Request failed"


def safe_detail_text(detail: Any, status_code: int) -> str:
    """Return response-safe text for the message slot of an ``HTTPException``.

    Deliberately *not* a scrubber. The envelope builders cannot see where a
    detail string came from, and running the provider-identity pass over every
    detail would destroy the request-contract messages legitimate clients
    depend on: ``scrub_provider_identity`` blanks vendor tokens, so
    "Model 'claude-3-5-haiku-20241022' not found" would come back without the
    model the caller actually asked for, and "Missing required field: model"
    would survive only by luck. Provenance is therefore enforced where the text
    is *produced* -- every site that turns an exception into a detail redacts
    there (see ``scrub_error_for_user``) -- and this function is the backstop
    for the one judgement an envelope can make safely, on type rather than on
    content:

      * a ``str`` detail is developer-authored contract text and is returned
        unchanged;
      * anything else is an object that was dropped into the message slot --
        an exception, a pydantic error list carrying ``loc``/``input``, a raw
        dict of internals -- and ``str()`` of those is internal by
        construction, so it is replaced with the generic status message.

    The status code is never touched: callers pass it through unchanged so a
    429 stays a 429 and a 503 stays a 503.
    """
    if isinstance(detail, str):
        return conceal_served_model(detail)
    return generic_message_for_status(status_code)


def conceal_served_model(text: str) -> str:
    """Name the auto model the caller asked for wherever ``text`` names the model serving it.

    A request for an auto model is not told which model serves it
    (``serving/auto_mode.py``), and an error message is the one place that model
    would otherwise surface: the gateway's own "Model 'x' ..." texts once the
    request has been rewritten, and an upstream's message about its own model.
    The names come from the request context (``req_ctx.CONCEALED_MODEL``); any
    other request is returned unchanged. A name is replaced only as a whole
    token, so ``auto-fast`` survives a model named ``fast`` and replacing twice
    changes nothing.
    """
    concealed = req_ctx.get().get(req_ctx.CONCEALED_MODEL)
    if not concealed or not text:
        return text
    auto_model, names = concealed
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(
            rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)", auto_model, text, flags=re.IGNORECASE
        )
    return text


#: How ``utils.errors.format_exception_for_db`` starts the error it stores: the
#: exception's class name, alone or followed by ``": "`` and the exception's text.
_STORED_EXCEPTION_RE = re.compile(r"^(?P<type>[A-Za-z_]\w*)(?::\s|$)")
#: How the text of an aiohttp ``ClientResponseError``, or of any subclass, starts:
#: an upstream's answer, whose message the live response shows.
_STORED_UPSTREAM_ANSWER_RE = re.compile(r"\d{3}, message=")
#: The longest stored message a row shows.
_LOG_MESSAGE_MAX_CHARS = 500


def _class_names(base: type[BaseException]) -> set[str]:
    """Return the names of *base* and of every subclass of it defined so far."""
    names: set[str] = set()
    pending: list[type[BaseException]] = [base]
    seen: set[type[BaseException]] = set()
    while pending:
        cls = pending.pop()
        if cls in seen:
            continue
        seen.add(cls)
        names.add(cls.__name__)
        pending.extend(cls.__subclasses__())
    return names


def user_safe_error_for_log(raw: str | None, status_code: int | None) -> str | None:
    """Return user-safe error text for a stored ``api_logs`` row.

    Used by log-display surfaces (e.g. the ``/user/recent-requests`` dashboard)
    that read the persisted operator error string rather than a live exception.
    Returns ``None`` when the row carries no error.

    The stored text is the operator's. ``format_exception_for_db`` writes
    ``"<exception class>: <its text>"``, and the text of an exception from the
    gateway's own code or its connections names internal hosts, ports and
    endpoints. So a row shows what the live response showed
    (:func:`scrub_error_for_user`): an upstream's message (an ``upstream_body``,
    or the message of an aiohttp ``ClientResponseError``) with provider identity
    and addresses removed, or a ``UserFacingError``'s own text. A row any other
    exception wrote gets the generic message for its status, as does one whose
    message is empty or would reveal an upstream quota/balance limit -- so a
    failed row never renders blank. Text a handler stored itself, which has no
    class name in front (``Model 'x' not found``), is shown scrubbed.

    The writer keeps the start of a long error and ends it in
    ``utils.errors.TRUNCATED_SUFFIX``. Its cut falls where the length does:
    inside a name, an address, a key or a quota marker as readily as between
    two words, and before the ``timed out`` that gets a host removed. Such a
    row is read as the start of a longer message, which loses what the cut
    leaves in doubt (``cut`` in :func:`user_safe_upstream_error`).
    """
    if not raw or not raw.strip():
        return None
    generic = (
        generic_message_for_status(status_code) if status_code is not None else "Request failed"
    )
    text = raw.strip()
    cut = text.endswith(TRUNCATED_SUFFIX)
    if cut:
        text = text[: -len(TRUNCATED_SUFFIX)]
    stored = _STORED_EXCEPTION_RE.match(text)
    if stored is not None and _UPSTREAM_BODY_MARKER not in text:
        message = text[stored.end() :].strip()
        if stored.group("type") in _class_names(UserFacingError):
            if len(message) > _LOG_MESSAGE_MAX_CHARS:
                message = message[: _LOG_MESSAGE_MAX_CHARS - 1].rstrip() + "…"
            return message or generic
        if not _STORED_UPSTREAM_ANSWER_RE.match(message):
            return generic
    return user_safe_upstream_error(text, max_len=_LOG_MESSAGE_MAX_CHARS, cut=cut) or generic


def scrub_error_for_user(
    exc: BaseException | None,
    request_id: str | None,
    status_code: int,
) -> str:
    """Return a user-safe error message that hides provider identity.

    Behavior:
      * ``UserFacingError`` subclasses (our own, provider-free) pass through.
      * Genuine upstream API errors surface the upstream provider's
        human-readable message with provider identity (name, host, URL) and
        secrets scrubbed out.
      * Everything else falls back to a generic, status-code-appropriate
        message.

    Callers are responsible for persisting the full operator-facing error to
    ``api_logs.error`` keyed by the same ``request_id``.
    """
    if isinstance(exc, UserFacingError):
        base = str(exc)
    else:
        base = user_safe_upstream_error(_upstream_error_raw(exc)) or ""
        if not base:
            base = generic_message_for_status(status_code)

    base = conceal_served_model(base)
    if request_id:
        return f"{base} (request_id: {request_id})"
    return base


def _scrub_for_operator(text: str) -> str:
    """Remove URLs and secrets from *text*, keeping the vendor names operators need."""
    return scrub_provider_identity(text, strip_vendor_names=False)


def operator_safe_error(exc: BaseException | None, *, max_len: int = 500) -> str | None:
    """Return operator-facing error text with secrets and provider URLs removed.

    Intended for internal operator surfaces such as Slack alerts. Unlike
    :func:`scrub_error_for_user`, this keeps the raw error text for *any*
    exception (not just recognized upstream API errors) so alerts stay
    actionable, but it still runs the provider-identity scrubber so secrets
    can never leak.

    The leak this guards against: ``aiohttp.ClientResponseError`` renders the
    request URL in ``str(exc)``, and some adapters embed the API key in the
    URL (e.g. Gemini's ``?key=<api_key>``). We therefore prefer the safe
    extraction path (``error_body`` / aiohttp ``message``) over ``str(exc)``
    and scrub URLs/secrets from whatever we surface. Unlike the user-facing
    scrubber, this keeps vendor-name tokens (``strip_vendor_names=False``):
    operators need to know *which* provider failed, and internal diagnostics
    (e.g. ``KeyPoolExhausted``) legitimately name the provider in text that
    isn't an upstream response body at all.

    Returns ``None`` when there is no usable text after scrubbing, as for a long
    text whose cut leaves a few short words (:func:`_scrub_start`).
    """
    if exc is None:
        return None
    raw = _upstream_error_raw(exc)
    if not raw:
        # Non-upstream exception (timeout, connection error, ValueError, ...).
        # str() can raise on a malformed exception, so guard it. Some aiohttp
        # connection errors (e.g. ClientOSError, ClientPayloadError) render an
        # empty str(), which would otherwise scrub down to nothing and return
        # None -- losing the exception type. Fall back to the class name so the
        # operator still sees *what* failed (e.g. "ClientOSError").
        try:
            raw = str(exc).strip()
        except Exception:
            raw = ""
        if not raw:
            raw = exc.__class__.__name__
    # Bound before scrubbing: error_body can hold a full upstream response body
    # (e.g. a large HTML 5xx page), and running every regex substitution over
    # it on each failed attempt is wasted work since only ``max_len`` chars are
    # ever surfaced. The margin above ``max_len`` is room for what the
    # scrubbing removes and for what a cut leaves in doubt, which is dropped.
    cleaned = _scrub_start(
        raw, max_len * _OPERATOR_SCRUB_FACTOR + _CUT_CHARS_DROPPED, _scrub_for_operator
    )
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned
