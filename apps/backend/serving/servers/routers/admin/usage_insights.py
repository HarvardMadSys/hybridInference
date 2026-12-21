"""Admin Usage Insights endpoint — LLM-powered analysis of how users prompt.

The admin analytics tab answers *how much* traffic flows through the gateway.
This endpoint answers *what for*: it randomly samples stored ``api_logs``
request payloads (system-prompt openers + user turns + client user-agents) and
asks an LLM to summarize which harnesses/agents people run, what kinds of tasks
they work on, and any notable usage patterns. Sampling at random (rather than
taking the latest N) keeps the report from being dominated by whatever a user
happened to be doing in their most recent session.

The analysis engine is this gateway's own OpenAI-compatible API (the API key
and model) or, when an administrator picks one, an agent CLI on the host
reached through its agent bridge (:mod:`serving.admin.usage_insights_engine`).
Both are configured once in Admin → Settings (stored in ``site_settings`` and
read server-side), not supplied per request. GET ``/admin/usage-insights/agents``
lists the agents the bridge detects and POST ``.../agents/test`` sends each a
one-word prompt. The
analyze action runs site-wide from the Usage Insights tab or scoped to one user
from that user's admin detail panel. POST ``/admin/usage-insights/samples``
returns the same random draw (user-turn text only, not assistant/tool turns)
without calling the analysis model, so an admin can inspect the turns the
report is based on.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import aiohttp
from fastapi import APIRouter, Depends, HTTPException

from serving.admin import usage_insights_engine as engines
from serving.audit import AuditActor, AuditTarget
from serving.config.site_identity import get_site_identity
from serving.http import AsyncHTTPClient
from serving.schemas_admin import (
    UsageInsightsAgents,
    UsageInsightsAgentTestRequest,
    UsageInsightsAgentTestResponse,
    UsageInsightsRequest,
    UsageInsightsResponse,
    UsageInsightsSample,
    UsageInsightsSamplesResponse,
    UsageInsightsSettings,
    UsageInsightsSettingsUpdate,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_db_logger,
    get_operational_store,
    verify_admin_access,
)
from serving.utils.logging import get_logger
from serving.utils.prompt_sampling import (
    as_payload_dict,
    block_text,
    messages_of,
    referer_from_metadata,
    system_opener,
    user_agent_from_metadata,
    user_messages,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

# site_settings keys for the analysis provider config.
_SETTING_API_KEY = "usage_insights_api_key"
_SETTING_MODEL = "usage_insights_model"

# Default analysis model. Must be a chat model this deployment actually serves
# (see GET /v1/models) — an unserved id makes the upstream return "model not
# found" and the analysis fails. Deployments set their own in
# Admin -> Settings; a deployment whose catalogue differs overrides it there.
_DEFAULT_MODEL = "glm-5.1"


def _analysis_base_url() -> str:
    """Return this gateway's own OpenAI-compatible API base.

    The analysis call sends sampled user prompts, so the target must be the
    deployment's own gateway: a hardcoded host would have shipped every
    operator's user content to whoever that host belongs to. Resolved from
    operator configuration (site identity, else the local gateway), never from
    request input, so the "fixed, trusted host" property that protects the
    admin's stored key and the sampled content still holds.
    """
    base = get_site_identity().public_base_url.rstrip("/")
    if base:
        return f"{base}/v1"
    # No public URL configured, so the only thing left is a guess — and the
    # guess has to include a port. 8080 is the Compose stack's; the staging
    # systemd unit in this repository runs on 8000, and a deployment that
    # chose neither would silently post its sampled prompts nowhere. Say what
    # is missing instead: this feature needs to know its own address.
    raise HTTPException(
        status_code=503,
        detail=(
            "Usage Insights sends sampled prompts to this gateway's own API, "
            "so it needs to know this deployment's address. Set "
            "SITE_PUBLIC_BASE_URL (or supply it through the distribution "
            "manifest) and retry."
        ),
    )


_SYSTEM_PROMPT = (
    "You are a product analyst for an LLM inference gateway. You are given a "
    "sample of real API requests that users sent through the gateway. Each "
    "sample includes the calling client's user-agent, the opening of the system "
    "prompt (which usually identifies the coding agent or harness, e.g. Claude "
    "Code, Kilo Code, Cline, Aider, opencode), and the user's message(s).\n\n"
    "Analyze how people are actually using the gateway and write a concise "
    "Markdown report with these sections:\n"
    "1. **Client tools & harnesses** — which agents/SDKs dominate.\n"
    "2. **Use cases** — what kinds of tasks (coding, writing, data, agents, "
    "roleplay, etc.) and, where visible, what projects/domains.\n"
    "3. **Usage patterns** — conversation style, prompt length, multi-turn vs "
    "one-shot, tool use, anything notable.\n"
    "4. **Notable or anomalous behavior** — heavy users, abuse signals, or "
    "surprising requests, if any.\n"
    "5. **Takeaways** — 2-4 short bullets an operator can act on.\n\n"
    "Be specific and ground claims in the samples. Do not invent data. If the "
    "sample is small or skewed, say so. Never reproduce secrets or full "
    "personal data verbatim."
)

# Cap how much text we ship to the analysis model regardless of per-message
# truncation, so a handful of giant prompts can't blow the context window.
_MAX_PROMPT_CHARS = 60_000

# Size of the candidate window the sample is drawn from. We randomly sample the
# requested number of rows out of (at most) this many of the user's most recent
# requests, rather than just taking the latest N. Sampling at random gives a
# more representative picture of how someone uses the gateway over time — the
# absolute-latest requests are often one in-progress session and overweight
# whatever that user happened to be doing in the last few minutes. We cap the
# pool instead of randomizing over all of api_logs because an unbounded
# ``ORDER BY random()`` forces a full table scan + sort that gets slow as the
# log grows; for a user with fewer requests than the cap this samples their
# entire history.
_SAMPLE_POOL = 5_000

# Bound the analysis report length. Unbounded generation is the dominant source
# of latency and is what made a slow report exceed the edge proxy timeout (the
# browser then sees an HTML 5xx as a generic "Network error"). A concise report
# fits comfortably under this.
_MAX_OUTPUT_TOKENS = 8192

# Keep the upstream call well under the edge/proxy timeout (Cloudflare 125s,
# some reverse proxies 60s) so a slow model yields a clean JSON 504 from us
# rather than an edge HTML error page surfaced to the client as "Network error".
_ANALYSIS_TIMEOUT_SEC = 55


def _mask_key(key: str) -> str:
    """Return a non-reversible tail hint of an API key for UI recognition."""
    tail = key[-4:] if len(key) >= 4 else key
    return f"…{tail}"


async def _read_setting(op_store, key: str) -> str | None:
    """Return a non-empty string site_settings value, or None when unset."""
    row = await op_store.get_setting(key)
    if not row:
        return None
    value = row.get("value")
    return value if isinstance(value, str) and value != "" else None


async def _load_provider(op_store) -> tuple[str | None, str]:
    """Resolve the configured (api_key, model). model falls back to the default."""
    api_key = await _read_setting(op_store, _SETTING_API_KEY)
    model = await _read_setting(op_store, _SETTING_MODEL) or _DEFAULT_MODEL
    return api_key, model


async def _resolve_user_id(conn, payload: UsageInsightsRequest) -> str | None:
    """Resolve the optional user scope to a user_id (raises 404 if not found)."""
    if payload.user_id:
        return payload.user_id
    if payload.user_email:
        row = await conn.fetchrow(
            "SELECT id FROM users WHERE lower(trim(email)) = lower(trim($1))",
            payload.user_email,
        )
        if row is None:
            raise HTTPException(404, f"No user found for email {payload.user_email!r}")
        return str(row["id"])
    return None


async def _fetch_samples(conn, user_id: str | None, payload: UsageInsightsRequest) -> list[dict]:
    """Randomly sample api_logs rows (optionally scoped to one user) with payloads.

    Draws ``payload.limit`` rows uniformly at random from the user's most recent
    ``_SAMPLE_POOL`` requests instead of taking the latest N, so the report
    reflects varied behavior across many sessions rather than just the last one.
    """
    # Exclude rows that carry no chat content or that would pollute the report:
    #  - embeddings (metadata.request_type = "embedding") have a payload but no
    #    messages/system, so they render as "<none captured>" and can crowd out
    #    real prompts (same exclusion the request-metrics/export queries use).
    #  - this feature's own analysis calls, which we mark as synthetic probes so
    #    the gateway skips logging them; the metadata.synthetic_probe filter is a
    #    belt-and-braces guard for when log_synthetic_probes is enabled.
    # request_payload and prompt are written together (both only when full-content
    # storage is on), so "payload present" still selects rows that have content —
    # but the *content* now lives in the prompt column, which is why it is
    # selected below and handed to the extractors.
    _row_filter = (
        "(l.metadata->>'request_type') IS DISTINCT FROM 'embedding'"
        " AND (l.metadata->>'synthetic_probe') IS DISTINCT FROM 'true'"
    )
    # Two-stage, set-oriented candidate selection so we never run correlated
    # ring subqueries before LIMIT (which would probe all 16 partitions per
    # scanned row when no payloads are retained). ``ring_pool`` reads the
    # partial payload indexes on ``api_log_content``; ``inline_pool`` only
    # checks pre-ring / inline rows newer than the oldest ring candidate once
    # ``ring_pool`` fills the window. Full content is rebuilt through
    # ``api_logs_full`` only for the drawn sample.
    if user_id:
        rows = await conn.fetch(
            f"""
            WITH ring_pool AS (
                SELECT l.id, l.timestamp
                FROM api_log_content c
                JOIN api_logs l ON l.id = c.log_id
                WHERE c.user_key = $1
                  AND c.request_payload IS NOT NULL
                  AND l.user_id = $1
                  AND {_row_filter}
                ORDER BY l.timestamp DESC
                LIMIT $2
            ),
            ring_floor AS (
                SELECT CASE WHEN count(*) >= $2 THEN min(timestamp) END AS min_ts
                FROM ring_pool
            ),
            inline_pool AS (
                SELECT l.id, l.timestamp
                FROM api_logs l
                CROSS JOIN ring_floor rf
                WHERE l.user_id = $1
                  AND l.request_payload IS NOT NULL
                  AND (rf.min_ts IS NULL OR l.timestamp > rf.min_ts OR l.timestamp IS NULL)
                  AND {_row_filter}
                ORDER BY l.timestamp DESC
                LIMIT $2
            ),
            pool AS (
                SELECT id, timestamp FROM (
                    SELECT id, timestamp FROM ring_pool
                    UNION
                    SELECT id, timestamp FROM inline_pool
                ) combined
                ORDER BY timestamp DESC
                LIMIT $2
            ),
            drawn AS (
                SELECT id FROM pool ORDER BY random() LIMIT $3
            )
            SELECT f.timestamp, f.model_id, f.provider, f.metadata, f.request_payload, f.prompt
            FROM drawn
            JOIN api_logs_full f ON f.id = drawn.id
            """,
            user_id,
            _SAMPLE_POOL,
            payload.limit,
        )
    else:
        rows = await conn.fetch(
            f"""
            WITH ring_pool AS (
                SELECT l.id, l.timestamp
                FROM api_log_content c
                JOIN api_logs l ON l.id = c.log_id
                WHERE c.user_key <> ''
                  AND c.request_payload IS NOT NULL
                  AND l.user_id IS NOT NULL
                  AND {_row_filter}
                ORDER BY c.log_id DESC
                LIMIT $1
            ),
            ring_floor AS (
                SELECT CASE WHEN count(*) >= $1 THEN min(timestamp) END AS min_ts
                FROM ring_pool
            ),
            inline_pool AS (
                SELECT l.id, l.timestamp
                FROM api_logs l
                CROSS JOIN ring_floor rf
                WHERE l.user_id IS NOT NULL
                  AND l.request_payload IS NOT NULL
                  AND (rf.min_ts IS NULL OR l.timestamp > rf.min_ts OR l.timestamp IS NULL)
                  AND {_row_filter}
                ORDER BY l.timestamp DESC
                LIMIT $1
            ),
            pool AS (
                SELECT id, timestamp FROM (
                    SELECT id, timestamp FROM ring_pool
                    UNION
                    SELECT id, timestamp FROM inline_pool
                ) combined
                ORDER BY timestamp DESC
                LIMIT $1
            ),
            drawn AS (
                SELECT id FROM pool ORDER BY random() LIMIT $2
            )
            SELECT f.timestamp, f.model_id, f.provider, f.metadata, f.request_payload, f.prompt
            FROM drawn
            JOIN api_logs_full f ON f.id = drawn.id
            """,
            _SAMPLE_POOL,
            payload.limit,
        )
    # The random draw returns rows in arbitrary order; sort newest-first so the
    # rendered "Request N" blocks and their timestamps read chronologically.
    dated = [r for r in rows if r["timestamp"] is not None]
    undated = [r for r in rows if r["timestamp"] is None]
    dated.sort(key=lambda r: r["timestamp"], reverse=True)
    rows = dated + undated
    samples: list[dict] = []
    for r in rows:
        samples.append(_sample_of(r, payload.max_chars))
        # Up to 200 stored conversations, each up to megabytes, are decoded
        # here: one per step, with the event loop given back between them.
        await asyncio.sleep(0)
    return samples


def _sample_of(row, max_chars: int) -> dict:
    """What one sampled row shows: its client, its system opener and its user turns.

    Each stored value is decoded once. The turns live in the prompt column;
    request_payload keeps a copy only on rows logged before the
    de-duplication, which :func:`messages_of` falls back to. Both extractors
    take the decoded list as it is.
    """
    body = as_payload_dict(row["request_payload"])
    turns = messages_of(body, row["prompt"])
    metadata = as_payload_dict(row["metadata"])
    return {
        "timestamp": row["timestamp"].isoformat() if row["timestamp"] else None,
        "model_id": row["model_id"],
        "provider": row["provider"],
        "user_agent": user_agent_from_metadata(metadata),
        "referer": referer_from_metadata(metadata),
        "system_opener": system_opener(body, max_chars, turns),
        "user_messages": user_messages(body, max_chars, turns),
    }


def _render_samples(samples: list[dict]) -> tuple[str, int]:
    """Format sampled requests into a compact, bounded text block for the LLM.

    Returns the rendered text and the number of requests that fit the budget.
    """
    blocks: list[str] = []
    total = 0
    used = 0
    for i, s in enumerate(samples, 1):
        lines = [
            f"### Request {i}",
            f"- time: {s['timestamp']}",
            f"- model: {s['model_id']} ({s['provider']})",
            f"- user_agent: {s['user_agent'] or 'unknown'}",
            f"- referer: {s['referer'] or 'unknown'}",
        ]
        if s["system_opener"]:
            lines.append(f"- system prompt opener: {s['system_opener']}")
        if s["user_messages"]:
            joined = "\n".join(f"  - {m}" for m in s["user_messages"])
            lines.append(f"- user message(s):\n{joined}")
        else:
            lines.append("- user message(s): <none captured>")
        block = "\n".join(lines)
        if total + len(block) > _MAX_PROMPT_CHARS:
            # Always include at least the first sample, truncated to the budget,
            # so a single oversized payload still yields a usable analysis.
            if not blocks:
                blocks.append(block[:_MAX_PROMPT_CHARS])
                used += 1
            break
        blocks.append(block)
        total += len(block)
        used += 1
    return "\n\n".join(blocks), used


def _message_text(message: dict) -> str:
    """Extract assistant text from an OpenAI-shape message.

    Handles plain string ``content``, a list of content blocks, and reasoning
    models that leave ``content`` empty but populate ``reasoning_content``.
    """
    content = message.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = [
            block_text(b)
            for b in content
            if isinstance(b, dict) and b.get("type") in (None, "text")
        ]
        joined = "\n".join(p for p in parts if p)
        if joined.strip():
            return joined
    reasoning = message.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning
    return ""


async def _call_analysis_model(
    api_key: str,
    model: str,
    content: str,
    *,
    system_prompt: str = _SYSTEM_PROMPT,
    max_tokens: int = _MAX_OUTPUT_TOKENS,
    timeout_sec: float = _ANALYSIS_TIMEOUT_SEC,
    user_agent: str = "hybridinference-usage-insights/1.0",
) -> str:
    """Call the OpenAI-compatible chat-completions endpoint and return the text.

    The keyword arguments let the daily user portraits
    (:mod:`serving.admin.user_portraits`), which run off the request path,
    use their own instructions, output budget and a longer timeout. Every
    failure is an :class:`HTTPException` with an administrator-readable detail.
    """
    url = _analysis_base_url().rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ],
        "temperature": 0.3,
        "max_tokens": max_tokens,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        # The analysis call is handled by the gateway itself. Marking it a
        # synthetic probe keeps it out of api_logs (so a later report can't
        # re-sample it) and off the admin's quota.
        "X-Probe": "synthetic",
        "User-Agent": user_agent,
    }
    try:
        data = await AsyncHTTPClient.shared().json_post(
            url,
            json=body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_sec),
        )
    except aiohttp.ClientResponseError as e:
        # The upstream is the gateway's own trusted domain; surface a bounded
        # snippet of its error to help the admin diagnose (e.g. bad key, unknown
        # model). The api_key is a request header, not echoed in the body.
        detail = getattr(e, "error_body", "") or e.message
        snippet = str(detail)[:500]
        logger.warning("usage-insights analysis upstream error: status=%s", e.status)
        raise HTTPException(
            502, f"Analysis model returned an error (HTTP {e.status}): {snippet}"
        ) from e
    except TimeoutError as e:
        # aiohttp's timeout. Return a clean JSON 504 before the edge proxy would
        # cut the request with a non-JSON 5xx (which the client shows as a
        # generic "Network error").
        logger.warning("usage-insights analysis timed out after %ss", timeout_sec)
        raise HTTPException(
            504,
            "The analysis model took too long to respond. Try a smaller sample "
            "size, or pick a faster model in Settings → Usage Insights.",
        ) from e
    except (aiohttp.ClientError, json.JSONDecodeError) as e:
        logger.warning("usage-insights analysis call failed: %s", e)
        raise HTTPException(502, "Could not reach the analysis model.") from e

    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as e:
        raise HTTPException(502, "Analysis model returned an unexpected response shape.") from e
    text = _message_text(message) if isinstance(message, dict) else ""
    if not text.strip():
        raise HTTPException(502, "Analysis model returned an empty response.")
    return text.strip()


@router.get("/usage-insights/settings", response_model=UsageInsightsSettings)
async def get_usage_insights_settings(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> UsageInsightsSettings:
    """Return the stored analysis-provider config (never the raw API key)."""
    if not op_store:
        raise HTTPException(500, "Database not configured")
    return await _settings_view(op_store)


async def _settings_view(op_store) -> UsageInsightsSettings:
    api_key, model = await _load_provider(op_store)
    engine = await engines.from_store(op_store)
    agent = await _read_setting(op_store, engines.SETTING_AGENT)
    agent_model = await _read_setting(op_store, engines.SETTING_AGENT_MODEL)
    return UsageInsightsSettings(
        configured=bool(api_key),
        api_key_hint=_mask_key(api_key) if api_key else None,
        model=model,
        engine="agent" if engine.kind == "agent" else "gateway",
        agent=agent,
        agent_model=agent_model,
        agents_configured=engines.agents_configured(),
        effective=engine.label,
        problem=engine.problem,
    )


@router.put("/usage-insights/settings", response_model=UsageInsightsSettings)
async def update_usage_insights_settings(
    payload: UsageInsightsSettingsUpdate,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> UsageInsightsSettings:
    """Set or clear the analysis API key and/or model."""
    if not op_store:
        raise HTTPException(500, "Database not configured")

    # Validate before any writes so a rejected model can't leave the api_key
    # half-applied. A whitespace-only model passes Field(min_length=1) but
    # strips to "", which we must not persist.
    model_value: str | None = None
    if payload.model is not None:
        model_value = payload.model.strip()
        if not model_value:
            raise HTTPException(400, "Model name cannot be empty or whitespace only.")

    agent_value = payload.agent.strip() if payload.agent is not None else None
    if agent_value and not engines.AGENT_ID_RE.match(agent_value):
        raise HTTPException(400, "An agent id is lowercase letters, digits, '-' and '_'.")
    agent_model_value = payload.agent_model.strip() if payload.agent_model is not None else None
    if payload.engine == "agent":
        await _check_agent_choice(
            op_store,
            agent_value
            if agent_value is not None
            else await _read_setting(op_store, engines.SETTING_AGENT),
        )

    if payload.api_key is not None:
        key = payload.api_key.strip()
        if key:
            await op_store.set_setting(_SETTING_API_KEY, key, "str", admin_id)
        else:
            await op_store.delete_setting(_SETTING_API_KEY)
    if model_value is not None:
        await op_store.set_setting(_SETTING_MODEL, model_value, "str", admin_id)
    for key, value in (
        (engines.SETTING_ENGINE, payload.engine),
        (engines.SETTING_AGENT, agent_value),
        (engines.SETTING_AGENT_MODEL, agent_model_value),
    ):
        if value is None:
            continue
        if value:
            await op_store.set_setting(key, value, "str", admin_id)
        else:
            await op_store.delete_setting(key)

    await log_admin_action(
        op_store,
        action="usage_insights_settings_update",
        details={
            "api_key_changed": payload.api_key is not None,
            "model_changed": payload.model is not None,
            **({"engine": payload.engine} if payload.engine is not None else {}),
            **({"agent": agent_value} if agent_value is not None else {}),
            **({"agent_model": agent_model_value} if agent_model_value is not None else {}),
        },
        actor=actor,
    )
    return await _settings_view(op_store)


async def _check_agent_choice(op_store, agent: str | None) -> None:
    """Refuse to switch to an agent this deployment cannot reach or does not have."""
    if not engines.agents_configured():
        raise HTTPException(400, engines.NO_BRIDGE)
    if not agent:
        raise HTTPException(400, "Choose the agent to run Usage Insights with.")
    listing = await engines.list_agents()
    if not any(a.get("id") == agent for a in listing["agents"]):
        raise HTTPException(400, f"The agent bridge has no agent {agent!r}.")


async def _collect_samples(
    conn, payload: UsageInsightsRequest
) -> tuple[list[dict], str | None, str]:
    """Resolve the scope, sample rows, and 404 when nothing is stored."""
    user_id = await _resolve_user_id(conn, payload)
    samples = await _fetch_samples(conn, user_id, payload)
    if not samples:
        raise HTTPException(404, "No requests with stored payloads found for the chosen scope.")
    scope = payload.user_email or user_id or "all users"
    return samples, user_id, scope


@router.post("/usage-insights/samples", response_model=UsageInsightsSamplesResponse)
async def admin_sample_usage(
    payload: UsageInsightsRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    db_logger=Depends(get_db_logger),
) -> UsageInsightsSamplesResponse:
    """Return the same random sample Analyze usage would send to the LLM.

    Does not call the analysis model, so it does not need the Settings key and
    returns immediately. Each sample is the request's user-turn text (plus the
    system-prompt opener and client user-agent), not the full conversation.
    """
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")

    async with db_logger.pool.acquire() as conn:
        samples, user_id, scope = await _collect_samples(conn, payload)

    await log_admin_action(
        db_logger,
        action="usage_insights_samples",
        details={"sampled_requests": len(samples), "scope": scope},
        actor=actor,
        target=AuditTarget.user(user_id) if user_id else None,
    )

    return UsageInsightsSamplesResponse(
        samples=[UsageInsightsSample.model_validate(s) for s in samples],
        sampled_requests=len(samples),
        scope=scope,
    )


@router.post("/usage-insights/analyze", response_model=UsageInsightsResponse)
async def admin_analyze_usage(
    payload: UsageInsightsRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    db_logger=Depends(get_db_logger),
    op_store=Depends(get_operational_store),
) -> UsageInsightsResponse:
    """Sample stored request payloads and summarize how users use the gateway."""
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")
    if not op_store:
        raise HTTPException(500, "Database not configured")

    engine = await engines.from_store(op_store)
    if engine.problem:
        raise HTTPException(400, engine.problem)

    async with db_logger.pool.acquire() as conn:
        samples, user_id, scope = await _collect_samples(conn, payload)

    rendered, used = _render_samples(samples)
    content = (
        f"Here is a sample of {used} request(s) sent through the gateway "
        f"(scope: {scope}). Analyze how the gateway is being used.\n\n{rendered}"
    )

    analysis = await engines.call(
        engine,
        content,
        system_prompt=_SYSTEM_PROMPT,
        max_tokens=_MAX_OUTPUT_TOKENS,
        timeout_sec=_ANALYSIS_TIMEOUT_SEC,
        interactive=True,
        user_agent="hybridinference-usage-insights/1.0",
    )

    await log_admin_action(
        db_logger,
        action="usage_insights_analyze",
        details={"sampled_requests": used, "model": engine.label, "scope": scope},
        actor=actor,
        target=AuditTarget.user(user_id) if user_id else None,
    )

    return UsageInsightsResponse(
        analysis=analysis,
        model=engine.label,
        sampled_requests=used,
        scope=scope,
        generated_at=datetime.now(UTC),
    )


@router.get("/usage-insights/agents", response_model=UsageInsightsAgents)
async def list_usage_insights_agents(
    refresh: bool = False,
    _admin_id: str = Depends(verify_admin_access),
) -> UsageInsightsAgents:
    """The agent CLIs the host's agent bridge detects, and whether each can run."""
    return UsageInsightsAgents.model_validate(await engines.list_agents(refresh=refresh))


@router.post("/usage-insights/agents/test", response_model=UsageInsightsAgentTestResponse)
async def test_usage_insights_agents(
    payload: UsageInsightsAgentTestRequest,
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> UsageInsightsAgentTestResponse:
    """Send every detected agent (or those named) a one-word prompt, no user data.

    The agent Usage Insights runs with is tested with its configured model.
    """
    models: dict[str, str] = {}
    if op_store:
        agent = await _read_setting(op_store, engines.SETTING_AGENT)
        agent_model = await _read_setting(op_store, engines.SETTING_AGENT_MODEL)
        if agent and agent_model:
            models[agent] = agent_model
    results = await engines.test_agents(payload.agents, models=models)
    return UsageInsightsAgentTestResponse.model_validate({"results": results})
