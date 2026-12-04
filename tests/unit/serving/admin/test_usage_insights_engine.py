"""The Usage Insights engine: this gateway's API, or an external agent through the bridge."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi import HTTPException

from serving.admin import usage_insights_engine as engines
from serving.http import AsyncHTTPClient
from serving.servers.routers.admin import usage_insights as ui

BRIDGE = "http://host.docker.internal:8791"


@pytest.fixture
def dropin(monkeypatch, tmp_path):
    """The directory the bridge copies its url and token into, empty, with no overrides."""
    monkeypatch.setenv(engines.ENV_AGENTS_DIR, str(tmp_path))
    monkeypatch.delenv(engines.ENV_AGENTS_URL, raising=False)
    monkeypatch.delenv(engines.ENV_AGENTS_TOKEN, raising=False)
    return tmp_path


@pytest.fixture
def bridge_env(dropin):
    (dropin / "url").write_text(BRIDGE + "/\n")
    (dropin / "token").write_text("bridge-token\n")


@pytest.fixture
def no_bridge(dropin):
    return dropin


@pytest.fixture
def http(monkeypatch):
    """The shared HTTP client's JSON calls, recorded."""
    client = MagicMock()
    client.json_post = AsyncMock(
        return_value={"choices": [{"message": {"role": "assistant", "content": " the answer "}}]}
    )
    client.json_get = AsyncMock(return_value={"agents": [], "checked_at": "2026-12-04T03:00:00Z"})
    monkeypatch.setattr(AsyncHTTPClient, "shared", classmethod(lambda cls: client))
    return client


def _bridge_error(status: int, message: str) -> aiohttp.ClientResponseError:
    err = aiohttp.ClientResponseError(MagicMock(), (), status=status, message="reason")
    err.error_body = json.dumps({"error": {"message": message, "type": "x"}})
    return err


class TestResolve:
    def test_the_gateway_is_the_default_and_needs_its_key(self, no_bridge):
        engine = engines.resolve({ui._SETTING_API_KEY: "sk-x"})
        assert (engine.kind, engine.model, engine.label, engine.problem) == (
            "gateway",
            ui._DEFAULT_MODEL,
            ui._DEFAULT_MODEL,
            None,
        )
        assert "sk-x" not in repr(engine)
        assert "API key" in engines.resolve({}).problem

    def test_the_portraits_model_replaces_only_the_gateway_model(self, bridge_env):
        values = {ui._SETTING_API_KEY: "sk-x", ui._SETTING_MODEL: "glm-5.1"}
        assert engines.resolve(values, model_override="kimi-k2").model == "kimi-k2"
        agent = engines.resolve(
            {
                engines.SETTING_ENGINE: "agent",
                engines.SETTING_AGENT: "agy",
                engines.SETTING_AGENT_MODEL: "gemini-4-neon-low",
            },
            model_override="kimi-k2",
        )
        assert (agent.kind, agent.label, agent.problem) == ("agent", "agy:gemini-4-neon-low", None)

    def test_an_agent_needs_the_bridge_and_a_choice(self, no_bridge, monkeypatch):
        values = {engines.SETTING_ENGINE: "agent", engines.SETTING_AGENT: "claude"}
        assert engines.DEFAULT_AGENTS_DIR in engines.resolve(values).problem
        monkeypatch.setenv(engines.ENV_AGENTS_URL, BRIDGE)
        monkeypatch.setenv(engines.ENV_AGENTS_TOKEN, "t")
        assert engines.resolve(values).problem is None
        # No model: the agent's default, and the label is the agent alone.
        assert engines.resolve(values).label == "claude"
        assert "No agent chosen" in engines.resolve({engines.SETTING_ENGINE: "agent"}).problem

    @pytest.mark.asyncio
    async def test_it_reads_every_setting_it_needs_in_one_query(self, no_bridge):
        conn = MagicMock()
        conn.fetch = AsyncMock(
            return_value=[
                {"key": ui._SETTING_API_KEY, "value": "sk-x"},
                {"key": ui._SETTING_MODEL, "value": "minimax-m3"},
            ]
        )
        engine = await engines.from_conn(conn)
        assert (engine.kind, engine.model) == ("gateway", "minimax-m3")
        assert set(conn.fetch.await_args.args[1]) == set(engines.setting_keys())


class TestFindingTheBridge:
    def test_the_bridge_is_found_from_the_files_it_leaves(self, dropin):
        assert (engines.agents_url(), engines.agents_token()) == (None, None)
        assert not engines.agents_configured()
        (dropin / "url").write_text("http://host.docker.internal:8791/\n")
        assert not engines.agents_configured()  # a URL alone is not enough
        (dropin / "token").write_text("  secret-token\n")
        assert (engines.agents_url(), engines.agents_token()) == (
            "http://host.docker.internal:8791",
            "secret-token",
        )
        assert engines.agents_configured()

    def test_the_environment_overrides_the_files(self, dropin, monkeypatch):
        (dropin / "url").write_text("http://host.docker.internal:8791")
        (dropin / "token").write_text("file-token")
        monkeypatch.setenv(engines.ENV_AGENTS_URL, "http://10.0.0.5:9000/")
        monkeypatch.setenv(engines.ENV_AGENTS_TOKEN, "env-token")
        assert (engines.agents_url(), engines.agents_token()) == (
            "http://10.0.0.5:9000",
            "env-token",
        )

    def test_the_default_directory_is_the_deployments_data_directory(self, monkeypatch):
        monkeypatch.delenv(engines.ENV_AGENTS_DIR, raising=False)
        assert str(engines.agents_dir()) == "var/data/agent-bridge"

    def test_an_empty_or_unreadable_file_counts_as_missing(self, dropin):
        (dropin / "url").write_text("http://host.docker.internal:8791")
        (dropin / "token").write_text("   \n")
        assert engines.agents_token() is None
        (dropin / "token").unlink()
        (dropin / "token").mkdir()  # a directory where the file should be
        assert engines.agents_token() is None


class TestCall:
    @pytest.mark.asyncio
    async def test_the_gateway_call_is_the_usage_insights_call(self, no_bridge, monkeypatch):
        seen = {}

        async def _fake(api_key, model, content, **kwargs):
            seen.update(api_key=api_key, model=model, content=content, **kwargs)
            return "done"

        monkeypatch.setattr(ui, "_call_analysis_model", _fake)
        engine = engines.resolve({ui._SETTING_API_KEY: "sk-x"})
        text = await engines.call(
            engine,
            "content",
            system_prompt="sys",
            max_tokens=10,
            timeout_sec=55,
            interactive=True,
            user_agent="ua",
        )
        assert text == "done"
        assert seen == {
            "api_key": "sk-x",
            "model": ui._DEFAULT_MODEL,
            "content": "content",
            "system_prompt": "sys",
            "max_tokens": 10,
            "timeout_sec": 55,
            "user_agent": "ua",
        }

    @pytest.mark.asyncio
    async def test_an_engine_that_cannot_run_is_refused_before_any_call(self, no_bridge, http):
        with pytest.raises(HTTPException) as exc:
            await engines.call(
                engines.resolve({}),
                "c",
                system_prompt="s",
                max_tokens=1,
                timeout_sec=1,
                interactive=True,
                user_agent="ua",
            )
        assert exc.value.status_code == 400
        http.json_post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("interactive", "timeout"),
        [
            (True, engines.AGENT_INTERACTIVE_TIMEOUT_SEC),
            (False, engines.AGENT_BACKGROUND_TIMEOUT_SEC),
        ],
    )
    async def test_an_agent_call_goes_to_the_bridge(self, bridge_env, http, interactive, timeout):
        engine = engines.resolve(
            {
                engines.SETTING_ENGINE: "agent",
                engines.SETTING_AGENT: "agy",
                engines.SETTING_AGENT_MODEL: "gemini-4-neon-low",
            }
        )
        text = await engines.call(
            engine,
            "the sample",
            system_prompt="be brief",
            max_tokens=100,
            timeout_sec=55,
            interactive=interactive,
            user_agent="hybridinference-user-portraits/1.0",
        )
        assert text == "the answer"
        url = http.json_post.await_args.args[0]
        kwargs = http.json_post.await_args.kwargs
        assert url == f"{BRIDGE}/v1/chat/completions"
        assert kwargs["json"] == {
            "model": "agy:gemini-4-neon-low",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "the sample"},
            ],
            "timeout": timeout,
        }
        assert kwargs["headers"]["Authorization"] == "Bearer bridge-token"
        # The bridge times the agent out; the HTTP call only waits a little longer.
        assert kwargs["timeout"].total == timeout + 30

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bridge_status", "status", "text"),
        [
            (409, 400, "Agent claude: claude is not signed in on the host"),
            (401, 502, "out of date"),
            (404, 400, "no such agent"),
            (429, 429, "Agent claude: out of quota"),
            (502, 502, "Agent claude: tool use detected"),
            (504, 504, "Agent claude: timed out after 100 s"),
        ],
    )
    async def test_bridge_errors_read_for_an_administrator(
        self, bridge_env, http, bridge_status, status, text
    ):
        messages = {
            409: "claude is not signed in on the host",
            429: "out of quota",
            502: "tool use detected",
            504: "timed out after 100 s",
        }
        http.json_post.side_effect = _bridge_error(bridge_status, messages.get(bridge_status, "x"))
        engine = engines.AnalysisEngine("agent", "", agent="claude")
        with pytest.raises(HTTPException) as exc:
            await engines.call_agent(
                engine, "c", system_prompt="s", timeout_sec=100, user_agent="ua"
            )
        assert exc.value.status_code == status
        assert text in exc.value.detail

    @pytest.mark.asyncio
    async def test_an_unreachable_bridge_or_an_empty_answer_is_a_bad_gateway(
        self, bridge_env, http
    ):
        engine = engines.AnalysisEngine("agent", "", agent="grok")
        http.json_post.side_effect = aiohttp.ClientConnectionError("refused")
        with pytest.raises(HTTPException) as exc:
            await engines.call_agent(engine, "c", system_prompt="s", timeout_sec=5, user_agent="u")
        assert (exc.value.status_code, BRIDGE in exc.value.detail) == (502, True)
        http.json_post.side_effect = None
        http.json_post.return_value = {"choices": [{"message": {"content": "  "}}]}
        with pytest.raises(HTTPException) as exc:
            await engines.call_agent(engine, "c", system_prompt="s", timeout_sec=5, user_agent="u")
        assert "empty" in exc.value.detail


class TestAgents:
    @pytest.mark.asyncio
    async def test_without_a_bridge_there_are_no_agents(self, no_bridge, http):
        assert await engines.list_agents() == {
            "configured": False,
            "agents": [],
            "checked_at": None,
        }
        http.json_get.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_bridge_lists_the_agents(self, bridge_env, http):
        http.json_get.return_value = {
            "agents": [{"id": "agy", "installed": True}, {"no": "id"}, "junk"],
            "checked_at": "now",
        }
        listing = await engines.list_agents(refresh=True)
        assert listing == {
            "configured": True,
            "agents": [{"id": "agy", "installed": True}],
            "checked_at": "now",
        }
        assert http.json_get.await_args.args[0] == f"{BRIDGE}/v1/agents?refresh=1"
        assert http.json_get.await_args.kwargs["headers"]["Authorization"] == "Bearer bridge-token"

    @pytest.mark.asyncio
    async def test_every_detected_agent_is_tested(self, bridge_env, http, monkeypatch):
        http.json_get.return_value = {
            "agents": [
                {
                    "id": "claude",
                    "installed": True,
                    "signed_in": True,
                    "default_model": "claude-sonnet-5-5",
                },
                {
                    "id": "agy",
                    "installed": True,
                    "signed_in": True,
                    "default_model": "gemini-4-hydrogen-high",
                },
                {
                    "id": "grok",
                    "installed": True,
                    "signed_in": False,
                    "detail": "You are not authenticated.",
                },
                {"id": "codex", "installed": False, "signed_in": False},
            ]
        }
        calls = []

        async def _call_agent(engine, content, *, system_prompt, timeout_sec, user_agent):
            calls.append((engine.label, content, timeout_sec))
            if engine.agent == "agy":
                raise HTTPException(429, "Agent agy: out of quota")
            return "OK"

        monkeypatch.setattr(engines, "call_agent", _call_agent)
        results = {
            r["agent"]: r for r in await engines.test_agents(models={"claude": "claude-haiku-5-5"})
        }
        assert sorted(calls) == [
            ("agy:gemini-4-hydrogen-high", engines.TEST_PROMPT, engines.AGENT_TEST_TIMEOUT_SEC),
            ("claude:claude-haiku-5-5", engines.TEST_PROMPT, engines.AGENT_TEST_TIMEOUT_SEC),
        ]
        assert (
            results["claude"]["ok"],
            results["claude"]["reply"],
            results["claude"]["model"],
        ) == (
            True,
            "OK",
            "claude-haiku-5-5",
        )
        assert isinstance(results["claude"]["latency_ms"], int)
        assert (results["agy"]["ok"], results["agy"]["error"]) == (False, "Agent agy: out of quota")
        assert (results["grok"]["ok"], results["grok"]["error"]) == (
            False,
            "You are not authenticated.",
        )
        assert results["codex"]["error"] == "Not installed on the host."
        assert http.json_get.await_args.args[0].endswith("?refresh=1")

    @pytest.mark.asyncio
    async def test_only_the_agents_asked_for_are_tested(self, bridge_env, http, monkeypatch):
        http.json_get.return_value = {
            "agents": [
                {"id": "claude", "installed": True, "signed_in": True},
                {"id": "agy", "installed": True, "signed_in": True},
            ]
        }
        monkeypatch.setattr(engines, "call_agent", AsyncMock(return_value="OK"))
        results = await engines.test_agents(["agy"])
        assert [r["agent"] for r in results] == ["agy"]

    @pytest.mark.asyncio
    async def test_testing_needs_a_bridge(self, no_bridge, http):
        with pytest.raises(HTTPException) as exc:
            await engines.test_agents()
        assert exc.value.status_code == 400
