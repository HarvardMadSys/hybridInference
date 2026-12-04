"""Mirror tests, routes and adapters for the traffic-mirroring data-plane tests.

Shared by the tests of ``serving.mirroring`` and of its wiring into the
request path, which build the same tests and fake routes.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from serving.config.traffic_mirrors import (
    MIRRORING_ENABLED_KEY,
    MirrorCaps,
    MirrorTarget,
    TrafficMirrorRecord,
    TrafficMirrorTest,
)
from serving.storage.traffic_mirror_store import DailySpend, MirrorSample, answer_hash
from serving.utils import context as req_ctx

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncIterator, Mapping

#: The instant the tests run at.
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def mirror_test(**changes: Any) -> TrafficMirrorTest:
    """A running test copying all of ``chat-a`` to its weight-0 route ``candidate``."""
    base = TrafficMirrorTest(
        test_id="candidate-check",
        name="Candidate check",
        source_model="chat-a",
        target=MirrorTarget(mode="route", model="chat-a", route_id="candidate"),
        rate=1.0,
        salt="salt-1",
        expires_at=NOW + timedelta(days=7),
        state="running",
        caps=MirrorCaps(max_in_flight=4, daily_budget_usd=10.0, daily_requests=None),
        created_at=NOW,
        created_by="admin-1",
        updated_at=NOW,
        updated_by="admin-1",
    )
    return dataclasses.replace(base, **changes)


def fake_config(**overrides: Any) -> SimpleNamespace:
    """An adapter configuration with the fields the mirroring code reads."""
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


def running_test(**changes: Any) -> TrafficMirrorTest:
    """:func:`mirror_test`, expiring a week from the real now, as the runner reads time."""
    changes.setdefault("expires_at", datetime.now(UTC) + timedelta(days=7))
    return mirror_test(**changes)


class FakeSettings:
    """Runtime settings as last loaded: mirroring on unless told otherwise."""

    def __init__(self, **values: Any) -> None:
        self.values: dict[str, Any] = {MIRRORING_ENABLED_KEY: True, **values}

    def get_cached(self, key: str) -> tuple[bool, Any]:
        return key in self.values, self.values.get(key)


class FakeResolver:
    """The stored mirror tests, as the runner reads them."""

    def __init__(self, *tests: TrafficMirrorTest, ready: bool = True) -> None:
        self.tests = {test.test_id: test for test in tests}
        self.is_ready = ready

    def ready(self) -> bool:
        return self.is_ready

    def tests_for_model(self, model_id: str, *, now: datetime) -> tuple[TrafficMirrorTest, ...]:
        if not self.is_ready:
            return ()
        return tuple(
            test
            for _, test in sorted(self.tests.items())
            if test.source_model == model_id and test.state == "running" and test.expires_at > now
        )

    def get_record(self, test_id: str) -> TrafficMirrorRecord | None:
        test = self.tests.get(test_id)
        return None if test is None else TrafficMirrorRecord(test=test)

    def list_records(self) -> dict[str, TrafficMirrorRecord]:
        return {test_id: TrafficMirrorRecord(test=test) for test_id, test in self.tests.items()}


class FakeResultStore:
    """The results table: rows written in order, the day's spend as set."""

    def __init__(self, *, persist_text: bool = False) -> None:
        self.persist_text = persist_text
        self.rows: list[MirrorSample] = []
        self.spend: dict[str, DailySpend] = {}
        self._key = b"k" * 32

    def keeps_text(self, sample: MirrorSample) -> bool:
        return self.persist_text and sample.store_text

    def digest(self, text: str | None) -> tuple[int | None, int | None]:
        if text is None:
            return None, None
        return len(text), answer_hash(text, self._key)

    async def record(self, sample: MirrorSample) -> bool:
        self.rows.append(sample)
        return True

    async def spend_today(
        self, epochs: Mapping[str, datetime], *, now: datetime | None = None
    ) -> dict[str, DailySpend]:
        return {test_id: spend for test_id, spend in self.spend.items() if test_id in epochs}

    def merged(self) -> dict[str, MirrorSample]:
        """Each sample's row as the upserts leave it: later writes fill in what is empty."""
        merged: dict[str, MirrorSample] = {}
        for row in self.rows:
            seen = merged.get(row.primary_request_id)
            if seen is None:
                merged[row.primary_request_id] = row
                continue
            merged[row.primary_request_id] = dataclasses.replace(
                seen,
                primary=row.primary or seen.primary,
                mirror=row.mirror or seen.mirror,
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


def frames(*pieces: str, usage: dict | None = None) -> list[str]:
    """A streamed reply as an adapter yields it: SSE frames, usage last, then [DONE]."""
    out = [
        "data: "
        + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
        )
        + "\n\n"
        for piece in pieces
    ]
    out.append(
        "data: "
        + json.dumps(
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": usage or {"prompt_tokens": 10, "completion_tokens": len(pieces)},
            }
        )
        + "\n\n"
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
        self.calls: list[str] = []

    def iter_effective_routes(self) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(canonical_model_id=model, adapters=list(routes))
            for model, routes in self.table.items()
        ]

    @property
    def routes(self) -> dict[str, SimpleNamespace]:
        return {
            model: SimpleNamespace(required_role=self.roles.get(model, "free"), admin_only=False)
            for model in self.table
        }

    def route_admin_exclusion(self, model_id: str, adapter: Any) -> str | None:
        return self.exclusions.get(adapter.config.endpoint_id)
