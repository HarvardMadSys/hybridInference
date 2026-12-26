"""Build Nimbus lease fields at dispatch, including time already spent in the gateway.

The gateway estimates the cloud TTFT. Nimbus can evaluate the same line at
its exact prompt length when both coefficients are available.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from serving.adapters import attempt_context
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

logger = get_logger(__name__)

SESSION_HEADER = "X-Session-Id"

# Longer values are left out rather than cut: a cut id matches nothing.
_MAX_HEADER_TEXT = 128


@dataclass(frozen=True, slots=True)
class AdmissionTerms:
    """One request's terms for the admission process that may take it.

    Attributes:
        remote_ttft_ms: The cloud's first-token time for the request, in
            milliseconds, or ``math.inf`` when no cloud route can take it.
        session_id: The caller's session, or None.
        request_id: This gateway's id for the request, or None.
        prompt_tokens: The prompt estimate ``remote_ttft_ms`` was computed
            from, or None when no cloud time was computed. Logged with the
            dispatch, not sent: the process counts the prompt itself.
        remote_ttft_fixed_ms: The fixed part of the line ``remote_ttft_ms`` was
            computed from, in milliseconds, or None when there is no line.
        remote_ttft_per_token_ms: That line's time per prompt token, in
            milliseconds, or None.
    """

    remote_ttft_ms: float
    session_id: str | None = None
    request_id: str | None = None
    prompt_tokens: int | None = None
    remote_ttft_fixed_ms: float | None = None
    remote_ttft_per_token_ms: float | None = None


def admission_context(terms: AdmissionTerms) -> dict[str, Any]:
    """Return the request-context entry that carries ``terms`` to the adapter.

    Push it around the dispatch with ``req_ctx.push(**...)``.
    """
    return {req_ctx.UPSTREAM_ADMISSION: terms}


def _header_text(value: object) -> str | None:
    """Return ``value`` as a header may carry it, or None.

    Printable ASCII of a bounded length: an id is the caller's own text, and a
    header that failed to encode would fail the request it only describes.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_HEADER_TEXT or not (text.isascii() and text.isprintable()):
        return None
    return text


def _current_admission_terms() -> Any:
    """Return the active attempt's admission terms, falling back to ``req_ctx``."""
    return attempt_context.resolve_attempt_field(
        "admission_terms",
        lambda: req_ctx.get().get(req_ctx.UPSTREAM_ADMISSION),
    )


def admission_session() -> str | None:
    """Send the same session ID to SGLang and Nimbus."""
    terms = _current_admission_terms()
    return _header_text(terms.session_id) if isinstance(terms, AdmissionTerms) else None


def _line_term(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def admission_lease_fields(*, now: float | None = None) -> dict[str, Any]:
    """Read the request context immediately before acquiring a lease."""
    context = req_ctx.get()
    fields: dict[str, Any] = {}
    received = context.get(req_ctx.REQUEST_RECEIVED)
    if type(received) in (int, float) and math.isfinite(received):
        sent = time.monotonic() if now is None else now
        fields["elapsed_ms"] = max(0.0, (sent - received) * 1000.0)

    terms = _current_admission_terms()
    if not isinstance(terms, AdmissionTerms):
        # A pinned dispatch has no cloud fallback and therefore no cutoff.
        terms = AdmissionTerms(remote_ttft_ms=math.inf)
    remote = terms.remote_ttft_ms
    if type(remote) in (int, float) and remote >= 0:
        fields["remote_ttft_ms"] = float(remote)
        fixed = _line_term(terms.remote_ttft_fixed_ms)
        per_token = _line_term(terms.remote_ttft_per_token_ms)
        if math.isfinite(remote) and fixed is not None and per_token is not None:
            fields["remote_ttft_fixed_ms"] = fixed
            fields["remote_ttft_per_token_ms"] = per_token
    if session := _header_text(terms.session_id):
        fields["session_id"] = session
    if request := _header_text(terms.request_id):
        fields["caller_request_id"] = request

    logger.info(
        "engine_admission_sent",
        extra={
            "event": "engine_admission_sent",
            "request_id": request or context.get("request_id"),
            "session_id": session,
            "elapsed_ms": fields.get("elapsed_ms"),
            "remote_ttft_ms": "inf" if remote == math.inf else fields.get("remote_ttft_ms"),
            "remote_ttft_fixed_ms": fields.get("remote_ttft_fixed_ms"),
            "remote_ttft_per_token_ms": fields.get("remote_ttft_per_token_ms"),
            "estimated_prompt_tokens": terms.prompt_tokens,
        },
    )
    return fields
