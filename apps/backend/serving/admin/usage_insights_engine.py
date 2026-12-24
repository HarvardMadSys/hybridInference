"""HTTP transport for an explicitly configured analysis bridge.

The deployment owns model selection, prompts, settings and job scheduling.
Only an operator can configure where sampled content may be sent.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import HTTPException

from serving.http import AsyncHTTPClient, probe_session
from serving.utils.logging import get_logger
from serving.utils.metadata_addresses import refuse_metadata_socket

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

logger = get_logger(__name__)

ENV_AGENTS_DIR = "USAGE_INSIGHTS_AGENTS_DIR"
#: Overrides for the files, for a deployment without that directory.
ENV_AGENTS_URL = "USAGE_INSIGHTS_AGENTS_URL"
ENV_AGENTS_TOKEN = "USAGE_INSIGHTS_AGENTS_TOKEN"

NO_BRIDGE = "No agent bridge configured. Set its address and token or its directory."
STALE_TOKEN = "the agent bridge refused this gateway's token. Check the bridge configuration."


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


def agents_dir() -> Path | None:
    """The directory the bridge copies its ``url`` and ``token`` into."""
    directory = (os.getenv(ENV_AGENTS_DIR) or "").strip()
    return Path(directory) if directory else None


def _dropin(name: str) -> str | None:
    """One small file the bridge left in :func:`agents_dir`, stripped, or None."""
    directory = agents_dir()
    if directory is None:
        return None
    try:
        with (directory / name).open("rb") as f:
            return f.read(4096).decode("utf-8", "replace").strip() or None
    except OSError:
        return None


def agents_url() -> str | None:
    """The agent bridge's base URL, or None when this deployment has none."""
    url = (os.getenv(ENV_AGENTS_URL) or "").strip() or _dropin("url") or ""
    return url.rstrip("/") or None


def agents_token() -> str | None:
    """The bearer token the agent bridge expects, or None when there is none."""
    return (os.getenv(ENV_AGENTS_TOKEN) or "").strip() or _dropin("token")


def agents_configured() -> bool:
    """Whether this deployment has an agent bridge: both its URL and token are known."""
    return bool(agents_url() and agents_token())


def _bridge_headers(user_agent: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {agents_token()}",
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }


@asynccontextmanager
async def _bridge_client() -> AsyncIterator[AsyncHTTPClient]:
    """The HTTP client for one request to the agent bridge, on a connection of its own.

    A request carries the bridge token, and an analysis sampled user prompts.
    The shared pool keeps a connection open after the answer and sends the next
    request to the same address down it, so whatever accepted the connection
    -- whatever listened on the bridge's address then -- would go on receiving
    both, even after the deployment's own bridge is back. Each request runs in
    a short-lived session of its own instead (:func:`serving.http.probe_session`,
    with the shared pool's socket guard): it connects to whatever listens on
    the address now, and its connection is closed after the answer, whatever
    the other end asks for. The shared session and its pool are untouched.
    """
    async with probe_session(refuse_metadata_socket):
        yield AsyncHTTPClient.shared()


def _bridge_message(body: str, fallback: str) -> str:
    """The bridge's own error message from its JSON error body, bounded."""
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        message = body
    return (str(message).strip() or fallback)[:500]


#: The status an administrator sees for each bridge status, and how it reads.
_BRIDGE_ERRORS = {
    401: (502, STALE_TOKEN),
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
        async with _bridge_client() as client:
            data = await client.json_post(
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
        detail = template.format(message=message)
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
        async with _bridge_client() as client:
            data = await client.json_get(
                url,
                headers=_bridge_headers("hybridinference-usage-insights/1.0"),
                timeout=aiohttp.ClientTimeout(total=AGENT_LIST_TIMEOUT_SEC),
            )
    except aiohttp.ClientResponseError as e:
        message = _bridge_message(getattr(e, "error_body", "") or "", e.message or "")
        if e.status == 401:
            message = STALE_TOKEN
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
        raise HTTPException(400, NO_BRIDGE)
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
