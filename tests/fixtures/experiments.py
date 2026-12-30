"""Experiments, routes, adapters and gateways for the experiments data-plane tests.

Shared by the tests of ``serving.experiments`` and of its wiring into the
request path, which build the same experiments, fake routes and test apps.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from routing.routers import FixedRouter
from serving.adapters.base import BaseAdapter, ModelConfig, UsageInfo
from serving.config.experiments import (
    EXPERIMENTS_ENABLED_KEY,
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
    ExperimentRecord,
    PromptEdit,
    PromptVariant,
)
from serving.experiments.runner import ExperimentRunner
from serving.experiments.shadow import LiveServices
from serving.servers.deps import AppServices
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import anthropic_messages, compat, completions, responses
from serving.servers.routers.completions_cost import PricingLookup
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.storage.experiment_store import DailySpend, ExperimentResult, answer_hash
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping

#: The instant the tests run at.
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
#: The model users call, whose requests the experiments copy.
MODEL = "chat-a"
EXPERIMENT_ID = "candidate-check"
#: The endpoint of ``chat-a``'s weight-0 route in a :func:`gateway`.
CANDIDATE = f"{MODEL}:candidate"


def offer_experiments(monkeypatch: Any, on: bool | None = True) -> None:
    """Set the deployment's ``features.experiments`` to *on*; None leaves the key out.

    Experiments are opt-in, so a test of the runner, the copy point or their
    routes turns them on first, as a deployment does in ``SITE_CONFIGURATION``.
    The parsed site configuration is cached, so the cache is cleared here; the
    shared ``_reset_settings_cache`` fixture clears it again after each test.
    """
    from serving.config.distribution import get_distribution_config

    features: dict[str, Any] = {} if on is None else {"experiments": on}
    monkeypatch.setenv(
        "SITE_CONFIGURATION",
        json.dumps(
            {"schema_version": 1, "distribution": {"id": "experiments"}, "features": features}
        ),
    )
    get_distribution_config.cache_clear()


def engine_variant(
    mode: str = "route", model: str = MODEL, route_id: str | None = "candidate"
) -> EngineVariant:
    """An engine variant sending the shadow to *model*'s route *route_id*, or its router."""
    return EngineVariant(EngineTarget(mode=mode, model=model, route_id=route_id))


def prompt_variant(
    *,
    system: str | None = None,
    user: str | None = None,
    at: str = "end",
    route_id: str | None = CANDIDATE,
) -> PromptVariant:
    """A prompt variant adding *system* and *user* at *at*, its shadows sent to ``chat-a``'s *route_id*."""
    return PromptVariant(
        EngineTarget(mode="route", model=MODEL, route_id=route_id),
        system=None if system is None else PromptEdit(at=at, text=system),
        user=None if user is None else PromptEdit(at=at, text=user),
    )


def experiment(**changes: Any) -> Experiment:
    """A running experiment shadowing all of ``chat-a`` on its weight-0 route ``candidate``.

    Unless *changes* name its filters, it takes every API its variant serves,
    as the Admin API saves an experiment whose filters name no surfaces.
    """
    variant = changes.get("variant") or engine_variant()
    base = Experiment(
        experiment_id=EXPERIMENT_ID,
        name="Candidate check",
        source_model=MODEL,
        variant=variant,
        filters=ExperimentFilters(surfaces=variant.surfaces()),
        rate=1.0,
        salt="salt-1",
        expires_at=NOW + timedelta(days=7),
        state="running",
        caps=ExperimentCaps(max_in_flight=4, daily_budget_usd=10.0, daily_requests=None),
        created_at=NOW,
        created_by="admin-1",
        updated_at=NOW,
        updated_by="admin-1",
    )
    return dataclasses.replace(base, **changes)


def running_experiment(**changes: Any) -> Experiment:
    """:func:`experiment`, expiring a week from the real now, as the runner reads time."""
    changes.setdefault("expires_at", datetime.now(UTC) + timedelta(days=7))
    return experiment(**changes)


def with_timeout(value: Experiment, seconds: float) -> Experiment:
    """*value* with a shadow timeout below what a saved experiment may set (1 s)."""
    object.__setattr__(value.caps, "timeout_s", seconds)
    return value


def fake_config(**overrides: Any) -> SimpleNamespace:
    """An adapter configuration with the fields the experiments code reads."""
    values: dict[str, Any] = {
        "base_url": "https://candidate.example.test/v1",
        "deployment_type": "auto",
        "api_key": "sk-candidate",
        "api_keys": None,
        "supports_tools": True,
        "supports_structured_output": True,
        "input_modalities": ["text"],
        "context_length": 32_768,
        "pricing": {"input": "1.0", "output": "2.0"},
        "admission": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def fake_adapter(**config: Any) -> SimpleNamespace:
    """An adapter with :func:`fake_config` as its configuration."""
    return SimpleNamespace(config=fake_config(**config), reports_leg_outcomes=False)


# -- the runner's collaborators -------------------------------------------------


class FakeSettings:
    """Runtime settings as last loaded: experiments on unless told otherwise."""

    def __init__(self, **values: Any) -> None:
        self.values: dict[str, Any] = {EXPERIMENTS_ENABLED_KEY: True, **values}

    def get_cached(self, key: str) -> tuple[bool, Any]:
        return key in self.values, self.values.get(key)

    async def get_bool(self, key: str) -> bool:
        return bool(self.values.get(key, False))


class FakeResolver:
    """The stored experiments, as the runner reads them."""

    def __init__(self, *experiments: Experiment, ready: bool = True) -> None:
        self.experiments = {value.experiment_id: value for value in experiments}
        self.is_ready = ready

    def ready(self) -> bool:
        return self.is_ready

    def experiments_for_model(self, model_id: str, *, now: datetime) -> tuple[Experiment, ...]:
        if not self.is_ready:
            return ()
        return tuple(
            value
            for _, value in sorted(self.experiments.items())
            if value.source_model == model_id
            and value.state == "running"
            and value.expires_at > now
        )

    def get_record(self, experiment_id: str) -> ExperimentRecord | None:
        value = self.experiments.get(experiment_id)
        return None if value is None else ExperimentRecord(experiment=value)

    def list_records(self) -> dict[str, ExperimentRecord]:
        return {key: ExperimentRecord(experiment=value) for key, value in self.experiments.items()}


class FakeResultStore:
    """The results table: rows written in order, the day's spend as set."""

    def __init__(self, *, persist_text: bool = False) -> None:
        self.persist_text = persist_text
        self.rows: list[ExperimentResult] = []
        self.spend: dict[str, DailySpend] = {}
        self._key = b"k" * 32

    def keeps_text(self, sample: ExperimentResult) -> bool:
        return self.persist_text and sample.store_text and sample.decline_reason is None

    def digest(self, text: str | None) -> tuple[int | None, int | None]:
        if text is None:
            return None, None
        return len(text), answer_hash(text, self._key)

    async def record(self, sample: ExperimentResult) -> bool:
        self.rows.append(sample)
        return True

    async def spend_today(
        self, epochs: Mapping[str, datetime], *, now: datetime | None = None
    ) -> dict[str, DailySpend]:
        return {key: spend for key, spend in self.spend.items() if key in epochs}

    def merged(self) -> dict[str, ExperimentResult]:
        """Each sample's row as the upserts leave it: later writes fill in what is empty."""
        merged: dict[str, ExperimentResult] = {}
        for row in self.rows:
            seen = merged.get(row.shadow_request_id)
            if seen is None:
                merged[row.shadow_request_id] = row
                continue
            merged[row.shadow_request_id] = dataclasses.replace(
                seen,
                primary=row.primary or seen.primary,
                primary_request_id=row.primary_request_id or seen.primary_request_id,
                shadow=row.shadow or seen.shadow,
            )
        return merged


PRICING = {"prompt": "1.0", "completion": "2.0"}


def reply(text: str = "B answer", *, prompt_tokens: int = 10, completion_tokens: int = 5) -> dict:
    """An OpenAI chat reply as an adapter returns it."""
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


def frames(*pieces: str, usage: dict | None = None) -> list[dict[str, Any] | str]:
    """A streamed reply as an adapter yields it: structured chunks, usage last, then [DONE]."""
    out: list[dict[str, Any] | str] = [
        {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
        for piece in pieces
    ]
    out.append(
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": len(pieces)},
        }
    )
    out.append("data: [DONE]\n\n")
    return out


class FakeUpstream:
    """An adapter whose calls are recorded with the request context they ran in."""

    def __init__(
        self,
        endpoint_id: str,
        *,
        route_id: str | None = None,
        answer: Any = None,
        stream_frames: list[str] | None = None,
        error: BaseException | None = None,
        gate: asyncio.Event | None = None,
        **config: Any,
    ) -> None:
        config.setdefault("pricing", dict(PRICING))
        self.config = fake_config(
            endpoint_id=endpoint_id,
            provider=endpoint_id.split(":")[0],
            route_metadata={"route_id": route_id} if route_id else None,
            **config,
        )
        self.reports_leg_outcomes = False
        self.answer = answer if answer is not None else reply()
        self.stream_frames = stream_frames if stream_frames is not None else frames("B ", "answer")
        self.error = error
        self.gate = gate
        self.calls: list[dict[str, Any]] = []
        self.closed = 0

    def _record(self, messages: Any, params: dict[str, Any], *, stream: bool) -> None:
        self.calls.append(
            {
                "messages": messages,
                "params": params,
                "stream": stream,
                "context": dict(req_ctx.get()),
            }
        )

    async def chat_completion(self, messages: Any, **params: Any) -> dict[str, Any]:
        self._record(messages, params, stream=False)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return json.loads(json.dumps(self.answer))

    async def stream_chat_completion(self, messages: Any, **params: Any) -> AsyncIterator[str]:
        self._record(messages, params, stream=True)
        try:
            for frame in self.stream_frames:
                if self.gate is not None:
                    await self.gate.wait()
                yield frame
            if self.error is not None:
                raise self.error
        finally:
            self.closed += 1


class FakeRouteTable:
    """The shared router as the inventory reads it: each model's routes and weights."""

    def __init__(
        self,
        table: Mapping[str, list[tuple[Any, float]]],
        *,
        roles: Mapping[str, str] | None = None,
    ) -> None:
        self.table = {model: list(routes) for model, routes in table.items()}
        self.roles = dict(roles or {})
        self.exclusions: dict[str, str] = {}
        self.endpoint_health_registry = None

    def iter_effective_routes(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(canonical_model_id=model, adapters=list(routes))
            for model, routes in self.table.items()
        ]

    @property
    def routes(self) -> dict[str, SimpleNamespace]:
        return {
            model: SimpleNamespace(
                required_role=self.roles.get(model, "free"),
                admin_only=False,
                adapters=list(routes),
            )
            for model, routes in self.table.items()
        }

    def route_admin_exclusion(self, model_id: str, adapter: Any) -> str | None:
        return self.exclusions.get(adapter.config.endpoint_id)


# -- a gateway with real routes, a real runner and the real request path ----------


class Upstream(BaseAdapter):
    """A real adapter that answers with its own text, or waits first, or fails.

    Each call is recorded with its parameters, messages and the request
    context it ran in. A whole reply reports *usage* (prompt and completion
    tokens) when given.
    """

    def __init__(
        self,
        config: ModelConfig,
        *,
        text: str,
        gate: asyncio.Event | None = None,
        error: BaseException | None = None,
        usage: tuple[int, int] | None = None,
    ) -> None:
        super().__init__(config)
        self.text = text
        self.gate = gate
        self.error = error
        self.usage = usage
        self.calls: list[dict[str, Any]] = []

    async def _wait(self, messages: list[dict[str, Any]], params: dict[str, Any]) -> None:
        self.calls.append({**params, "messages": messages, "context": dict(req_ctx.get())})
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error

    async def chat_completion(self, messages: list[dict[str, Any]], **params) -> dict[str, Any]:
        await self._wait(messages, params)
        usage = None
        if self.usage is not None:
            prompt, completion = self.usage
            usage = UsageInfo(
                prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
            )
        return self.format_response(content=self.text, model=self.config.id, usage=usage)

    async def stream_chat_completion(
        self, messages: list[dict[str, Any]], **params
    ) -> AsyncGenerator[str, None]:
        await self._wait(messages, params)
        yield self.format_stream_chunk(self.text, self.config.id)
        yield self.format_stream_chunk("", self.config.id, finish_reason="stop")
        yield "data: [DONE]\n\n"


def model_config(location: str, *, model: str = MODEL, **overrides: Any) -> ModelConfig:
    """The configuration of *model*'s route at *location*, its endpoint ``{model}:{location}``."""
    values: dict[str, Any] = {
        "id": model,
        "name": model,
        "provider": f"provider-{location}",
        "base_url": f"https://{location}.example.test/v1",
        "api_key": f"sk-{location}",
        "endpoint_id": f"{model}:{location}",
        "context_length": 8192,
        "max_output_length": 4096,
        "supported_params": ["temperature", "max_tokens"],
        "pricing": {"prompt": "1.0", "completion": "2.0"},
    }
    values.update(overrides)
    return ModelConfig(**values)


class RecordingLogStore:
    """The request log store: every row it is asked to write, in order."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def log_request(self, **row: Any) -> None:
        self.rows.append(row)


class FakeResponseStore:
    """The Responses store: stored conversations by id and owner, and every save asked of it."""

    persist_enabled = True

    def __init__(self, conversations: Mapping[tuple[str, str], Any] | None = None) -> None:
        self.conversations = dict(conversations or {})
        self.reads: list[tuple[str, str]] = []
        self.saves: list[dict[str, Any]] = []

    async def get_conversation(self, response_id: str, *, user_id: str) -> Any:
        self.reads.append((response_id, user_id))
        return self.conversations.get((response_id, user_id))

    async def save(self, **fields: Any) -> None:
        self.saves.append(fields)


#: A caller with a key of their own, as ``verify_api_key`` resolves one.
CALLER: dict[str, Any] = {
    "user_id": "u-1",
    "role": "pro",
    "authenticated": True,
    "auth_key_hash": "hash-of-users-key",
    "api_key_id": "key-1",
    "user_name": "Ada",
}


@dataclass
class Gateway:
    """A test app serving ``chat-a`` from ``prod``, with a running experiments runner.

    It serves every covered API: chat, both completions routes, Responses and Messages.
    """

    app: FastAPI
    runner: ExperimentRunner
    store: FakeResultStore
    router: FixedRouter
    prod: Upstream
    log_store: RecordingLogStore
    services: AppServices
    loggers: list[CompletionsLogger] = field(default_factory=list)

    async def post(
        self,
        path: str = "/v1/chat/completions",
        *,
        body: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ):
        """POST to *path*: *content* as sent, else *json_body*, else *body* merged into a chat request."""
        transport = ASGITransport(app=self.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            if content is not None:
                request = client.post(
                    path,
                    content=content,
                    headers={"content-type": "application/json", **(headers or {})},
                )
            else:
                if json_body is None:
                    json_body = {"model": MODEL, "messages": [{"role": "user", "content": "Hi"}]}
                    json_body.update(body or {})
                request = client.post(path, json=json_body, headers=headers or {})
            return await asyncio.wait_for(request, timeout)

    async def logged(self, count: int = 1, *, timeout: float = 2.0) -> list[dict[str, Any]]:
        """The ``api_logs`` rows written, once *count* of them are."""
        await until(lambda: len(self.log_store.rows) >= count, seconds=timeout)
        return list(self.log_store.rows)

    async def shadows_end(self, *, within: float = 5.0) -> None:
        """Wait for the shadows in flight to end; one still running after *within* seconds fails."""
        running = self.runner.running
        if running:
            _done, pending = await asyncio.wait(running, timeout=within)
            assert not pending, "a shadow never ended"

    async def close(self, *, grace_s: float = 2.0) -> None:
        """Stop the runner, writing every row, then the request logger."""
        await self.runner.stop(grace_s=grace_s)
        for logger in self.loggers:
            await logger.stop(timeout=1.0)


async def gateway(
    candidate: BaseAdapter | None = None,
    *,
    experiments: tuple[Experiment, ...] | None = None,
    settings: FakeSettings | None = None,
    prod: Upstream | None = None,
    extra_routes: Mapping[str, list[tuple[BaseAdapter, float]]] | None = None,
    response_store: Any = None,
    user_ctx: Mapping[str, Any] | None = None,
    store: FakeResultStore | None = None,
    router: FixedRouter | None = None,
    roles: Mapping[str, str] | None = None,
) -> Gateway:
    """A gateway whose ``chat-a`` is served by ``prod``, with *candidate* at weight 0.

    The runner is started with a fresh route inventory, and the request logger
    hands it every row of a sampled request, as bootstrap wires them.

    Args:
        candidate: ``chat-a``'s weight-0 route (endpoint :data:`CANDIDATE`);
            none when None.
        experiments: The running experiments; by default one sending every
            request's shadow to the candidate.
        settings: The runtime settings; experiments on by default.
        prod: ``chat-a``'s users' route; one answering "A answer" by default.
        extra_routes: Other models' routes.
        response_store: The Responses store, if any.
        user_ctx: The caller every request authenticates as; the anonymous
            caller of a deployment without user auth when None.
        store: The results table; a fresh one by default.
        router: The shared router to register the routes in; a fresh
            ``FixedRouter`` by default.
        roles: The role each of *extra_routes*' models requires; ``free`` by default.
    """
    from serving.servers.auth import verify_api_key

    prod = prod or Upstream(model_config("prod"), text="A answer")
    routes: list[tuple[BaseAdapter, float]] = [(prod, 1.0)]
    if candidate is not None:
        routes.append((candidate, 0.0))
    router = router if router is not None else FixedRouter()
    router.register_route(MODEL, routes)
    for model, model_routes in (extra_routes or {}).items():
        router.register_route(
            model, list(model_routes), required_role=(roles or {}).get(model, "free")
        )
    if experiments is None:
        experiments = (running_experiment(variant=engine_variant(route_id=CANDIDATE)),)
    store = store or FakeResultStore()
    settings = settings or FakeSettings()
    log_store = RecordingLogStore()
    services = AppServices(router=router, log_store=log_store)
    services.runtime_settings = settings
    services.responses_store = response_store
    services.completions_logger = CompletionsLogger(log_store=log_store)
    runner = ExperimentRunner(
        resolver=FakeResolver(*experiments),
        store=store,
        runtime_settings=settings,
        live=LiveServices(
            router=router,
            visibility=None,
            pricing_lookup=PricingLookup(router=router),
            runtime_settings=settings,
            response_store=response_store,
        ),
    )
    await runner.start()
    await runner.refresh_inventory()
    services.experiment_runner = runner
    services.completions_logger.set_log_observer(runner.observe_log)
    app = FastAPI(title="Experiments test app")
    app.state.services = services  # type: ignore[attr-defined]
    install_error_handlers(app)
    app.include_router(completions.router)
    app.include_router(compat.router)
    app.include_router(responses.router)
    app.include_router(anthropic_messages.router)
    if user_ctx is not None:
        caller = dict(user_ctx)
        app.dependency_overrides[verify_api_key] = lambda: caller
    return Gateway(
        app=app,
        runner=runner,
        store=store,
        router=router,
        prod=prod,
        log_store=log_store,
        services=services,
        loggers=[services.completions_logger],
    )


async def until(predicate: Callable[[], bool], *, seconds: float = 5.0) -> None:
    """Let real time pass, in small steps, until *predicate* holds."""
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("the condition never held")
        await asyncio.sleep(0.005)
