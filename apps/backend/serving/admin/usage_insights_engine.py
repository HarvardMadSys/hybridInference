"""Which engine runs the Usage Insights analyses: this gateway's API or an external agent.

Every Usage Insights caller sends one system prompt and one user message to an
analysis model through :func:`call`: the on-demand analysis
(:mod:`serving.servers.routers.admin.usage_insights`), the daily user portraits
(:mod:`serving.admin.user_portraits`) and their month summaries
(:mod:`serving.admin.user_portrait_summaries`). An administrator picks the
engine in Admin → Settings → Usage Insights:

- ``gateway`` (the default): this gateway's own OpenAI-compatible API, with
  the Usage Insights API key and model.
- ``agent``: an agent CLI on the deployment's host, such as Claude Code
  (``claude-p``), Antigravity (``agy``) or Grok, reached through the host's
  agent bridge, which runs it headless with every tool disabled. The prompts
  then go to that agent's provider, under the account it is signed in with.

The bridge's address and token are operator configuration
(:data:`ENV_AGENTS_URL`, :data:`ENV_AGENTS_TOKEN`), never request input: the
analyses carry sampled user prompts, so where they go must not be choosable
from a request (the same rule as ``usage_insights._analysis_base_url``).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException

from serving.http import AsyncHTTPClient
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)

SETTING_ENGINE = "usage_insights_engine"
SETTING_AGENT = "usage_insights_agent"
SETTING_AGENT_MODEL = "usage_insights_agent_model"
ENGINES = ("gateway", "agent")

ENV_AGENTS_URL = "USAGE_INSIGHTS_AGENTS_URL"
ENV_AGENTS_TOKEN = "USAGE_INSIGHTS_AGENTS_TOKEN"

#: An administrator waits for an interactive analysis, and the edge cuts a
#: request near 125 s; an agent starts slower than an API call does.
AGENT_INTERACTIVE_TIMEOUT_SEC = 100
#: Off the request path: the daily portrait sweep.
AGENT_BACKGROUND_TIMEOUT_SEC = 600
#: One connectivity test.
AGENT_TEST_TIMEOUT_SEC = 90
#: The bridge re-detects agents on request; that runs a few CLI commands.
AGENT_LIST_TIMEOUT_SEC = 60

AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

TEST_SYSTEM_PROMPT = "You are a connectivity check for an analysis service."
TEST_PROMPT = "Reply with exactly: OK"


@dataclass(frozen=True)
class AnalysisEngine:
    """The engine a Usage Insights call runs on, resolved from the settings.

    ``problem`` says why it cannot run (no key, no bridge, no agent chosen);
    ``None`` means it is ready.
    """

    kind: str
    #: The gateway model, or the agent's model ('' for the agent's default).
    model: str
    agent: str | None = None
    api_key: str | None = field(default=None, repr=False)
    problem: str | None = None

    @property
    def label(self) -> str:
        """How results record the engine: the model, or ``agent:model``."""
        if self.kind == "agent":
            return f"{self.agent}:{self.model}" if self.model else (self.agent or "agent")
        return self.model


def agents_url() -> str | None:
    """The agent bridge's base URL, or None when this deployment has none."""
    return (os.getenv(ENV_AGENTS_URL) or "").strip().rstrip("/") or None


def agents_token() -> str | None:
    """The bearer token the agent bridge expects, or None when unset."""
    return (os.getenv(ENV_AGENTS_TOKEN) or "").strip() or None


def agents_configured() -> bool:
    """Whether this deployment has an agent bridge: both its URL and token are set."""
    return bool(agents_url() and agents_token())


def _ui():
    from serving.servers.routers.admin import usage_insights

    return usage_insights


def setting_keys() -> tuple[str, ...]:
    """Every site_settings key :func:`resolve` reads."""
    ui = _ui()
    return (
        SETTING_ENGINE,
        SETTING_AGENT,
        SETTING_AGENT_MODEL,
        ui._SETTING_API_KEY,
        ui._SETTING_MODEL,
    )


def resolve(
    values: Mapping[str, str | None], *, model_override: str | None = None
) -> AnalysisEngine:
    """The engine the settings in *values* name.

    *model_override* replaces the gateway model (the portraits' own model);
    it does not apply to an agent.
    """
    ui = _ui()
    kind = (values.get(SETTING_ENGINE) or "gateway").strip().lower()
    if kind == "agent":
        agent = (values.get(SETTING_AGENT) or "").strip() or None
        model = (values.get(SETTING_AGENT_MODEL) or "").strip()
        problem = None
        if not agents_configured():
            problem = (
                "Usage Insights is set to run through an external agent, but this "
                f"deployment has no agent bridge: set {ENV_AGENTS_URL} and "
                f"{ENV_AGENTS_TOKEN}, or switch back to this gateway's API in "
                "Admin → Settings → Usage Insights."
            )
        elif not agent:
            problem = "No agent chosen: pick one in Admin → Settings → Usage Insights."
        return AnalysisEngine("agent", model, agent=agent, problem=problem)
    api_key = (values.get(ui._SETTING_API_KEY) or "").strip() or None
    model = (model_override or values.get(ui._SETTING_MODEL) or ui._DEFAULT_MODEL).strip()
    problem = (
        None
        if api_key
        else (
            "No analysis API key configured. The analysis runs through this gateway, "
            "so add one of its own API keys in Admin → Settings → Usage Insights."
        )
    )
    return AnalysisEngine("gateway", model, api_key=api_key, problem=problem)


async def from_conn(conn: Any, *, model_override: str | None = None) -> AnalysisEngine:
    """The engine, read from ``site_settings`` on an asyncpg connection."""
    rows = await conn.fetch(
        "SELECT key, value FROM site_settings WHERE key = ANY($1::text[])", list(setting_keys())
    )
    return resolve({row["key"]: row["value"] for row in rows}, model_override=model_override)


async def from_store(op_store: Any) -> AnalysisEngine:
    """The engine, read through the operational store."""
    ui = _ui()
    return resolve({key: await ui._read_setting(op_store, key) for key in setting_keys()})


async def call(
    engine: AnalysisEngine,
    content: str,
    *,
    system_prompt: str,
    max_tokens: int,
    timeout_sec: float,
    interactive: bool,
    user_agent: str,
) -> str:
    """Send *system_prompt* and *content* to *engine*; return the answer text.

    *timeout_sec* bounds a gateway call; an agent gets
    :data:`AGENT_INTERACTIVE_TIMEOUT_SEC` or :data:`AGENT_BACKGROUND_TIMEOUT_SEC`.
    Every failure is an :class:`HTTPException` with an administrator-readable
    detail.
    """
    if engine.problem:
        raise HTTPException(400, engine.problem)
    if engine.kind == "agent":
        return await call_agent(
            engine,
            content,
            system_prompt=system_prompt,
            timeout_sec=AGENT_INTERACTIVE_TIMEOUT_SEC
            if interactive
            else AGENT_BACKGROUND_TIMEOUT_SEC,
            user_agent=user_agent,
        )
    return await _ui()._call_analysis_model(
        engine.api_key,
        engine.model,
        content,
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        timeout_sec=timeout_sec,
        user_agent=user_agent,
    )


def _bridge_headers(user_agent: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {agents_token()}",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }


def _bridge_message(body: str, fallback: str) -> str:
    """The bridge's own error message from its JSON error body, bounded."""
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = body
    return (str(message).strip() or fallback)[:500]


#: The status an administrator sees for each bridge status, and how it reads.
_BRIDGE_ERRORS = {
    401: (502, "the agent bridge refused this gateway's token (check {env})"),
    404: (400, "the agent bridge has no such agent"),
    409: (400, "{message}"),
    429: (429, "{message}"),
    504: (504, "{message}"),
}


async def call_agent(
    engine: AnalysisEngine,
    content: str,
    *,
    system_prompt: str,
    timeout_sec: float,
    user_agent: str,
) -> str:
    """One call through the agent bridge; the bridge enforces *timeout_sec* on the agent."""
    url = f"{agents_url()}/v1/chat/completions"
    body = {
        "model": engine.label,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content},
        ],
        "timeout": int(timeout_sec),
    }
    name = engine.agent or "agent"
    try:
        data = await AsyncHTTPClient.shared().json_post(
            url,
            json=body,
            headers=_bridge_headers(user_agent),
            # The bridge times the agent out itself; this only bounds a stuck bridge.
            timeout=aiohttp.ClientTimeout(total=timeout_sec + 30),
        )
    except aiohttp.ClientResponseError as e:
        message = _bridge_message(getattr(e, "error_body", "") or "", e.message or "")
        status, template = _BRIDGE_ERRORS.get(e.status, (502, "{message}"))
        logger.warning("usage-insights agent %s: bridge answered %s", name, e.status)
        detail = template.format(message=message, env=ENV_AGENTS_TOKEN)
        raise HTTPException(status, f"Agent {name}: {detail}") from e
    except TimeoutError as e:
        raise HTTPException(504, f"Agent {name} took too long to answer.") from e
    except (aiohttp.ClientError, json.JSONDecodeError) as e:
        logger.warning("usage-insights agent bridge unreachable: %s", e)
        raise HTTPException(502, f"Could not reach the agent bridge at {agents_url()}.") from e
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise HTTPException(502, f"Agent {name}: unexpected answer from the agent bridge.") from e
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(502, f"Agent {name} returned an empty answer.")
    return text.strip()


async def list_agents(*, refresh: bool = False) -> dict[str, Any]:
    """The agents the bridge detects on the host, as it reports them.

    ``{"configured": False, "agents": []}`` when this deployment has no bridge.
    """
    if not agents_configured():
        return {"configured": False, "agents": [], "checked_at": None}
    url = f"{agents_url()}/v1/agents" + ("?refresh=1" if refresh else "")
    try:
        data = await AsyncHTTPClient.shared().json_get(
            url,
            headers=_bridge_headers("hybridinference-usage-insights/1.0"),
            timeout=aiohttp.ClientTimeout(total=AGENT_LIST_TIMEOUT_SEC),
        )
    except aiohttp.ClientResponseError as e:
        message = _bridge_message(getattr(e, "error_body", "") or "", e.message or "")
        if e.status == 401:
            message = f"the agent bridge refused this gateway's token (check {ENV_AGENTS_TOKEN})"
        raise HTTPException(502, f"Agent bridge: {message}") from e
    except (TimeoutError, aiohttp.ClientError, json.JSONDecodeError) as e:
        raise HTTPException(502, f"Could not reach the agent bridge at {agents_url()}.") from e
    agents = [a for a in data.get("agents") or [] if isinstance(a, dict) and a.get("id")]
    return {"configured": True, "agents": agents, "checked_at": data.get("checked_at")}


async def test_agents(
    only: list[str] | None = None, *, models: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Ask every detected agent (or those in *only*) for a one-word answer.

    *models* picks the model to test per agent; otherwise its default. An agent
    that is not installed or not signed in is reported without a call.
    """
    listing = await list_agents(refresh=True)
    if not listing["configured"]:
        raise HTTPException(
            400,
            f"This deployment has no agent bridge: set {ENV_AGENTS_URL} and {ENV_AGENTS_TOKEN}.",
        )
    models = models or {}

    async def _one(agent: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(agent["id"])
        model = models.get(agent_id) or agent.get("default_model") or ""
        result: dict[str, Any] = {
            "agent": agent_id,
            "model": model or None,
            "ok": False,
            "latency_ms": None,
            "reply": None,
            "error": None,
        }
        if not agent.get("installed"):
            result["error"] = "Not installed on the host."
            return result
        if not agent.get("signed_in"):
            result["error"] = str(agent.get("detail") or "Not signed in on the host.")
            return result
        started = time.monotonic()
        try:
            reply = await call_agent(
                AnalysisEngine("agent", model, agent=agent_id),
                TEST_PROMPT,
                system_prompt=TEST_SYSTEM_PROMPT,
                timeout_sec=AGENT_TEST_TIMEOUT_SEC,
                user_agent="hybridinference-usage-insights/1.0",
            )
        except HTTPException as exc:
            result["error"] = str(exc.detail)
        else:
            result.update(ok=True, reply=reply[:200])
        result["latency_ms"] = int((time.monotonic() - started) * 1000)
        return result

    wanted = [a for a in listing["agents"] if only is None or a["id"] in only]
    return list(await asyncio.gather(*(_one(agent) for agent in wanted)))
