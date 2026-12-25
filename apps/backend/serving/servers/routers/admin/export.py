"""Admin export endpoints — JSONL streaming of request logs.

``GET /admin/export/requests`` streams an export to a caller that authenticates
with an ``Authorization`` header: a script. The console cannot hand such a
response to the browser's own download without first holding all of it, so it
asks ``POST /admin/export/requests/link`` for a short-lived signed link and
lets the browser follow it to ``GET /admin/export/requests/download``, which
the browser saves to its downloads as it arrives.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from serving.auth import research_consent
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    admit_admin_session,
    get_admin_audit_actor,
    get_admin_session_id,
    get_admin_user_id,
    get_db_pool,
    get_operational_store,
)
from serving.servers.routers.admin._common import (
    _escape_ilike_substring_term,
    accounts_named,
    planned_reads,
    require_audited_pool,
    require_db_pool,
    resolve_request_outcome_filter,
    resolve_request_source_filter,
)
from serving.servers.streaming_state import STREAMING_RESPONSE_SCOPE_STATE_KEY
from serving.utils.jwt import get_jwt_secret
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator, Mapping

    import asyncpg

    from serving.audit import AuditActor
    from serving.storage.base import OperationalStore

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

#: Characters of JSONL gathered before they are sent, and the event loop is
#: given back. A page of 500 rows with long prompts is 35-126 MB of JSON; built
#: as one string it held the loop for 114-375 ms.
_CHUNK_CHARS = 1024 * 1024

#: Characters of one long text field (a prompt, a response) escaped in one go,
#: so a single large row is serialized a slice at a time.
_FIELD_SLICE_CHARS = 256 * 1024

#: The text fields of a row with content, as the export writes them.
_TEXT_FIELDS = ("prompt", "response")
#: Its JSONB fields, written decoded.
_JSONB_FIELDS = ("tools", "metadata", "request_payload")

#: The ``metadata`` a research export keeps: how the request was served and what
#: was wrong with its output. An allowlist, because the rest names the caller
#: (IP addresses, session, key, project) or the deployment (endpoints), and a key
#: added later must not reach a research dataset unnoticed.
_RESEARCH_METADATA = frozenset(
    {
        "surface",
        "request_type",
        "synthetic_probe",
        "terminal_state",
        "empty_completion",
        "output_flags",
        "payload_truncated",
        "ttft_from_entry_ms",
        "usage_estimated",
        "usage_output_floor",
        "usage_output_floor_bound",
        "offload",
        "reasoning_effort",
    }
)
#: The ``request_payload`` fields a research export drops: those in which a
#: client names its end user, account, device or session, and the MCP servers,
#: whose entries carry credentials.
_RESEARCH_PAYLOAD_DROPPED = frozenset(
    {
        "user",
        "user_id",
        "metadata",
        "client_metadata",
        "safety_identifier",
        "prompt_cache_key",
        "session_id",
        "conversation_id",
        "conversation",
        "mcp_servers",
    }
)

#: How long a download link lasts. It only has to reach the browser's request
#: for it, issued the moment the console receives it; a download that has
#: started runs on however long it takes. Short, because the link is a URL and
#: so lands in access logs.
LINK_TTL_SECONDS = 60
#: The ``aud`` of a download link, which no access token carries.
_LINK_AUDIENCE = "hybridinference/admin-export-download"
#: Domain separation: no other use of JWT_SECRET_KEY derives this key.
_LINK_KEY_LABEL = b"hybridinference/admin-export-link/v1"


def _decode_jsonish(value: Any) -> Any:
    """Return JSONB values as objects even when asyncpg gives us strings."""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        logger.warning("admin export: malformed JSONB string, returning raw")
        return value


def _research_value(name: str, value: Any) -> Any:
    """What a research export writes for the JSONB field *name*.

    ``tools`` goes out whole, like the prompt and the response. A ``metadata``
    or ``request_payload`` that is not an object cannot be filtered, so it is
    left out.
    """
    if name == "tools":
        return value
    if not isinstance(value, dict):
        return None
    if name == "metadata":
        return {key: item for key, item in value.items() if key in _RESEARCH_METADATA}
    return {key: item for key, item in value.items() if key not in _RESEARCH_PAYLOAD_DROPPED}


def _json_pieces(value: Any) -> Iterator[str]:
    """``json.dumps(value)`` in pieces: a long string is escaped one slice at a time.

    Escaping works character by character, and a Python string is sliced by
    code point, so the pieces join to exactly what one call would return.
    """
    if not isinstance(value, str) or len(value) <= _FIELD_SLICE_CHARS:
        yield json.dumps(value)
        return
    yield '"'
    for start in range(0, len(value), _FIELD_SLICE_CHARS):
        yield json.dumps(value[start : start + _FIELD_SLICE_CHARS])[1:-1]
    yield '"'


def _record_pieces(
    row: Mapping[str, Any], *, include_content: bool, research: bool = False
) -> Iterator[str]:
    """One JSONL line for *row*, in pieces that join to its record's ``json.dumps`` and a newline.

    The line is the record the export has always written, field for field and
    byte for byte; only the work of writing it is split, so that no step of it
    is bigger than one slice of a text field or one JSONB value. With
    *research*, the fields that identify the caller are left out of
    ``metadata`` and ``request_payload`` (:func:`_research_value`).
    """
    record: dict[str, Any] = {
        "request_id": row["request_id"],
        "timestamp": row["timestamp"].isoformat(),
        "user_id": row["user_id"],
        "user_name": row["user_name"],
        "user_email": row["user_email"],
        "model_id": row["model_id"],
        "provider": row["provider"],
        "ttft_ms": row["ttft_ms"],
        "latency_ms": row["latency_ms"],
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "reasoning_tokens": row["reasoning_tokens"],
        "cache_read_tokens": row["cache_read_tokens"],
        "cache_write_tokens": row["cache_write_tokens"],
        "total_tokens": row["total_tokens"],
        "cost_usd": (str(row["cost_usd"]) if row["cost_usd"] is not None else None),
        "status_code": row["status_code"],
        "error": row["error"],
        # The batch whose worker ran it; None for a direct request.
        "batch_job_id": row.get("batch_job_id"),
    }
    if not include_content:
        yield json.dumps(record) + "\n"
        return
    # The content fields follow the others, as json.dumps writes a dict: each
    # after ", ", its key, then ": ".
    yield json.dumps(record)[:-1]
    for name in _TEXT_FIELDS:
        yield f', "{name}": '
        yield from _json_pieces(row[name])
    for name in _JSONB_FIELDS:
        yield f', "{name}": '
        value = _decode_jsonish(row[name])
        yield json.dumps(_research_value(name, value) if research else value)
    yield "}\n"


@dataclass(frozen=True, slots=True)
class ExportFilters:
    """Which request logs one export takes.

    Built from the query of a direct export or a link request, and carried in
    a download link's claims, so the rows a link downloads are the ones its
    admin asked for when it was issued.
    """

    start_time: datetime
    end_time: datetime
    user_id: str | None = None
    session_id: str | None = None
    model_id: str | None = None
    model_exact: bool = False
    outcome: str | None = None
    request_type: str | None = None
    source: str | None = None
    batch_id: str | None = None
    include_content: bool = False
    research_consent: bool = False

    def to_claims(self) -> dict[str, Any]:
        """The filters as JSON values, the times in ISO 8601."""
        claims = {name.name: getattr(self, name.name) for name in fields(self)}
        claims["start_time"] = self.start_time.isoformat()
        claims["end_time"] = self.end_time.isoformat()
        return claims

    @classmethod
    def from_claims(cls, claims: Mapping[str, Any]) -> ExportFilters:
        """The filters :meth:`to_claims` wrote."""
        values = {name.name: claims.get(name.name) for name in fields(cls)}
        values["start_time"] = datetime.fromisoformat(claims["start_time"])
        values["end_time"] = datetime.fromisoformat(claims["end_time"])
        # Only a JSON true is true: a string "false", should a claim ever be
        # written as one, must not turn content on.
        values["include_content"] = values["include_content"] is True
        values["research_consent"] = values["research_consent"] is True
        # A link issued before the claim existed matches the model as a substring.
        values["model_exact"] = values["model_exact"] is True
        return cls(**values)


def export_filters(
    start_time: datetime,
    end_time: datetime | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
    model_id: str | None = None,
    model_exact: bool = False,
    outcome: str | None = None,
    request_type: str | None = None,
    source: str | None = None,
    batch_id: str | None = None,
    include_content: bool = False,
    research_consent: bool = False,
) -> ExportFilters:
    """Read an export's filters from the query.

    Query Parameters:
    - start_time: ISO8601 datetime, inclusive lower bound (required)
    - end_time: ISO8601 datetime, inclusive upper bound (defaults to now)
    - user_id: Filter by user ID, name, or email (substring match)
    - session_id: Filter to one session (exact match on ``api_logs.session_id``)
    - model_id: Filter by model ID (substring match)
    - model_exact: Match ``model_id`` exactly instead, as on
      ``/admin/recent-requests``
    - outcome: Outcome class to export, as on ``/admin/recent-requests``
      (``"all"``, ``"errors"``, ``"errors_excluding_disconnects"``,
      ``"client_disconnect"`` or ``"model_queued"``)
    - request_type: ``"embedding"`` to export only embedding requests,
      ``"chat"`` to exclude them; any other value (or omission) applies no filter
    - source: ``"interactive"``, ``"batch"`` or ``"all"``, as on
      ``/admin/recent-requests``; any other value is a 422
    - batch_id: Export one batch's requests (exact match)
    - include_content: If true, include prompt and response fields
    - research_consent: If true, a research export: only requests sent at or
      after their account's research consent (``users.research_consent_at``).
      Requests of an account that never consented, and those it sent before
      it did, are left out, and accounts are named by ``user_id`` alone
      (``user_name`` and ``user_email`` are null). With ``include_content``,
      ``metadata`` and ``request_payload`` go without the fields that identify
      the caller; the prompt, response, tools and error text are not sanitised.
    """
    if start_time.tzinfo is None:
        raise HTTPException(422, "start_time must be timezone-aware (e.g. 2024-01-01T00:00:00Z)")
    if end_time is None:
        end_time = datetime.now(UTC)
    elif end_time.tzinfo is None:
        raise HTTPException(422, "end_time must be timezone-aware (e.g. 2024-01-01T00:00:00Z)")
    filters = ExportFilters(
        start_time=start_time,
        end_time=end_time,
        user_id=user_id,
        session_id=session_id,
        model_id=model_id,
        model_exact=model_exact,
        outcome=outcome,
        request_type=request_type,
        source=source,
        batch_id=batch_id,
        include_content=include_content,
        research_consent=research_consent,
    )
    # Refuse a filter it cannot apply now, before an export or a link starts.
    _where(filters)
    return filters


def _where(
    filters: ExportFilters, user_ids: tuple[str, ...] | None = None
) -> tuple[list[str], list[Any]]:
    """The WHERE clauses and bind parameters that select *filters*' rows.

    *user_ids* is their user search, resolved by :func:`accounts_named`.

    Raises:
        HTTPException: 422 for a ``source`` the list view does not know.
    """
    where_clauses: list[str] = ["l.timestamp >= $1", "l.timestamp <= $2"]
    params: list[Any] = [filters.start_time, filters.end_time]

    # Filters mirror /admin/recent-requests so the JSONL export matches exactly
    # what the admin sees in the Requests tab (which reuses the same filter
    # values): the accounts the user search names, and a substring match on
    # model id, or an exact one under ``model_exact``.
    if user_ids is not None:
        params.append(user_ids)
        where_clauses.append(f"l.user_id = ANY(${len(params)}::text[])")

    if filters.session_id:
        # Exact, and on the indexed column — same predicate as the list view, so
        # a session-scoped export is the rows the admin is looking at and not a
        # superset of them.
        params.append(filters.session_id)
        where_clauses.append(f"l.session_id = ${len(params)}")

    if filters.model_id and filters.model_exact:
        params.append(filters.model_id)
        where_clauses.append(f"l.model_id = ${len(params)}")
    elif filters.model_id:
        params.append(_escape_ilike_substring_term(filters.model_id))
        where_clauses.append(f"l.model_id ILIKE '%' || ${len(params)} || '%' ESCAPE '\\'")

    # Same outcome vocabulary as the list view, so exporting the rows an admin
    # has narrowed to "client disconnects" yields those rows and not the whole
    # error stream. Constant predicate — no bind param to renumber.
    outcome_sql = resolve_request_outcome_filter(filters.outcome)
    if outcome_sql:
        where_clauses.append(outcome_sql)

    # Mirror the /admin/recent-requests request-type filter. Constant predicate
    # (no bind param), so it composes with the cursor/limit placeholders added
    # per batch below.
    if filters.request_type == "embedding":
        where_clauses.append("(l.metadata->>'request_type') = 'embedding'")
    elif filters.request_type == "chat":
        where_clauses.append("(l.metadata->>'request_type') IS DISTINCT FROM 'embedding'")

    # And its source filter: exporting from Recent Requests takes the requests
    # callers made, from the Batches tab the batch worker's. Constant predicate.
    source_sql = resolve_request_source_filter(filters.source)
    if source_sql:
        where_clauses.append(source_sql)

    if filters.batch_id:
        params.append(filters.batch_id)
        where_clauses.append(f"l.batch_job_id = ${len(params)}")

    # A research export: only what an account sent once it had consented to
    # research use. The SELECT already joins users; a request with no account
    # has a NULL consent there, and is left out with those of every account
    # that never consented. Constant predicate.
    if filters.research_consent:
        where_clauses.append(
            "u.research_consent_at IS NOT NULL AND l.timestamp >= u.research_consent_at"
        )

    return where_clauses, params


async def _export_response(
    request: Request,
    filters: ExportFilters,
    *,
    actor: AuditActor,
    pool: asyncpg.Pool | None,
    op_store: OperationalStore | None,
    via: str,
) -> StreamingResponse:
    """Audit an export and stream its rows as JSONL.

    *via* says in the audit row how the export was asked for: ``"direct"`` for
    ``GET /admin/export/requests``, ``"download_link"`` for a link the console
    had issued.
    """
    pool = require_audited_pool(pool, op_store)

    where_clauses, params = _where(filters, await accounts_named(pool, filters.user_id))
    include_content = filters.include_content
    content_cols = (
        ", l.prompt, l.response, l.tools, l.metadata, l.request_payload" if include_content else ""
    )
    # A research export names each account by its id alone: an account's name
    # and email are direct identifiers, which a dataset that may be shared
    # should not carry. The record keeps both fields, empty.
    identity_cols = (
        "NULL::text AS user_name, NULL::text AS user_email, u.research_consent_at"
        if filters.research_consent
        else "u.user_name, u.email AS user_email"
    )
    # A page is held in memory whole, and with content one row can be megabytes
    # of conversation: 20 are few enough for that, and enough that an export of
    # small requests does not spend its time on queries.
    batch_size = 20 if include_content else 500

    start_str = filters.start_time.strftime("%Y%m%d")
    end_str = filters.end_time.strftime("%Y%m%d")
    filename = f"requests-{start_str}-{end_str}.jsonl"

    # Recorded when the export is requested, not when its stream ends: a
    # download the client drops is cancelled with its generator, and an audit
    # write there would be cancelled with it.
    await log_admin_action(
        op_store,
        action="export_requests",
        actor=actor,
        details={
            "range": f"{start_str}-{end_str}",
            "include_content": include_content,
            "user_id": filters.user_id,
            # Which conversation's requests were taken. Without it two
            # session-scoped exports with otherwise identical filters
            # are indistinguishable in the audit log, which exists to
            # record exactly what was accessed.
            "session_id": filters.session_id,
            "model_id": filters.model_id,
            "model_exact": filters.model_exact,
            "outcome": filters.outcome,
            "request_type": filters.request_type,
            "source": filters.source,
            "batch_id": filters.batch_id,
            "research_consent": filters.research_consent,
            "via": via,
        },
    )

    async def generate() -> AsyncGenerator[str, None]:
        # A connection is held for one page's query and released before the
        # page is sent: the client reads at its own pace, and a slow or stalled
        # download must not keep a pooled connection out of everyone else's
        # reach for as long as it takes. The keyset cursor carries the position
        # from one page to the next, so nothing depends on the connection.
        cursor_ts: datetime | None = None
        cursor_id: str | None = None
        while True:
            local_clauses = list(where_clauses)
            local_params = list(params)
            if cursor_ts is not None:
                cursor_ts_idx = len(local_params) + 1
                cursor_id_idx = len(local_params) + 2
                local_clauses.append(
                    f"(l.timestamp, l.request_id) < (${cursor_ts_idx}, ${cursor_id_idx})"
                )
                local_params.append(cursor_ts)
                local_params.append(cursor_id)
            limit_idx = len(local_params) + 1
            local_where = "WHERE " + " AND ".join(local_clauses)
            async with planned_reads(pool) as conn:
                rows = await conn.fetch(
                    f"""
                    SELECT
                        l.request_id, l.user_id, {identity_cols},
                        l.model_id, l.provider, l.timestamp,
                        l.status_code, l.latency_ms, l.ttft_ms,
                        l.prompt_tokens, l.completion_tokens, l.reasoning_tokens,
                        l.cache_read_tokens, l.cache_write_tokens, l.total_tokens,
                        l.cost_usd, l.error, l.batch_job_id{content_cols}
                    FROM api_logs l
                    LEFT JOIN users u ON u.id = l.user_id
                    {local_where}
                    ORDER BY l.timestamp DESC, l.request_id DESC
                    LIMIT ${limit_idx}
                    """,
                    *local_params,
                    batch_size,
                )
            if not rows:
                break
            # Sent about a MiB at a time, each chunk built from rows written a
            # piece at a time (_record_pieces), with the event loop given back
            # after each: however fast the client reads, and however long the
            # prompts, no step holds the loop for more than one chunk's work.
            pieces: list[str] = []
            gathered = 0
            for row in rows:
                # The SQL cutoff avoids fetching ineligible content. Apply the
                # same distribution policy as live experiments before encoding.
                if filters.research_consent and not research_consent.eligible(
                    row.get("research_consent_at"), row["timestamp"]
                ):
                    continue
                for piece in _record_pieces(
                    row, include_content=include_content, research=filters.research_consent
                ):
                    pieces.append(piece)
                    gathered += len(piece)
                    if gathered >= _CHUNK_CHARS:
                        yield "".join(pieces)
                        pieces, gathered = [], 0
                        await asyncio.sleep(0)
            if pieces:
                yield "".join(pieces)
            if len(rows) < batch_size:
                break
            cursor_ts = rows[-1]["timestamp"]
            cursor_id = rows[-1]["request_id"]
            # Freed before the next page is read, not once it has arrived.
            rows = row = None

    # Marked as the long-lived stream it is. ``TimeoutMiddleware`` ends a
    # response at ``REQUEST_TIMEOUT_SECONDS`` (120 s by default) even after its
    # status went out, and knows a stream only by this mark or by an SSE
    # content type; unmarked, an export that takes longer stops short behind a
    # ``200``. Marked, it gets the stream cap
    # (``STREAM_REQUEST_TIMEOUT_SECONDS``) instead, as a batch download does.
    request.scope.setdefault("state", {})[STREAMING_RESPONSE_SCOPE_STATE_KEY] = True
    return StreamingResponse(
        generate(),
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Accel-Buffering": "no",
            # Request logs with their prompts: kept by no cache on the way.
            "Cache-Control": "no-store",
        },
    )


@router.get("/export/requests")
async def admin_export_requests(
    request: Request,
    filters: ExportFilters = Depends(export_filters),
    actor: AuditActor = Depends(get_admin_audit_actor),
    pool=Depends(get_db_pool),
    op_store=Depends(get_operational_store),
) -> StreamingResponse:
    """Stream all request logs matching the given filters as JSONL.

    Takes the query parameters :func:`export_filters` reads. For scripts: the
    console downloads through :func:`admin_export_request_link` instead, so the
    browser saves the file as it arrives.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    return await _export_response(
        request, filters, actor=actor, pool=pool, op_store=op_store, via="direct"
    )


@router.post("/export/requests/link")
async def admin_export_request_link(
    request: Request,
    filters: ExportFilters = Depends(export_filters),
    _actor: AuditActor = Depends(get_admin_audit_actor),
    pool=Depends(get_db_pool),
) -> dict[str, Any]:
    """Issue a short-lived link that downloads this export.

    The browser downloads a file itself only from a plain URL, which it
    requests without the console's ``Authorization`` header. The link stands
    in for that header: it is signed, names this admin's account and session
    and these filters, and lasts :data:`LINK_TTL_SECONDS` -- long enough to
    reach the browser's request for it. A download that has started runs on
    regardless. Following it is audited as the export itself.

    Takes the query parameters :func:`export_filters` reads.

    Requires: an admin signed in with a session. ``ADMIN_TOKEN`` has no
    session to bind a link to; a script downloads
    ``GET /admin/export/requests`` directly.

    Returns:
        ``url``, the link as a path on the gateway, and ``expires_in``, its
        lifetime in seconds.
    """
    user_id = get_admin_user_id(request)
    session_id = get_admin_session_id(request)
    if not user_id or not session_id:
        raise HTTPException(
            403,
            "A download link is issued to a signed-in admin account. "
            "With ADMIN_TOKEN, request GET /admin/export/requests directly.",
        )
    require_db_pool(pool)
    try:
        token = mint_export_link(user_id=user_id, session_id=session_id, filters=filters)
    except ValueError as exc:
        raise HTTPException(
            503, "Download links are unavailable: JWT_SECRET_KEY is not set."
        ) from exc
    # The route's own path, wherever the admin router is mounted.
    download_path = request.app.url_path_for("admin_export_request_download")
    return {
        "url": f"{download_path}?{urlencode({'token': token})}",
        "expires_in": LINK_TTL_SECONDS,
    }


@router.get("/export/requests/download")
async def admin_export_request_download(
    request: Request,
    token: str,
    pool=Depends(get_db_pool),
    op_store=Depends(get_operational_store),
) -> StreamingResponse:
    """Download the export a link from :func:`admin_export_request_link` names.

    Carries no ``Authorization`` header: the browser follows the link itself.
    The link's signature and lifetime are checked, then its account and
    session exactly as on any admin request (:func:`admit_admin_session`), so
    an admin who signed out or lost the role in the meantime is refused.
    """
    try:
        claims = read_export_link(token)
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            401, "This download link has expired. Start the export again from the console."
        ) from exc
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise HTTPException(401, "This download link is not valid.") from exc
    await admit_admin_session(request, op_store, {"sub": claims["sub"], "sid": claims["sid"]})
    filters = ExportFilters.from_claims(claims["f"])
    return await _export_response(
        request,
        filters,
        actor=get_admin_audit_actor(request),
        pool=pool,
        op_store=op_store,
        via="download_link",
    )


def _link_key() -> bytes:
    """The key that signs download links, derived from ``JWT_SECRET_KEY``.

    Its own key, so that no access token is a link and no link an access
    token, although both are signed JWTs from one secret.

    Raises:
        ValueError: When ``JWT_SECRET_KEY`` is not set.
    """
    return hmac.new(get_jwt_secret().encode(), _LINK_KEY_LABEL, hashlib.sha256).digest()


def _now() -> datetime:
    return datetime.now(UTC)


def mint_export_link(*, user_id: str, session_id: str, filters: ExportFilters) -> str:
    """Sign a download link token for *filters*, issued to one admin session.

    It has an ``exp`` and no ``iat``. One instance may issue a link that
    another follows a moment later, and PyJWT refuses an ``iat`` later than its
    own clock: an instance a second behind would turn every link it was handed
    away as "not valid". Without ``iat``, a skew of that size only stretches or
    shortens the minute.
    """
    claims = {
        "aud": _LINK_AUDIENCE,
        "sub": user_id,
        "sid": session_id,
        "exp": _now() + timedelta(seconds=LINK_TTL_SECONDS),
        "f": filters.to_claims(),
    }
    return jwt.encode(claims, _link_key(), algorithm="HS256")


def read_export_link(token: str) -> dict[str, Any]:
    """Verify a download link token and return its claims.

    Raises:
        jwt.ExpiredSignatureError: The link has expired.
        jwt.InvalidTokenError: It is not a link this gateway signed.
        ValueError: ``JWT_SECRET_KEY`` is not set.
    """
    claims = jwt.decode(
        token,
        _link_key(),
        algorithms=["HS256"],
        audience=_LINK_AUDIENCE,
        options={"require": ["exp", "sub", "sid", "f"]},
    )
    if not isinstance(claims.get("f"), dict):
        raise jwt.InvalidTokenError("link carries no filters")
    return claims
