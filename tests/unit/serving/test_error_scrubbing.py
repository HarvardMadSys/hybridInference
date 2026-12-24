"""Unit tests for user-facing error scrubbing."""

import json

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from serving.exceptions import (
    AuthenticationError,
    HybridInferenceError,
    UserFacingError,
    is_model_queued_body,
    is_upstream_timeout_body,
    operator_safe_error,
    scrub_error_for_user,
    scrub_provider_identity,
    user_safe_error_for_log,
    user_safe_upstream_error,
)
from serving.http import MAX_ERROR_BODY_BYTES
from serving.utils.errors import format_exception_for_db


def _make_client_response_error(
    status: int,
    *,
    message: str = "Service Unavailable",
    url: str = "https://api.deepseek.com/v1/chat/completions",
    error_body: str | None = None,
) -> aiohttp.ClientResponseError:
    """Build a realistic aiohttp.ClientResponseError for tests."""
    yarl_url = URL(url)
    req_info = aiohttp.RequestInfo(yarl_url, "POST", CIMultiDictProxy(CIMultiDict()), yarl_url)
    exc = aiohttp.ClientResponseError(
        request_info=req_info,
        history=(),
        status=status,
        message=message,
    )
    if error_body is not None:
        exc.error_body = error_body  # type: ignore[attr-defined]
    return exc


# Realistic provider error bodies (must NEVER appear in user-facing output).
PROVIDER_ERROR_SAMPLES = [
    "anthropic returned 500: internal_server_error",
]

FORBIDDEN_SUBSTRINGS = ("anthropic", "openai", "openrouter", "claude", "https://", "api.")


@pytest.mark.parametrize("body", PROVIDER_ERROR_SAMPLES)
@pytest.mark.parametrize(
    "status_code,expected_prefix",
    [
        (401, "Authentication failed"),
        (403, "Authentication failed"),
        (429, "Rate limit exceeded"),
        (400, "Invalid request"),
        (422, "Invalid request"),
        (500, "Internal server error"),
        (503, "Internal server error"),
        (418, "Request failed"),
    ],
)
def test_scrub_replaces_message_by_status(body, status_code, expected_prefix):
    exc = RuntimeError(body)
    msg = scrub_error_for_user(exc, "req_abc", status_code)
    assert msg.startswith(expected_prefix), msg
    lowered = msg.lower()
    for forbidden in FORBIDDEN_SUBSTRINGS:
        assert forbidden not in lowered, f"forbidden token {forbidden!r} leaked in {msg!r}"


@pytest.mark.parametrize("rid", ["", None])
def test_scrub_omits_request_id_when_blank(rid):
    msg = scrub_error_for_user(RuntimeError("boom"), rid, 500)
    assert "request_id" not in msg


def test_non_user_facing_subclass_is_scrubbed():
    class InternalUpstream(HybridInferenceError):
        pass

    msg = scrub_error_for_user(InternalUpstream("anthropic 500"), "req_i", 500)
    assert "anthropic" not in msg.lower()


# ----------------------------------------------------------------------
# operator_safe_error (operator-facing surfaces, e.g. Slack alerts)
# ----------------------------------------------------------------------


def test_operator_safe_error_strips_api_key_from_client_response_error():
    """A Gemini-style URL with ?key=<api_key> must never reach an alert.

    aiohttp.ClientResponseError embeds the request URL in str(exc); Gemini
    builds URLs as ".../generateContent?key=<api_key>", so an unscrubbed
    str(exc) would leak the provider key.
    """
    exc = _make_client_response_error(
        503,
        message="Service Unavailable",
        url="https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent?key=AIzaSecretKey123",
    )
    detail = operator_safe_error(exc)
    assert detail is not None
    assert "AIzaSecretKey123" not in detail
    assert "key=" not in detail
    assert "https://" not in detail
    assert "googleapis" not in detail.lower()


def test_operator_safe_error_keeps_useful_message():
    exc = _make_client_response_error(429, message="rate limit exceeded for project")
    detail = operator_safe_error(exc)
    assert detail is not None
    assert "rate limit exceeded" in detail


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientOSError(),
    ],
)
def test_operator_safe_error_falls_back_to_class_name_when_str_is_empty(exc):
    """Connection-drop errors mid-stream (ClientOSError / ClientPayloadError)
    render an empty ``str()``. Without a fallback the result scrubs down to
    ``None`` and the operator loses the exception type -- exactly the blank
    ``metadata.operator_error`` seen on the zai/GLM streaming 502s. The class
    name must survive so the failure stays diagnosable.
    """
    detail = operator_safe_error(exc)
    assert detail == type(exc).__name__


def test_operator_safe_error_scrubs_secrets_in_plain_exception():
    detail = operator_safe_error(RuntimeError("auth failed: api_key=sk-supersecret"))
    assert detail is not None
    assert "sk-supersecret" not in detail
    assert "[REDACTED]" in detail


@pytest.mark.parametrize(
    "body,secret",
    [
        (
            "Incorrect API key provided: sk-proj-ABC123DEF456GHI789. "
            "You can find your API key at https://platform.openai.com/account/api-keys.",
            "sk-proj-ABC123DEF456GHI789",
        ),
        ("API key: sk-live-SECRETVALUE123", "sk-live-SECRETVALUE123"),
        ("auth failed for key AIzaSyD1234567890abcdefghij", "AIzaSyD1234567890abcdefghij"),
        ("groq rejected gsk_abcdef1234567890XYZ", "gsk_abcdef1234567890XYZ"),
    ],
)
def test_operator_safe_error_redacts_spaced_and_prefixed_keys(body, secret):
    """Upstream 401 bodies echo the key without an api_key= separator.

    OpenAI-family providers return "Incorrect API key provided: sk-..." which
    the assignment-based secret regex misses; the value-based token regex must
    redact it before it reaches a Slack alert.
    """
    detail = operator_safe_error(RuntimeError(body))
    assert detail is not None
    assert secret not in detail
    assert "[REDACTED]" in detail


#: An opaque credential: no provider key shape, so only the header's own
#: name or the word Bearer can tell the scrubbers it is one.
_OPAQUE_TOKEN = "4f9c2a17e0b84d6c9a1b3e5f7d2c8a6b"


@pytest.mark.parametrize(
    "body",
    [
        f"upstream refused the request: Authorization: Bearer {_OPAQUE_TOKEN}",
        f"upstream refused the request: authorization=Bearer {_OPAQUE_TOKEN}",
        f'{{"error": {{"message": "bad header \\"authorization\\": \\"Bearer {_OPAQUE_TOKEN}\\""}}}}',
    ],
)
def test_an_authorization_header_echoed_with_bearer_loses_its_credential(body):
    """The header's value is read past ``Bearer``, as the stored rows' writer reads it.

    Redacting only the word left the credential after it, and the pass that
    keys on ``Bearer`` could not find it once the word was gone: users were
    shown it, live and from their request log, and so were the alerts.
    """
    exc = _make_client_response_error(400, message="Bad Request", error_body=body)
    shown = [
        scrub_error_for_user(exc, "req_b", 400),
        user_safe_upstream_error(body),
        user_safe_error_for_log(body, 400),
        operator_safe_error(RuntimeError(body)),
        operator_safe_error(exc),
        scrub_provider_identity(body),
    ]
    for text in shown:
        assert _OPAQUE_TOKEN not in (text or "")


def test_operator_safe_error_keeps_internal_provider_name():
    """Regression: KeyPoolExhausted's own diagnostic text names the provider
    (e.g. "All 1 keys for provider 'zai' are muted"). operator_safe_error is
    for operator-facing surfaces (Slack alerts) where the whole point is to
    show *which* provider is failing, so — unlike the user-facing scrubber —
    it must not blank vendor-name tokens out of that text.
    """
    detail = operator_safe_error(RuntimeError("All 1 keys for provider 'zai' are muted"))
    assert detail == "All 1 keys for provider 'zai' are muted"


def test_operator_safe_error_none_for_no_exception():
    assert operator_safe_error(None) is None


def test_operator_safe_error_truncates():
    detail = operator_safe_error(RuntimeError("x" * 1000), max_len=50)
    assert detail is not None
    assert len(detail) <= 50
    assert detail.endswith("…")


def test_authentication_error_is_user_facing():
    # AuthenticationError must inherit UserFacingError so its messages reach the user.
    assert issubclass(AuthenticationError, UserFacingError)


def test_none_exception_still_scrubs():
    msg = scrub_error_for_user(None, "req_n", 500)
    assert msg.startswith("Internal server error")
    assert "(request_id: req_n)" in msg


def test_provider_pin_error_is_scrubbed():
    """ProviderPinError carries a pinned provider name in its message; the
    user must see the generic 400 message, not the provider name."""
    from routing.routers import ProviderPinError

    exc = ProviderPinError("Pinned provider 'anthropic' not found for model claude-3-5-sonnet")
    msg = scrub_error_for_user(exc, "req_p", 400)
    assert msg.startswith("Invalid request")
    assert "anthropic" not in msg.lower()
    assert "claude" not in msg.lower()
    assert "(request_id: req_p)" in msg


# ----------------------------------------------------------------------
# Upstream message surfacing (hide provider identity, keep the message)
# ----------------------------------------------------------------------


def test_upstream_json_body_message_is_surfaced():
    """A genuine upstream error surfaces the provider's human-readable message."""
    exc = _make_client_response_error(
        503,
        message="Service Unavailable",
        url="https://api.deepseek.com/v1/chat/completions",
        error_body='{"error": {"message": "Model is overloaded", "type": "server_error"}}',
    )
    msg = scrub_error_for_user(exc, "req_u", 503)
    assert "Model is overloaded" in msg
    assert "(request_id: req_u)" in msg
    # Provider identity must not leak.
    for forbidden in FORBIDDEN_SUBSTRINGS:
        assert forbidden not in msg.lower(), msg


# ----------------------------------------------------------------------
# Upstream quota/balance suppression (never expose that OUR account is out
# of quota/funds — fall back to the generic status-based message).
# ----------------------------------------------------------------------

# Realistic upstream quota/balance/billing bodies that must NOT reach the user.
UPSTREAM_QUOTA_SAMPLES = [
    '{"error": {"message": "Insufficient Balance", "type": "quota"}}',
    '{"error": {"message": "You exceeded your current quota, please check your '
    'plan and billing details.", "type": "insufficient_quota"}}',
    '{"error": {"message": "Your credit balance is too low to access this model."}}',
]


@pytest.mark.parametrize("body", UPSTREAM_QUOTA_SAMPLES)
def test_upstream_quota_message_is_suppressed(body):
    """Upstream quota/balance errors fall back to the generic status message."""
    exc = _make_client_response_error(
        402,
        message="Payment Required",
        url="https://api.deepseek.com/v1/chat/completions",
        error_body=body,
    )
    msg = scrub_error_for_user(exc, "req_q1", 402)
    # 402 has no dedicated generic message → falls back to "Request failed".
    assert msg.startswith("Request failed"), msg
    assert "(request_id: req_q1)" in msg
    lowered = msg.lower()
    for token in ("quota", "balance", "billing", "credit", "funds", "recharge"):
        assert token not in lowered, f"quota token {token!r} leaked in {msg!r}"


def test_upstream_quota_on_429_falls_back_to_rate_limit():
    """A 429 quota body surfaces the generic rate-limit message, not the quota."""
    exc = _make_client_response_error(
        429,
        message="Too Many Requests",
        error_body='{"error": {"message": "You exceeded your current quota."}}',
    )
    msg = scrub_error_for_user(exc, "req_q2", 429)
    assert msg.startswith("Rate limit exceeded"), msg
    assert "quota" not in msg.lower()


def test_user_quota_error_still_surfaces_own_message():
    """Our own error is user-facing and must still be shown, quota wording and all."""
    msg = scrub_error_for_user(UserFacingError("Quota exceeded: $6.00 / $5.00"), "req_q3", 402)
    assert "Quota exceeded: $6.00 / $5.00" in msg
    assert "(request_id: req_q3)" in msg


def test_user_safe_upstream_error_suppresses_quota_text():
    assert user_safe_upstream_error("Insufficient Balance") is None
    assert user_safe_upstream_error("You exceeded your current quota") is None
    # Plural marker forms are still caught.
    assert user_safe_upstream_error("All monthly quotas exhausted") is None
    # Non-quota upstream messages still pass through.
    assert user_safe_upstream_error("Model is overloaded") == "Model is overloaded"
    # Word boundaries: "quotation" must not trip the "quota" marker.
    assert (
        user_safe_upstream_error("Invalid quotation mark in prompt")
        == "Invalid quotation mark in prompt"
    )


@pytest.mark.parametrize(
    "body",
    [
        "insufficient_quota",
        "payment_required",
        "insufficient-quota",
        "billing_hard_limit_reached",
        "credit_limit_reached",
        '{"error": {"code": "insufficient_quota", "message": "insufficient_quota"}}',
    ],
)
def test_machine_style_quota_tokens_are_suppressed(body):
    """Underscore- and hyphen-separated machine tokens must trip the quota filter."""
    assert user_safe_upstream_error(body) is None


@pytest.mark.parametrize(
    "body",
    [
        # "billing" is narrowed to "billing (hard) limit"; ordinary billing text
        # is a legitimate message, not a quota/balance limit, so it must surface.
        "Invalid billing address",
    ],
)
def test_non_quota_billing_text_is_not_suppressed(body):
    assert user_safe_upstream_error(body) == body


# ----------------------------------------------------------------------
# The operator's own account at the provider: a message that names it is
# suppressed as one about a quota is.
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "message", "shown"),
    [
        (
            429,
            "Rate limit reached for m in organization org-AbCdEfGhIjKl on tokens per min (TPM): "
            "Limit 30000, Used 29480, Requested 2210. Please try again in 3.38s.",
            "Rate limit exceeded",
        ),
        (
            429,
            "Rate limit reached for model `m` in organization `org_01abcdefgh` on requests",
            "Rate limit exceeded",
        ),
        (429, "Rate limit reached for m: Limit 6,000, Used 5,732", "Rate limit exceeded"),
        (
            429,
            "This request would exceed your organization's rate limit of 30,000 input tokens per "
            "minute (org: 0a1b2c3d-1111-2222-3333-444455556666, model: m).",
            "Rate limit exceeded",
        ),
        (
            429,
            "This request would exceed the rate limit for your organization "
            "(0a1b2c3d-1111-2222-3333-444455556666) of 50 requests per minute.",
            "Rate limit exceeded",
        ),
        (403, "Project `proj_AbCdEfGh1234` does not have access to m", "Authentication failed"),
        (
            403,
            "The API has not been used in project 123456789012 before or it is disabled.",
            "Authentication failed",
        ),
        (
            413,
            "Request too large for model `m` in organization `org_01abcdefgh` on tokens per minute "
            "(TPM): Limit 6000, Requested 12263, please reduce your message size and try again.",
            "Request too large",
        ),
        (403, "Permission denied on resource project my-project.", "Authentication failed"),
        (
            403,
            "Permission denied: Consumer 'project:my-project' has been suspended.",
            "Authentication failed",
        ),
        (
            403,
            "Caller does not have required permission to use project my-project. Grant the caller "
            "the role.",
            "Authentication failed",
        ),
        (
            403,
            "This API method requires billing to be enabled. Please enable billing on project "
            "#my-project then retry.",
            "Authentication failed",
        ),
        (
            404,
            "Publisher Model `projects/my-project/locations/global/publishers/p/models/m` was not "
            "found",
            "Request failed",
        ),
        (
            403,
            "User: arn:aws:sts::123456789012:assumed-role/gateway/i-0abc is not authorized",
            "Authentication failed",
        ),
    ],
)
def test_a_message_that_names_the_operators_account_is_suppressed(status, message, shown):
    """The caller gets the generic message, now and in the request log; the operator all of it."""
    exc = _make_client_response_error(
        status, error_body=json.dumps({"error": {"message": message, "code": status}})
    )

    assert scrub_error_for_user(exc, None, status) == shown
    assert user_safe_error_for_log(format_exception_for_db(exc), status) == shown
    assert message in operator_safe_error(exc)


@pytest.mark.parametrize(
    "message",
    [
        "rate limit exceeded for project",
        "Project not found",
        "Unknown field org_identifier",
        "This model has org-specific limits",
        "Your organization must be verified to use this model",
        'Invalid tool arguments: {"account": 123456789012}',
        "limit must be at most 100, used as top_k",
        "Request too large: limit 8192, requested 9000 tokens",
    ],
)
def test_a_message_without_an_account_or_its_use_is_shown(message):
    assert user_safe_upstream_error(message) == message


def test_an_error_sent_in_an_array_shows_its_message_and_not_its_details():
    body = [
        {
            "error": {
                "message": "Invalid argument: top_k",
                "details": [{"metadata": {"consumer": "projects/123456789012"}}],
            }
        }
    ]
    assert user_safe_upstream_error(json.dumps(body)) == "Invalid argument: top_k"


def test_user_safe_error_for_log_falls_back_for_suppressed_quota():
    """Stored-log display path must never render a failed row with blank error.

    A suppressed quota/balance row falls back to the generic status message
    instead of ``None`` (which would show as blank on the dashboard).
    """
    from serving.exceptions import user_safe_error_for_log

    # No stored error → stays None (successful rows); whitespace-only counts too.
    assert user_safe_error_for_log(None, 200) is None
    assert user_safe_error_for_log("", 200) is None
    assert user_safe_error_for_log("   ", 200) is None
    # Suppressed quota/balance rows fall back to the generic status message.
    assert user_safe_error_for_log('{"error": {"message": "Insufficient Balance"}}', 402) == (
        "Request failed"
    )
    assert (
        user_safe_error_for_log('{"error": {"message": "You exceeded your current quota"}}', 429)
        == "Rate limit exceeded"
    )
    # Non-quota upstream messages still surface verbatim (identity scrubbed).
    assert user_safe_error_for_log('{"error": {"message": "Model is overloaded"}}', 503) == (
        "Model is overloaded"
    )


def test_upstream_error_without_body_drops_url():
    """A ClientResponseError with no body surfaces its message but never the URL."""
    exc = _make_client_response_error(
        503,
        message="Service Unavailable",
        url="https://api.anthropic.com/v1/messages",
    )
    msg = scrub_error_for_user(exc, "req_v", 503)
    assert msg.startswith("Service Unavailable")
    assert "http" not in msg.lower()
    assert "anthropic" not in msg.lower()
    assert "api." not in msg.lower()


def test_streaming_db_format_is_unwrapped():
    """The persisted streaming format ('... | upstream_body=<json>') is unwrapped."""
    raw = (
        "503, message='Service Unavailable', "
        "url='https://api.deepseek.com/v1/chat/completions' "
        '| upstream_body={"error": {"message": "Model is overloaded"}}'
    )
    out = user_safe_upstream_error(raw)
    assert out == "Model is overloaded"


def test_claude_wrapper_is_unwrapped():
    out = user_safe_upstream_error("Upstream API error: rate limit reached for this key")
    assert out == "rate limit reached for this key"


@pytest.mark.parametrize(
    "raw",
    [
        "Connection refused to https://api.anthropic.com/v1/messages",
        "openrouter upstream timeout from api.openrouter.ai",
        'OpenAI error: {"detail": "model overloaded"}',
        "503, message='busy', url='https://api.deepseek.com/v1'",
    ],
)
def test_scrub_provider_identity_removes_all_identity_tokens(raw):
    out = scrub_provider_identity(raw)
    lowered = out.lower()
    for forbidden in FORBIDDEN_SUBSTRINGS:
        assert forbidden not in lowered, f"{forbidden!r} leaked in {out!r}"


def test_user_safe_upstream_error_returns_none_for_blank():
    assert user_safe_upstream_error(None) is None
    assert user_safe_upstream_error("") is None


#: Upstream bodies of 64 KiB nested deeper than the JSON parser goes, on any
#: supported Python: ``json.loads`` raises ``RecursionError`` for them, which is
#: not a ``ValueError``.
NESTED_BODIES = {
    "arrays": "[" * MAX_ERROR_BODY_BYTES,
}


@pytest.mark.parametrize("body", NESTED_BODIES.values(), ids=NESTED_BODIES.keys())
def test_a_body_nested_deeper_than_the_json_parser_goes_is_read_as_text(body):
    """It holds no error object: the user is shown its start, live and in their log."""
    live = scrub_error_for_user(_make_client_response_error(400, error_body=body), "req_1", 400)
    stored = f"ClientPayloadError: Response payload is not completed | upstream_body={body}"

    assert live == body[:499] + "… (request_id: req_1)"
    assert user_safe_error_for_log(stored, 502) == body[:499] + "…"
    assert not is_model_queued_body(body)
    assert not is_upstream_timeout_body(body)


# ---------------------------------------------------------------------------
# A stored row shows the user what the live response showed, and no address.
#
# ``api_logs.error`` keeps the operator's text: ``format_exception_for_db``
# writes "<exception class>: <its text>", and a connection or routing error
# names internal hosts, ports and endpoints. The user's log view
# (``user_safe_error_for_log``) used to scrub that text and show the rest.
# ---------------------------------------------------------------------------

INTERNAL_TOKENS = ("10.0.0.12", "12003", "local-12003", "12-api", "svc.cluster", "zai")


@pytest.mark.parametrize(
    ("raw", "status", "shown"),
    [
        (
            "ClientConnectorError: Cannot connect to host 10.0.0.12:12003 ssl:default "
            "[Connect call failed ('10.0.0.12', 12003)]",
            502,
            "Internal server error",
        ),
        (
            "ClientConnectorDNSError: Cannot connect to host "
            "vllm-glm.default.svc.cluster.local:8000 ssl:default [Name or service not known]",
            500,
            "Internal server error",
        ),
        (
            "RuntimeError: every candidate failed: glm-4.6:local-12003 (timeout), "
            "glm-4.6:12-api (502)",
            500,
            "Internal server error",
        ),
        ("KeyPoolExhausted: All 1 keys for provider 'zai' are muted", 429, "Rate limit exceeded"),
        ("HTTPException: 400: messages must not be empty", 400, "Invalid request"),
        ("TimeoutError", 504, "Internal server error"),
        ("ValidationError: 1 validation error for EmbeddingResponse", None, "Request failed"),
    ],
    ids=["connect", "dns", "router", "key-pool", "http-exception", "bare", "no-status"],
)
def test_a_stored_gateway_exception_shows_the_generic_message(raw, status, shown):
    from serving.exceptions import user_safe_error_for_log

    assert user_safe_error_for_log(raw, status) == shown


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (
            "ClientResponseError: 502, message='Bad Gateway', "
            "url='http://10.0.0.12:12003/v1/chat/completions'",
            "Bad Gateway",
        ),
        (
            "ClientResponseError: 400, message='Bad Request', "
            "url='http://10.0.0.12:12003/v1/chat/completions' | upstream_body="
            '{"error": {"message": "This model\'s maximum context length is 8192 tokens"}}',
            "This model's maximum context length is 8192 tokens",
        ),
        (
            # A subclass this module does not import is still an upstream answer.
            "UpstreamRedirectRefused: 502, message='upstream answered with a redirect "
            "(HTTP 307), which is not followed', url='http://10.0.0.12:12003/v1'",
            "upstream answered with a redirect (HTTP 307), which is not followed",
        ),
        (
            # The body is the upstream's, whatever class carried it.
            "UpstreamStreamError: stream failed | upstream_body="
            '{"error": {"message": "Request rejected by safety system"}}',
            "Request rejected by safety system",
        ),
    ],
    ids=["status", "body", "subclass", "body-any-class"],
)
def test_a_stored_upstream_answer_shows_its_message(raw, shown):
    from serving.exceptions import user_safe_error_for_log

    assert user_safe_error_for_log(raw, 502) == shown


def test_a_stored_user_facing_error_shows_its_own_text():
    from serving.exceptions import user_safe_error_for_log

    assert user_safe_error_for_log("ProjectNotFoundError: Daily cost quota exceeded", 429) == (
        "Daily cost quota exceeded"
    )
    assert user_safe_error_for_log("ProjectNotFoundError: " + "q" * 600, 429) == "q" * 499 + "…"


@pytest.mark.parametrize(
    "raw",
    [
        "Model 'gpt-x' not found",
        "Request cancelled: gateway request timeout exceeded",
        "502 Bad Gateway",
    ],
)
def test_text_a_handler_stored_itself_is_shown(raw):
    from serving.exceptions import user_safe_error_for_log

    assert user_safe_error_for_log(raw, 500) == raw


# urllib3's text for a refused connection, which requests raises as well. It
# names the host as a keyword: in the pool's text, and again in the connection's.
URLLIB3_REFUSED = (
    "HTTPConnectionPool(host='engine-a', port=80): Max retries exceeded with url: "
    '/v1/chat/completions (Caused by NewConnectionError("HTTPConnection('
    "host='engine-a', port=80): Failed to establish a new connection: "
    '[Errno 111] Connection refused"))'
)
# urllib3's text for a name that does not resolve, as a stopped Compose
# service's, and for a connect timeout. Each names the host once more, outside
# the keyword.
URLLIB3_UNRESOLVED = (
    "HTTPConnectionPool(host='engine-a', port=80): Max retries exceeded with url: "
    '/v1/chat/completions (Caused by NameResolutionError("HTTPConnection('
    "host='engine-a', port=80): Failed to resolve 'engine-a' "
    '([Errno -2] Name or service not known)"))'
)
URLLIB3_TIMED_OUT = (
    "HTTPConnectionPool(host='engine-a', port=80): Max retries exceeded with url: "
    "/v1/chat/completions (Caused by ConnectTimeoutError(<HTTPConnection("
    "host='engine-a', port=80) at 0x7fefe6402000>, "
    "'Connection to engine-a timed out. (connect timeout=5)'))"
)


@pytest.mark.parametrize(
    "raw",
    [
        # A row written before the class name was stored.
        "Cannot connect to host 10.0.0.12:12003 ssl:default "
        "[Connect call failed ('10.0.0.12', 12003)]",
        # An upstream proxy quoting what is behind it.
        '{"error": {"message": "no healthy upstream at gpu-node-12.lab:12003, '
        'vllm-glm.default.svc.cluster.local and [fd00:ec2::254]:8080"}}',
        '{"error": {"message": "backend glm-4.6:local-12003 via 12-api refused at 10.0.0.12"}}',
        '{"error": {"message": "proxy localhost:12003 and 2001:db8::5 and host.docker.internal"}}',
        # A port at the end of a sentence.
        '{"error": {"message": "no route to worker7.lab:8000."}}',
        # A Compose or Kubernetes service name: no dot, so only the words
        # before it say it is a host.
        "Cannot connect to host engine-a:8000 ssl:default "
        "[Connect call failed ('172.18.0.5', 8000)]",
        '{"error": {"message": "failed to connect to engine-a:8000; no healthy upstream at router-b:8001"}}',
        # urllib3's host keyword, with single or double quotes. The port is kept.
        json.dumps({"detail": URLLIB3_REFUSED}),
        json.dumps(
            {
                "error": {
                    "message": 'HTTPSConnectionPool(host="router-b", port=443): '
                    "Read timed out. (read timeout=600)"
                }
            }
        ),
        # The same with its quotes escaped: JSON under a key no message is read
        # from, and the repr() of the exception.
        json.dumps(
            {
                "error": {
                    "details": 'HTTPSConnectionPool(host="router-b", port=443): Read timed out.'
                }
            }
        ),
        json.dumps({"detail": f"MaxRetryError({URLLIB3_REFUSED!r})"}),
        # A Host header, with or without the space.
        '{"error": {"message": "no route for Host: engine-a:8000"}}',
        '{"error": {"message": "no route for Host:router-b:8001"}}',
        # urllib3's name that does not resolve, plain and as the repr() of the
        # exception, whose quotes are escaped.
        json.dumps({"detail": URLLIB3_UNRESOLVED}),
        json.dumps({"detail": f"MaxRetryError({URLLIB3_UNRESOLVED!r})"}),
        # The repr() with its quotes escaped once more: by JSON, under a key no
        # message is read from, and by aiohttp's repr() of an upstream's answer.
        json.dumps({"error": {"details": f"MaxRetryError({URLLIB3_UNRESOLVED!r})"}}),
        "502, message="
        + repr(json.dumps({"detail": f"MaxRetryError({URLLIB3_UNRESOLVED!r})"}))
        + ", url='https://api.example.com/v1/chat/completions'",
        # urllib3's connect timeout, also under a key no message is read from.
        json.dumps({"error": {"message": URLLIB3_TIMED_OUT}}),
        json.dumps(
            {
                "error": {
                    "details": "HTTPSConnectionPool(host='router-b', port=443): Max retries "
                    "exceeded with url: /v1 (Caused by ConnectTimeoutError(<HTTPSConnection("
                    "host='router-b', port=443) at 0x7fefe6402000>, "
                    "'Connection to router-b timed out. (connect timeout=5)'))"
                }
            }
        ),
    ],
    ids=[
        "legacy-row",
        "proxy-names",
        "endpoint-ids",
        "localhost-and-v6",
        "full-stop",
        "service-name",
        "named-hosts",
        "connection-pool",
        "connection-pool-https",
        "escaped-json",
        "escaped-repr",
        "host-header",
        "host-header-no-space",
        "name-resolution",
        "name-resolution-repr",
        "name-resolution-repr-json",
        "name-resolution-repr-aiohttp",
        "connect-timeout",
        "connect-timeout-https",
    ],
)
def test_internal_addresses_never_reach_the_user(raw):
    from serving.exceptions import user_safe_error_for_log

    shown = user_safe_error_for_log(raw, 502)
    live = user_safe_upstream_error(raw)

    for text in (shown, live):
        assert text
        for token in (
            *INTERNAL_TOKENS,
            "gpu-node-12",
            "worker7",
            "engine-a",
            "router-b",
            "172.18",
            "8000",
            "8001",
            "localhost",
            "fd00:ec2",
            "2001:db8",
            "docker",
        ):
            assert token not in text, f"{token!r} leaked in {text!r}"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (URLLIB3_REFUSED, URLLIB3_REFUSED.replace("'engine-a'", "''")),
        (URLLIB3_UNRESOLVED, URLLIB3_UNRESOLVED.replace("'engine-a'", "''")),
        (
            URLLIB3_TIMED_OUT,
            URLLIB3_TIMED_OUT.replace("'engine-a'", "''").replace(
                "Connection to engine-a timed out", "Connection to timed out"
            ),
        ),
    ],
    ids=["refused", "unresolved", "timed-out"],
)
@pytest.mark.parametrize(
    "wrap",
    [str, repr, lambda text: repr(repr(text))],
    ids=["plain", "repr", "repr-of-repr"],
)
def test_urllib3_text_loses_only_its_host(text, kept, wrap):
    from serving.exceptions import user_safe_error_for_log

    raw = json.dumps({"detail": wrap(text)})
    shown = wrap(kept)

    assert user_safe_upstream_error(raw) == shown
    assert user_safe_error_for_log(raw, 502) == shown


@pytest.mark.parametrize(
    "message",
    [
        # Several words between "Connection to" and "timed out" are no host.
        "Connection to the database timed out",
        # Only urllib3's capitalization counts.
        "connection to engine-a timed out",
        # After "Failed to resolve", only a quoted value is a name.
        "Failed to resolve the model alias",
    ],
    ids=["several-words", "lowercase", "unquoted"],
)
def test_text_close_to_urllib3s_wording_is_kept(message):
    from serving.exceptions import user_safe_error_for_log

    raw = json.dumps({"error": {"message": message}})

    assert user_safe_upstream_error(raw) == message
    assert user_safe_error_for_log(raw, 502) == message


@pytest.mark.parametrize(
    "message",
    [
        # A timestamp's date and hour are no host, and its minutes no port.
        "Too many requests, try again after 2026-12-07T10:30:00Z.",
        # Nor is a parameter with its value, whichever way it is spelled.
        "max_tokens:16384 is more than this model allows",
        "retry-after:60",
        # A model's version is no host name.
        "gpt-3.5-turbo:16385 is not available",
        # The word "host" two words before it does not make it one.
        "context length for host model gpt-4:8192",
        # A public name is not an internal one.
        "see api.example.edu for the terms",
    ],
    ids=[
        "timestamp",
        "key-number",
        "header-number",
        "model-version",
        "host-model-version",
        "public-name",
    ],
)
def test_a_limit_message_keeps_its_numbers_and_names(message):
    from serving.exceptions import user_safe_error_for_log

    raw = json.dumps({"error": {"message": message}})

    assert user_safe_upstream_error(raw) == message
    assert user_safe_error_for_log(raw, 429) == message


def test_what_merely_looks_like_an_address_is_kept():
    out = user_safe_upstream_error(
        "qwen2.5:14b and llama3:8b answered status:502 at 12:30:45 for gpt-4.1"
    )

    assert out == "qwen2.5:14b and llama3:8b answered status:502 at 12:30:45 for gpt-4.1"


def test_the_live_response_drops_an_address_an_upstream_quoted():
    exc = _make_client_response_error(
        502,
        message="Bad Gateway",
        url="http://10.0.0.12:12003/v1/chat/completions",
        error_body='{"error": {"message": "upstream 10.0.0.12:12003 is not answering"}}',
    )

    msg = scrub_error_for_user(exc, "req_a", 502)

    assert msg == "upstream is not answering (request_id: req_a)"


def test_an_index_in_brackets_is_not_an_address():
    out = user_safe_upstream_error(
        "messages[0].content[1].image_url is invalid; see [::1]:8080 and [10.0.0.12]"
    )

    assert out == "messages[0].content[1].image_url is invalid; see and"
