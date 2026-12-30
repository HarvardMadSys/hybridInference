"""Tests for ``CompletionsLogger``."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.experiments.context import ExperimentFork
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.utils import context as req_ctx


@pytest.fixture
def log_store():
    store = MagicMock()
    store.log_request = AsyncMock()
    return store


@pytest.fixture
def cl_logger(log_store):
    return CompletionsLogger(log_store=log_store)


# -- schedule_log -----------------------------------------------------------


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

    # Nothing to assert beyond "did not raise".


# -- rows of a request an experiment sampled (serving/experiments/) ------------

FORK = ExperimentFork(experiment_id="e1", experiment_version=3, shadow_request_id="shd_1")
TAG = {"id": "e1", "version": 3, "shadow_request_id": "shd_1"}


def _sampled() -> None:
    """Mark the current request as one an experiment sampled, as the copy point does."""
    req_ctx.update({req_ctx.EXPERIMENT_FORK: FORK})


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


def test_routing_info_forwards_strategy_metadata_failed_attempts_and_cache_evidence(cl_logger):
    from serving.servers.routers.routing_info import RoutingInfo

    routing = RoutingInfo(
        request_id="rid-info",
        model="m",
        provider="openrouter",
        endpoint_id="m:winner",
        strategy_metadata={"routewise": {"quota_committed": 1.0, "attempt_ttft_ms": 85.0}},
        extra={
            "failed_attempts": [
                {
                    "provider": "zai",
                    "endpoint_id": "m:primary",
                    "error_type": "TimeoutError",
                    "error": "timed out",
                    "status_code": 504,
                    "uncharged": True,
                }
            ]
        },
    )
    active_router = MagicMock()

    cl_logger.record_routing_observation(
        active_router,
        "m",
        routing,
        request_id="rid-info",
        ttft_ms=85.0,
        total_latency_ms=210.0,
        prompt_tokens=60,
        completion_tokens=15,
        success=True,
        cached_tokens=0,
    )

    failed_call, winner_call = active_router.record_observation.call_args_list
    failed_obs = failed_call.args[0]
    winner_obs = winner_call.args[0]
    assert (
        failed_obs.endpoint_id,
        failed_obs.terminal,
        failed_obs.status_code,
        failed_obs.uncharged,
    ) == ("m:primary", False, 504, True)
    assert (
        winner_obs.endpoint_id,
        winner_obs.terminal,
        winner_obs.cached_tokens,
        winner_obs.strategy_metadata,
    ) == (
        "m:winner",
        True,
        0,
        {"routewise": {"quota_committed": 1.0, "attempt_ttft_ms": 85.0}},
    )


def test_a_failure_that_names_no_route_is_one_observation_of_an_unknown_endpoint(cl_logger):
    active_router = MagicMock()

    cl_logger.record_routing_observation(
        active_router,
        "m",
        None,
        request_id="rid",
        ttft_ms=None,
        total_latency_ms=0.0,
        prompt_tokens=20,
        completion_tokens=0,
        success=False,
    )

    (call,) = active_router.record_observation.call_args_list
    assert (call.args[0].endpoint_id, call.args[0].success) == ("unknown", False)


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


# -- build_db_params -------------------------------------------------------
