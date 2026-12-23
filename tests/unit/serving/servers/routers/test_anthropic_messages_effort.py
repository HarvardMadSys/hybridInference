"""Tests for reasoning-effort translation in the Anthropic Messages router.

Claude Code's ``--effort`` arrives as ``output_config.effort``. It reaches an
OpenAI-compatible upstream as ``reasoning_effort`` when the resolved model both
supports the parameter and declares the value. An undeclared ``xhigh`` is sent
as ``high`` where that is declared; every other case drops it *visibly* rather
than forwarding a value the upstream would 400 on.

The regression these guard: before this translation existed the field was not
known by name here at all, so the effort went out with the sanitizer's bulk
drop and was not even named in its warning.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
import pytest_asyncio

from tests.fixtures.server_app import ANTHROPIC_TEST_API_KEY

REASONING_MODEL = "test-reasoner"
PLAIN_MODEL = "test-plain"
#: Declares neither ``high`` nor ``xhigh``.
LOW_MODEL = "test-low"
#: Deliberately not low/medium/high: glm-5.3's real domain has no ``medium``,
#: and a test that used the intuitive three would pass against an
#: implementation that assumed them.
DECLARED_EFFORTS = ["low", "high", "max"]


def _auth():
    return {"x-api-key": ANTHROPIC_TEST_API_KEY}


@pytest_asyncio.fixture
async def effort_client(mock_db_pools, mock_operational_store, mock_log_store):
    """Anthropic test client with one effort-capable model and one without."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI, Header, HTTPException

    from routing.routers import FixedRouter
    from serving.adapters import OpenAICompatAdapter
    from serving.adapters.base import ModelConfig
    from serving.servers.auth import verify_api_key
    from serving.servers.concurrency import enforce_user_concurrency
    from serving.servers.deps import AppServices
    from serving.servers.routers import anthropic_messages

    reasoner_cfg = ModelConfig(
        id=REASONING_MODEL,
        name="Test Reasoner",
        provider="reasoner",
        base_url="https://example-reasoner.test",
        api_key="r-test",
        chat_path="/chat/completions",
        max_output_length=4096,
        supported_params=["temperature", "max_tokens", "stream", "reasoning_effort"],
        reasoning_efforts=DECLARED_EFFORTS,
    )
    plain_cfg = ModelConfig(
        id=PLAIN_MODEL,
        name="Test Plain",
        provider="sglang",
        base_url="https://example-plain.test",
        api_key="p-test",
        chat_path="/chat/completions",
        max_output_length=8192,
        supported_params=["temperature", "max_tokens", "stream"],
    )

    low_cfg = replace(reasoner_cfg, id=LOW_MODEL, reasoning_efforts=["low", "medium", "max"])

    re = FixedRouter()
    re.register_route(REASONING_MODEL, [(OpenAICompatAdapter(reasoner_cfg), 1.0)])
    re.register_route(LOW_MODEL, [(OpenAICompatAdapter(low_cfg), 1.0)])
    re.register_route(PLAIN_MODEL, [(OpenAICompatAdapter(plain_cfg), 1.0)])

    services = AppServices(
        router=re,
        db_pools=mock_db_pools,
        operational_store=mock_operational_store,
        log_store=mock_log_store,
        routing_manager=None,
    )

    @asynccontextmanager
    async def lifespan(app):
        app.state.services = services
        yield

    app = FastAPI(title="Effort Test App", lifespan=lifespan)
    app.state.services = services

    async def fake_verify(
        authorization: str | None = Header(None),
        x_api_key: str | None = Header(None, alias="X-API-Key"),
    ):
        token = (
            authorization[len("Bearer ") :]
            if (authorization or "").startswith("Bearer ")
            else x_api_key
        )
        if token != ANTHROPIC_TEST_API_KEY:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return {"authenticated": True, "user_id": "test-user", "role": "internal"}

    app.dependency_overrides[verify_api_key] = fake_verify
    app.dependency_overrides[enforce_user_concurrency] = lambda: None
    app.include_router(anthropic_messages.router)
    app.add_exception_handler(
        HTTPException, anthropic_messages.anthropic_aware_http_exception_handler
    )

    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def _patch_upstream(monkeypatch):
    """Capture the upstream OpenAI request and return a canned reply."""
    captured: dict = {}

    async def fake_post(self, url, json=None, headers=None, timeout=None, retries=2):
        captured["url"] = url
        captured["json"] = json
        return {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "model": json.get("model") if json else None,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11},
        }

    from serving.http import AsyncHTTPClient

    monkeypatch.setattr(AsyncHTTPClient, "json_post_with_retry", fake_post)
    return captured


def _body(model: str, **extra):
    return {
        "model": model,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hi"}],
        **extra,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "extra"),
    [
        # medium is a real Anthropic level and not a glm-5.3 one. Forwarding it
        # would make the upstream 400 a request whose only fault is a CLI flag;
        # clamping it would silently change what the user asked for.
        pytest.param(
            REASONING_MODEL, {"output_config": {"effort": "medium"}}, id="undeclared-level"
        ),
        pytest.param(
            PLAIN_MODEL, {"output_config": {"effort": "low"}}, id="model-without-the-parameter"
        ),
        pytest.param(
            PLAIN_MODEL, {"output_config": {"effort": "xhigh"}}, id="xhigh-without-the-parameter"
        ),
        # Never raised to the declared max, nor lowered further than high.
        pytest.param(LOW_MODEL, {"output_config": {"effort": "xhigh"}}, id="xhigh-without-high"),
        # Auto stays auto: an unset effort adds nothing to the upstream body.
        pytest.param(REASONING_MODEL, {}, id="no-effort"),
    ],
)
async def test_the_effort_is_dropped_and_the_turn_still_runs(
    effort_client, monkeypatch, caplog, model, extra
):
    captured = _patch_upstream(monkeypatch)

    with caplog.at_level("INFO"):
        r = await effort_client.post("/v1/messages", json=_body(model, **extra), headers=_auth())

    assert r.status_code == 200
    assert "reasoning_effort" not in captured["json"]
    # Said once per drop, and not as a warning: it is the documented outcome.
    levels = [rec.levelname for rec in caplog.records if "Dropped reasoning effort" in rec.message]
    assert levels == (["INFO"] if extra else [])


@pytest.fixture
def logged(monkeypatch) -> list[dict]:
    from serving.servers.routers import anthropic_messages

    rows: list[dict] = []
    monkeypatch.setattr(
        anthropic_messages,
        "_schedule_log_store_task",
        lambda _log_store, **row: rows.append(row),
    )
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra", [{"output_config": {"effort": "xhigh"}}, {"reasoning_effort": "xhigh"}]
)
async def test_xhigh_is_sent_as_high_where_only_high_is_declared(
    effort_client, monkeypatch, caplog, logged, extra
):
    """What Claude Code sends for ``--effort xhigh`` (#2108): not the model's default."""
    captured = _patch_upstream(monkeypatch)

    with caplog.at_level("INFO"):
        r = await effort_client.post(
            "/v1/messages", json=_body(REASONING_MODEL, **extra), headers=_auth()
        )

    assert r.status_code == 200
    assert captured["json"]["reasoning_effort"] == "high"
    [row] = logged
    assert row["metadata"]["reasoning_effort"] == {"requested": "xhigh", "sent": "high"}
    lines = [rec for rec in caplog.records if "reasoning effort" in rec.message]
    assert [rec.levelname for rec in lines] == ["INFO"]
    assert "Lowered reasoning effort 'xhigh' to 'high'" in lines[0].message


@pytest.mark.asyncio
async def test_a_declared_level_is_sent_as_asked(effort_client, monkeypatch, logged):
    captured = _patch_upstream(monkeypatch)
    body = _body(REASONING_MODEL, output_config={"effort": "max"})

    r = await effort_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200
    assert captured["json"]["reasoning_effort"] == "max"
    [row] = logged
    assert "reasoning_effort" not in row["metadata"]


@pytest.mark.asyncio
async def test_output_config_is_named_in_the_dropped_fields_line(
    effort_client, monkeypatch, caplog
):
    """What is left of output_config after the effort is read must not vanish silently.

    The line is DEBUG: dropping these fields is the expected translation, on
    nearly every request to an OpenAI-backed model.
    """
    _patch_upstream(monkeypatch)
    body = _body(REASONING_MODEL, output_config={"format": {"type": "json_schema"}})

    with caplog.at_level("DEBUG"):
        r = await effort_client.post("/v1/messages", json=body, headers=_auth())

    assert r.status_code == 200
    [record] = [rec for rec in caplog.records if "Dropped Anthropic-only fields" in rec.message]
    assert "output_config" in record.message
    assert record.levelname == "DEBUG"
