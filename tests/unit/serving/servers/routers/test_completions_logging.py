"""Tests for ``CompletionsLogger``."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.experiments.context import ExperimentFork
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.routing_info import RoutingInfo
from serving.utils import context as req_ctx


@pytest.fixture
def log_store():
    store = MagicMock()
    store.log_request = AsyncMock()
    return store


@pytest.fixture
def cl_logger(log_store):
    return CompletionsLogger(log_store=log_store)


@pytest.fixture
def routing_info():
    return RoutingInfo(
        request_id="rid-1",
        model="gpt-4",
        provider="openai",
        endpoint_id="openai-prod",
        base_url="https://api.openai.com/v1",
        pricing=None,
        upstream_cost_usd=0.012,
    )


# -- schedule_log -----------------------------------------------------------


@pytest.mark.asyncio
async def test_schedule_log_forwards_log_data_to_log_store(cl_logger, log_store):
    log_data = {
        "request_id": "rid-1",
        "model_id": "gpt-4",
        "provider": "openai",
        "prompt": [{"role": "user", "content": "hi"}],
        "response": {"id": "r1"},
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        "latency_ms": 42,
        "status_code": 200,
        "params": {"stream": False},
        "metadata": {"user_id": "u1"},
        "ttft_ms": None,
        "pricing": {"prompt": "0.5", "completion": "1.5"},
        "upstream_cost_usd": 0.001,
    }

    cl_logger.schedule_log("rid-1", log_data)
    await cl_logger.stop()

    log_store.log_request.assert_awaited_once()
    _, kwargs = log_store.log_request.call_args
    assert kwargs == log_data


@pytest.mark.asyncio
async def test_schedule_log_ignores_log_store_exceptions(cl_logger, log_store):
    log_store.log_request.side_effect = RuntimeError("DB down")
    cl_logger.schedule_log("rid", {"request_id": "rid"})
    # Wait for the background worker to process the row; should not raise.
    await cl_logger.stop()
    log_store.log_request.assert_awaited_once()


def test_schedule_log_no_event_loop_drops_silently():
    """Outside a running loop the call must not raise (defensive fallback)."""
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    cl_logger = CompletionsLogger(log_store=log_store)
    # No asyncio.run wrapping; this directly invokes the sync method.
    # asyncio.create_task() raises RuntimeError without a running loop
    # — schedule_log is expected to swallow it.
    cl_logger.schedule_log("rid", {"request_id": "rid"})
    log_store.log_request.assert_not_called()


def test_schedule_log_noop_when_log_store_is_none():
    cl_logger = CompletionsLogger(log_store=None)
    cl_logger.schedule_log("rid", {"request_id": "rid"})
    # Nothing to assert beyond "did not raise".


# -- rows of a request an experiment sampled (serving/experiments/) ------------

FORK = ExperimentFork(experiment_id="e1", experiment_version=3, shadow_request_id="shd_1")
TAG = {"id": "e1", "version": 3, "shadow_request_id": "shd_1"}


def _sampled() -> None:
    """Mark the current request as one an experiment sampled, as the copy point does."""
    req_ctx.update({req_ctx.EXPERIMENT_FORK: FORK})


@pytest.mark.asyncio
async def test_a_sampled_requests_row_is_tagged_and_seen_before_it_is_queued(cl_logger, log_store):
    seen: list[tuple[ExperimentFork, str, dict, int]] = []
    cl_logger.set_log_observer(
        lambda fork, request_id, data: seen.append(
            (fork, request_id, data, log_store.log_request.await_count)
        )
    )
    _sampled()
    log_data = {"request_id": "rid-1", "status_code": 200, "metadata": {"endpoint_id": "a:1"}}
    cl_logger.schedule_log("rid-1", log_data)
    await cl_logger.stop()

    # Handed the sample's mark and the tagged payload, before its row was written.
    [(fork, request_id, data, written_before)] = seen
    assert (fork, request_id, written_before) == (FORK, "rid-1", 0)
    assert data["metadata"] == {"endpoint_id": "a:1", "experiment": TAG}
    # The row names the sample too, and the handler's payload is left as built.
    log_store.log_request.assert_awaited_once()
    assert log_store.log_request.await_args.kwargs["metadata"]["experiment"] == TAG
    assert log_data["metadata"] == {"endpoint_id": "a:1"}


@pytest.mark.asyncio
async def test_a_request_no_experiment_sampled_is_neither_tagged_nor_observed(cl_logger, log_store):
    seen: list[str] = []
    cl_logger.set_log_observer(lambda fork, request_id, data: seen.append(request_id))
    cl_logger.schedule_log("rid-1", {"request_id": "rid-1", "metadata": {"endpoint_id": "a:1"}})
    await cl_logger.stop()
    assert seen == []
    assert log_store.log_request.await_args.kwargs["metadata"] == {"endpoint_id": "a:1"}


@pytest.mark.asyncio
async def test_an_observer_that_fails_never_keeps_a_row_from_being_written(cl_logger, log_store):
    def _broken(fork, request_id, data):
        raise RuntimeError("observer broke")

    cl_logger.set_log_observer(_broken)
    _sampled()
    cl_logger.schedule_log("rid-1", {"request_id": "rid-1"})
    await cl_logger.stop()
    log_store.log_request.assert_awaited_once()
    assert log_store.log_request.await_args.kwargs["metadata"] == {"experiment": TAG}


@pytest.mark.asyncio
async def test_the_observer_sees_rows_even_without_a_log_store():
    seen: list[str] = []
    cl_logger = CompletionsLogger(log_store=None)
    cl_logger.set_log_observer(lambda fork, request_id, data: seen.append(request_id))
    _sampled()
    cl_logger.schedule_log("rid-1", {"request_id": "rid-1"})
    cl_logger.set_log_observer(None)
    cl_logger.schedule_log("rid-2", {"request_id": "rid-2"})
    assert seen == ["rid-1"]


# -- record_routing_observation --------------------------------------------


def test_record_routing_observation_with_routing_info(cl_logger, routing_info):
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing_info,
        request_id="rid-1",
        ttft_ms=42.0,
        total_latency_ms=120.0,
        prompt_tokens=10,
        completion_tokens=5,
        success=True,
    )
    active_router.record_observation.assert_called_once()
    obs = active_router.record_observation.call_args[0][0]
    assert obs.model_id == "gpt-4"
    assert obs.endpoint_id == "openai-prod"  # from routing.endpoint_id
    assert obs.ttft_ms == 42.0
    assert obs.total_latency_ms == 120.0
    assert obs.prompt_tokens == 10
    assert obs.completion_tokens == 5
    assert obs.token_count == 15
    assert obs.success is True
    assert obs.request_id == "rid-1"
    assert obs.terminal is True


def test_record_routing_observation_records_failed_attempts_before_final_success(
    cl_logger,
):
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        endpoint_id="openai-prod",
        extra={
            "failed_attempts": [
                {
                    "provider": "anthropic",
                    "endpoint_id": "anthropic-prod",
                    "error_type": "RateLimitError",
                    "error": "429",
                }
            ]
        },
    )
    active_router = MagicMock()

    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing,
        request_id="rid",
        ttft_ms=42.0,
        total_latency_ms=120.0,
        prompt_tokens=10,
        completion_tokens=5,
        success=True,
    )

    assert active_router.record_observation.call_count == 2
    failed_obs = active_router.record_observation.call_args_list[0][0][0]
    final_obs = active_router.record_observation.call_args_list[1][0][0]
    assert failed_obs.endpoint_id == "anthropic-prod"
    assert failed_obs.success is False
    assert failed_obs.prompt_tokens == 10
    assert failed_obs.completion_tokens == 0
    assert failed_obs.request_id == "rid"
    assert failed_obs.terminal is False
    assert final_obs.endpoint_id == "openai-prod"
    assert final_obs.success is True
    assert final_obs.request_id == "rid"
    assert final_obs.terminal is True


def test_record_routing_observation_falls_back_to_base_url(cl_logger):
    """When endpoint_id is missing, observation key falls back to base_url."""
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        endpoint_id=None,
        base_url="https://api.openai.com/v1",
    )
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=10.0,
        prompt_tokens=0,
        completion_tokens=0,
        success=True,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.endpoint_id == "https://api.openai.com/v1"


def test_record_routing_observation_falls_back_to_provider(cl_logger):
    """When endpoint_id and base_url are both missing, fall back to provider."""
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
    )
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=0,
        completion_tokens=0,
        success=False,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.endpoint_id == "openai"


def test_record_routing_observation_unknown_when_routing_none(cl_logger):
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        None,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=0,
        completion_tokens=0,
        success=False,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.endpoint_id == "unknown"


def test_record_routing_observation_accepts_legacy_dict(cl_logger):
    """Backwards-compat: exception._routing is still a raw dict."""
    legacy = {
        "provider": "anthropic",
        "endpoint_id": "anthropic-prod",
        "base_url": "https://api.anthropic.com/v1",
        "routewise": {
            "selected_provider_type": "B",
            "quota_committed": 1.5,
            "sc_committed": True,
            "hedged": True,
            "backup_won": False,
            "lp_status": "ok",
        },
    }
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "claude-sonnet",
        legacy,
        request_id="rid",
        ttft_ms=200.0,
        total_latency_ms=500.0,
        prompt_tokens=20,
        completion_tokens=15,
        success=True,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.endpoint_id == "anthropic-prod"
    assert obs.strategy_metadata == {
        "routewise": {
            "selected_provider_type": "B",
            "quota_committed": 1.5,
            "sc_committed": True,
            "hedged": True,
            "backup_won": False,
            "lp_status": "ok",
        }
    }


def test_record_routing_observation_records_legacy_failed_attempts(cl_logger):
    legacy = {
        "provider": "openai",
        "endpoint_id": "openai-prod",
        "failed_attempts": [
            {
                "provider": "anthropic",
                "endpoint_id": "anthropic-prod",
                "error_type": "TimeoutError",
                "error": "timeout",
            },
            {
                "provider": "anthropic",
                "endpoint_id": "anthropic-prod",
                "error_type": "TimeoutError",
                "error": "timeout",
            },
        ],
    }
    active_router = MagicMock()

    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        legacy,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=200.0,
        prompt_tokens=20,
        completion_tokens=10,
        success=True,
    )

    # Duplicate failed attempts can surface when streaming routing chunks are
    # merged; they should only feed RouteWise once.
    assert active_router.record_observation.call_count == 2
    failed_obs = active_router.record_observation.call_args_list[0][0][0]
    assert failed_obs.endpoint_id == "anthropic-prod"
    assert failed_obs.success is False
    final_obs = active_router.record_observation.call_args_list[1][0][0]
    assert final_obs.endpoint_id == "openai-prod"
    assert final_obs.success is True


def test_a_terminal_failure_reports_its_final_attempt_once(cl_logger):
    """The router lists the final attempt in ``failed_attempts`` and as the endpoint.

    Reported as a failed attempt and again as the terminal failure, it gave
    RouteWise two error samples -- two 60 s penalties -- for one dispatch.
    """
    exc_routing = {
        "provider": "zai",
        "endpoint_id": "m:a",
        "failed_attempts": [
            {"provider": "zai", "endpoint_id": "m:b", "error_type": "TimeoutError", "error": "t"},
            {"provider": "zai", "endpoint_id": "m:a", "error_type": "HTTPError", "error": "502"},
        ],
    }
    active_router = MagicMock()

    cl_logger.record_routing_observation(
        active_router,
        "m",
        exc_routing,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=20,
        completion_tokens=0,
        success=False,
    )

    observed = [
        (call.args[0].endpoint_id, call.args[0].success, call.args[0].terminal)
        for call in active_router.record_observation.call_args_list
    ]
    assert observed == [("m:b", False, False), ("m:a", False, True)]


def test_record_routing_observation_no_strategy_metadata(cl_logger):
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        endpoint_id="openai-prod",
        strategy_metadata=None,
    )
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=0,
        completion_tokens=0,
        success=True,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.strategy_metadata == {}


def test_record_routing_observation_accepts_typed_strategy_metadata(cl_logger):
    routing = RoutingInfo(
        request_id="rid",
        model="gpt-4",
        provider="openai",
        endpoint_id="openai-prod",
        strategy_metadata={"routewise": {"selected_provider_type": "on_demand"}, "other": {"x": 1}},
    )
    active_router = MagicMock()
    cl_logger.record_routing_observation(
        active_router,
        "gpt-4",
        routing,
        request_id="rid",
        ttft_ms=10.0,
        total_latency_ms=20.0,
        prompt_tokens=3,
        completion_tokens=4,
        success=True,
    )
    obs = active_router.record_observation.call_args[0][0]
    assert obs.strategy_metadata == {
        "routewise": {"selected_provider_type": "on_demand"},
        "other": {"x": 1},
    }
    assert obs.token_count == 7


def test_routing_observation_accepts_explicit_strategy_metadata():
    from routing.routers import RoutingObservation

    strategy_metadata = {
        "routewise": {
            "selected_provider_type": "on_demand",
            "quota_committed": 1.5,
            "sc_committed": True,
            "hedged": True,
            "backup_won": False,
            "lp_status": "optimal",
        }
    }
    obs = RoutingObservation(
        model_id="gpt-4",
        endpoint_id="openai-prod",
        ttft_ms=None,
        total_latency_ms=1.0,
        token_count=3,
        success=True,
        prompt_tokens=1,
        completion_tokens=2,
        strategy_metadata=strategy_metadata,
    )

    assert obs.strategy_metadata is strategy_metadata


def test_routing_observation_is_keyword_only():
    from routing.routers import RoutingObservation

    with pytest.raises(TypeError, match="positional"):
        RoutingObservation(
            "gpt-4",
            "openai-prod",
            None,
            1.0,
            3,
            True,
        )


def test_routing_observation_rejects_routewise_specific_kwargs():
    from routing.routers import RoutingObservation

    with pytest.raises(TypeError, match="unexpected keyword argument 'quota_committed'"):
        RoutingObservation(
            model_id="gpt-4",
            endpoint_id="openai-prod",
            ttft_ms=None,
            total_latency_ms=1.0,
            token_count=3,
            success=True,
            quota_committed=0.0,
        )


def test_routing_observation_metadata_defaults_are_independent():
    from routing.routers import RoutingObservation

    first = RoutingObservation(
        model_id="gpt-4",
        endpoint_id="openai-prod",
        ttft_ms=None,
        total_latency_ms=1.0,
        token_count=3,
        success=True,
    )
    second = RoutingObservation(
        model_id="gpt-4",
        endpoint_id="openai-prod",
        ttft_ms=None,
        total_latency_ms=1.0,
        token_count=3,
        success=True,
    )
    first.strategy_metadata["routewise"] = {"quota_committed": 1.5}

    assert second.strategy_metadata == {}


# -- build_db_params -------------------------------------------------------


def test_build_db_params_passthrough_when_max_tokens_set(cl_logger):
    params = {"max_tokens": 1234, "temperature": 0.7}
    out = cl_logger.build_db_params(
        params,
        provider="openai",
        base_url=None,
        get_adapter_config_for_provider=MagicMock(),
    )
    assert out == params
    assert out is not params  # defensive copy


def test_build_db_params_fills_default_max_tokens(cl_logger):
    params = {"temperature": 0.7}

    class _Cfg:
        max_output_length = 4096

    def _get(_provider, _base_url):
        return _Cfg()

    out = cl_logger.build_db_params(
        params,
        provider="openai",
        base_url=None,
        get_adapter_config_for_provider=_get,
    )
    assert out["max_tokens"] == 4096
    assert out["temperature"] == 0.7


def test_build_db_params_unknown_provider_no_max_tokens(cl_logger):
    """Unregistered provider returns None config; max_tokens stays absent."""
    params = {"temperature": 0.7}

    def _get(_provider, _base_url):
        return None

    out = cl_logger.build_db_params(
        params,
        provider="router",
        base_url=None,
        get_adapter_config_for_provider=_get,
    )
    assert "max_tokens" not in out or out["max_tokens"] is None
    assert out["temperature"] == 0.7
