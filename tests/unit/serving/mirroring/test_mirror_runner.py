"""The runner: sampling a request, running its copy apart from it, and pairing the two arms."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from serving.adapters.key_pool import KeyPoolRoleRestricted
from serving.batch.scheduler import SchedulerTimings
from serving.config.traffic_mirrors import (
    MAX_IN_FLIGHT_KEY,
    MIRRORING_ENABLED_KEY,
    MirrorCaps,
    MirrorFilters,
    MirrorTarget,
)
from serving.mirroring import runner as runner_module
from serving.mirroring.context import is_mirror_request_id, mirror_user_id, namespaced
from serving.mirroring.runner import ForkRequest, TrafficMirror
from serving.mirroring.sampler import is_sampled, unit_key
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.storage.traffic_mirror_store import DailySpend
from serving.utils import context as req_ctx
from tests.fixtures.traffic_mirror import (
    PRICING,
    FakeResolver,
    FakeResultStore,
    FakeRouteTable,
    FakeSettings,
    FakeUpstream,
    frames,
    reply,
    running_test,
)

TEST_ID = "candidate-check"
CANDIDATE = "chat-a:candidate"
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


class _Untouchable:
    """Routing state a copy must never reach."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"a copy reached the users' routing state: {name}")


def _routes(**candidate: Any) -> tuple[FakeUpstream, FakeUpstream, FakeRouteTable]:
    """``chat-a``'s users' route ``prod``, and the weight-0 ``candidate`` copies go to."""
    prod = FakeUpstream(
        "chat-a:prod", route_id="prod", base_url="https://prod.example.test/v1", api_key="sk-prod"
    )
    target = FakeUpstream(CANDIDATE, route_id="candidate", **candidate)
    table = FakeRouteTable({"chat-a": [(prod, 1.0), (target, 0.0)]})
    table.endpoint_health_registry = _Untouchable()
    return prod, target, table


def _request(request_id: str = "req_1", **changes: Any) -> ForkRequest:
    values: dict[str, Any] = {
        "request_id": request_id,
        "source_model": "chat-a",
        "surface": "chat",
        "messages": [{"role": "user", "content": "Hello"}],
        "params": {"temperature": 0.2, "request_id": request_id, "session_id": "sess-1"},
        "stream": False,
        "user_id": "u-1",
        "role": "pro",
        "affinity_key": "hash-of-users-key",
        "session_id": "sess-1",
        "primary_context": {"request_id": request_id, "user_id": "u-1"},
    }
    values.update(changes)
    return ForkRequest(**values)


def _logged(request_id: str = "req_1", *, text: str = "A answer") -> dict[str, Any]:
    """The payload the user's request hands the request logger."""
    return {
        "request_id": request_id,
        "model_id": "chat-a",
        "response": reply(text),
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        "latency_ms": 900,
        "ttft_ms": None,
        "status_code": 200,
        "metadata": {"endpoint_id": "chat-a:prod"},
        "pricing": dict(PRICING),
    }


def _http_error(status: int) -> aiohttp.ClientResponseError:
    return aiohttp.ClientResponseError(None, (), status=status, message="upstream says no")


def _with_timeout(test, seconds: float):
    # Below what a saved test may set (1 s), so the test runs quickly.
    object.__setattr__(test.caps, "timeout_s", seconds)
    return test


async def _ticks(predicate, *, ticks: int = 50) -> None:
    """Let the event loop run until *predicate* holds."""
    for _ in range(ticks):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the condition never held")


async def _within(predicate, *, seconds: float = 5.0) -> None:
    """Let real time pass, in small steps, until *predicate* holds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("the condition never held")
        await asyncio.sleep(0.005)


async def _copies_end(mirror: TrafficMirror, *, within: float = 5.0) -> None:
    """Wait for the copies in flight to end; one still running after *within* seconds fails."""
    running = mirror.running
    if running:
        _done, pending = await asyncio.wait(running, timeout=within)
        assert not pending, "a copy never ended"


@pytest.fixture
async def started():
    """Build and start mirrors, with a fresh route inventory; stop each at the end."""
    mirrors: list[TrafficMirror] = []

    async def start(
        *tests,
        table: FakeRouteTable,
        store: FakeResultStore | None = None,
        settings: Any = None,
        resolver: Any = None,
        **kwargs: Any,
    ) -> tuple[TrafficMirror, FakeResultStore]:
        store = store or FakeResultStore()
        mirror = TrafficMirror(
            resolver=resolver or FakeResolver(*tests),
            store=store,
            runtime_settings=FakeSettings() if settings is None else settings,
            router=table,
            **kwargs,
        )
        await mirror.start()
        await mirror.refresh_inventory()
        mirrors.append(mirror)
        return mirror, store

    yield start
    for mirror in mirrors:
        await mirror.stop(grace_s=0)


# -- a copy, from fork to row ---------------------------------------------------


async def test_a_sampled_request_is_copied_to_its_target_and_paired_with_it(started):
    prod, candidate, table = _routes()
    mirror, store = await started(running_test(), table=table)
    users_scope = {
        "request_id": "req_1",
        "user_id": "u-1",
        "auth_key_hash": "hash-of-users-key",
        req_ctx.SPEND_RESERVATION: object(),
    }
    token = req_ctx._ctx.set(dict(users_scope))
    try:
        tag = mirror.maybe_fork(_request(primary_context=users_scope))
        await _copies_end(mirror)
        # Nothing the fork or the copy did reached the user's context.
        assert req_ctx.get() == users_scope
    finally:
        req_ctx._ctx.reset(token)
    mirror.observe_log("req_1", _logged())
    await mirror.stop()

    mirror_id = tag["mirror_request_id"]
    assert tag == {"test_id": TEST_ID, "mirror_request_id": mirror_id}
    assert is_mirror_request_id(mirror_id)
    assert prod.calls == []
    [call] = candidate.calls
    assert call["stream"] is False
    assert call["messages"] == [{"role": "user", "content": "Hello"}]
    assert call["params"] == {
        "temperature": 0.2,
        "request_id": mirror_id,
        "session_id": namespaced(TEST_ID, "sess-1"),
        "stream": False,
    }
    context = call["context"]
    assert context["request_id"] == mirror_id
    assert context["user_id"] == mirror_user_id(TEST_ID)
    assert context[req_ctx.USER_ROLE] == "pro"
    assert context["model"] == "chat-a"
    for absent in ("auth_key_hash", req_ctx.SPEND_RESERVATION, req_ctx.UPSTREAM_ADMISSION):
        assert absent not in context

    [row] = store.merged().values()
    assert (row.test_id, row.primary_request_id, row.mirror_request_id) == (
        TEST_ID,
        "req_1",
        mirror_id,
    )
    assert (row.mirror_mode, row.mirror_target_model, row.mirror_route_id) == (
        "route",
        "chat-a",
        "candidate",
    )
    assert (row.user_id, row.role, row.request_source, row.stream) == (
        "u-1",
        "pro",
        "interactive",
        False,
    )
    assert row.decline_reason is None
    assert row.metadata["priority"] == "lowest"
    assert (row.primary.status_code, row.primary.endpoint_id) == (200, "chat-a:prod")
    assert row.primary.response_hash == store.digest("A answer")[1]
    outcome = row.mirror
    assert (outcome.status, outcome.status_code, outcome.endpoint_id) == ("ok", 200, CANDIDATE)
    assert outcome.served_model_id == "chat-a"
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (10, 5)
    # 10 prompt tokens at 1.0 and 5 completion tokens at 2.0 per million.
    assert Decimal(str(outcome.cost_usd)) == Decimal("0.00002")
    assert outcome.latency_ms is not None
    assert outcome.started_after_ms is not None
    assert (outcome.response_chars, outcome.response_hash) == (
        len("B answer"),
        store.digest("B answer")[1],
    )
    # Neither the prompt nor an answer is kept unless the test and the deployment both ask.
    assert row.prompt_text is None
    assert outcome.response_text is None
    assert row.primary.response_text is None
    assert (mirror.counts["forked"], mirror.counts["copy:ok"]) == (1, 1)


async def test_a_streamed_request_is_copied_as_a_stream_read_to_its_end(started):
    _, candidate, table = _routes(stream_frames=frames("B ", "answer"))
    mirror, store = await started(running_test(), table=table)
    tag = mirror.maybe_fork(_request(stream=True))
    await _copies_end(mirror)
    mirror.observe_log("req_1", _logged())
    await mirror.stop()

    [call] = candidate.calls
    assert call["stream"] is True
    assert call["params"]["stream"] is True
    assert call["context"]["request_id"] == tag["mirror_request_id"]
    assert candidate.closed == 1
    [row] = store.merged().values()
    assert row.stream is True
    assert row.mirror.status == "ok"
    assert row.mirror.ttft_ms is not None
    assert row.mirror.finish_reason == "stop"
    assert (row.mirror.prompt_tokens, row.mirror.completion_tokens) == (10, 2)
    assert row.mirror.response_chars == len("B answer")


async def test_the_users_arm_may_come_first(started):
    _, _, table = _routes()
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request())
    mirror.observe_log("req_1", _logged())
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    assert (row.primary.status_code, row.mirror.status) == (200, "ok")


@pytest.mark.parametrize(
    ("persist_text", "store_text", "kept"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_text_is_kept_only_where_the_test_and_the_deployment_both_keep_it(
    started, persist_text, store_text, kept
):
    _, _, table = _routes()
    mirror, store = await started(
        running_test(store_text=store_text),
        table=table,
        store=FakeResultStore(persist_text=persist_text),
    )
    mirror.maybe_fork(_request())
    await _copies_end(mirror)
    mirror.observe_log("req_1", _logged())
    await mirror.stop()
    [row] = store.merged().values()
    if kept:
        assert row.prompt_text == '[{"role": "user", "content": "Hello"}]'
        assert (row.primary.response_text, row.mirror.response_text) == ("A answer", "B answer")
    else:
        assert row.prompt_text is None
        assert (row.primary.response_text, row.mirror.response_text) == (None, None)
    # The keyed hashes are kept either way: they give the identical-answer rate.
    assert row.primary.response_hash is not None
    assert row.mirror.response_hash is not None


async def test_a_faithful_copy_keeps_the_users_priority_tier(started):
    _, candidate, table = _routes()
    mirror, store = await started(running_test(priority="faithful"), table=table)
    mirror.maybe_fork(_request())
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    [call] = candidate.calls
    assert row.metadata["priority"] == "faithful"
    assert call["context"][req_ctx.UPSTREAM_PRIORITY] == row.metadata["upstream_priority"]


async def test_a_model_target_picks_among_its_capable_live_routes(started):
    prod = FakeUpstream(
        "chat-a:prod", route_id="prod", base_url="https://prod.example.test/v1", api_key="sk-prod"
    )
    without_tools = FakeUpstream(
        "chat-b:one",
        route_id="one",
        base_url="https://one.example.test/v1",
        api_key="sk-one",
        supports_tools=False,
    )
    with_tools = FakeUpstream(
        "chat-b:two", route_id="two", base_url="https://two.example.test/v1", api_key="sk-two"
    )
    table = FakeRouteTable(
        {"chat-a": [(prod, 1.0)], "chat-b": [(without_tools, 1.0), (with_tools, 1.0)]},
        roles={"chat-b": "admin"},
    )
    test = running_test(target=MirrorTarget(mode="route", model="chat-b", route_id=None))
    mirror, store = await started(test, table=table)
    for n in range(3):
        mirror.maybe_fork(_request(f"req_{n}", params={"tools": TOOLS}))
    await _copies_end(mirror)
    await mirror.stop()
    assert without_tools.calls == []
    assert len(with_tools.calls) == 3
    assert {row.mirror.endpoint_id for row in store.merged().values()} == {"chat-b:two"}
    assert {row.mirror_route_id for row in store.merged().values()} == {"two"}


# -- what is never copied --------------------------------------------------------


@pytest.mark.parametrize("switch", ["off", "never_loaded", "no_settings"])
async def test_nothing_is_copied_unless_mirroring_is_switched_on(started, switch):
    _, candidate, table = _routes()
    settings = FakeSettings(**{MIRRORING_ENABLED_KEY: False})
    if switch == "never_loaded":
        settings = FakeSettings()
        del settings.values[MIRRORING_ENABLED_KEY]
    mirror, store = await started(
        running_test(), table=table, settings=None if switch == "no_settings" else settings
    )
    if switch == "no_settings":
        mirror._settings = None
    assert not mirror.watches("chat-a")
    assert mirror.maybe_fork(_request()) is None
    mirror.observe_log("req_1", _logged())
    await mirror.stop()
    assert candidate.calls == []
    assert store.rows == []


async def test_a_request_not_sampled_or_filtered_out_leaves_no_row(started):
    _, candidate, table = _routes()
    unsampled = running_test(rate=1e-6, sample_by="request")
    unit = unit_key("request", request_id="req_1", caller="u-1", affinity_key=None, session_id=None)
    assert not is_sampled(unsampled.rate, unsampled.salt, unit)
    mirror, store = await started(unsampled, table=table)
    assert mirror.watches("chat-a")
    assert mirror.maybe_fork(_request()) is None
    assert mirror.maybe_fork(_request("req_2", source_model="chat-z")) is None

    streams_only = running_test(filters=MirrorFilters(stream="stream"))
    mirror, store = await started(streams_only, table=table, store=store)
    assert mirror.maybe_fork(_request("req_3", stream=False)) is None
    for request_id in ("req_1", "req_2", "req_3"):
        mirror.observe_log(request_id, _logged(request_id))
    await mirror.stop()
    assert candidate.calls == []
    assert store.rows == []


async def test_nothing_is_sampled_without_a_fresh_route_inventory(monkeypatch):
    _, candidate, table = _routes()
    mirror = TrafficMirror(
        resolver=FakeResolver(running_test()),
        store=FakeResultStore(),
        runtime_settings=FakeSettings(),
        router=table,
    )
    assert mirror.maybe_fork(_request("req_1")) is None
    await mirror.refresh_inventory()
    monkeypatch.setattr(runner_module, "INVENTORY_STALE_SECONDS", -1.0)
    assert mirror.maybe_fork(_request("req_2")) is None
    assert mirror.counts["no_inventory"] == 2
    assert mirror.running == ()
    assert candidate.calls == []


async def test_a_fork_that_fails_leaves_the_request_alone(started):
    class _Broken(FakeResolver):
        def tests_for_model(self, model_id, *, now):
            raise RuntimeError("the resolver broke")

    _, candidate, table = _routes()
    mirror, _ = await started(table=table, resolver=_Broken(running_test()))
    assert mirror.maybe_fork(_request("req_1")) is None
    assert mirror.maybe_fork(_request("req_2")) is None
    assert mirror.counts["fork_error"] == 2
    assert candidate.calls == []


async def test_a_request_is_copied_at_most_once(started):
    _, candidate, table = _routes()
    mirror, _ = await started(running_test(), table=table)
    assert mirror.maybe_fork(_request()) is not None
    assert mirror.maybe_fork(_request()) is None
    await _copies_end(mirror)
    assert len(candidate.calls) == 1


# -- declined samples -----------------------------------------------------------------


async def test_a_request_the_target_cannot_serve_is_declined_not_sent(started):
    _, candidate, table = _routes(supports_tools=False)
    mirror, store = await started(running_test(), table=table)
    tag = mirror.maybe_fork(_request(params={"tools": TOOLS}))
    assert tag == {"test_id": TEST_ID, "declined": "capability"}
    assert mirror.running == ()
    mirror.observe_log("req_1", _logged())
    await mirror.stop()
    assert candidate.calls == []
    [row] = store.merged().values()
    assert row.decline_reason == "capability"
    assert row.mirror_request_id is None
    assert row.mirror is None
    assert row.primary.status_code == 200
    assert mirror.counts["declined:capability"] == 1


async def test_a_prompt_beyond_the_targets_window_is_declined(started):
    _, candidate, table = _routes(context_length=16)
    mirror, _ = await started(running_test(), table=table)
    long_prompt = [{"role": "user", "content": "word " * 200}]
    assert mirror.maybe_fork(_request(messages=long_prompt)) == {
        "test_id": TEST_ID,
        "declined": "capability",
    }
    assert candidate.calls == []


async def test_a_target_disabled_after_the_save_declines_copies(started):
    _, candidate, table = _routes()
    mirror, store = await started(running_test(), table=table)
    table.exclusions[CANDIDATE] = "admin_disabled"
    await mirror.refresh_inventory()
    assert mirror.maybe_fork(_request()) == {"test_id": TEST_ID, "declined": "target_unavailable"}
    await mirror.stop()
    assert candidate.calls == []
    [row] = store.merged().values()
    assert row.decline_reason == "target_unavailable"
    # Its user's arm never came: the sample is written as it stands at stop.
    assert row.primary is None


async def test_a_failing_target_is_backed_off(started):
    _, candidate, table = _routes(error=_http_error(503))
    mirror, store = await started(running_test(), table=table)
    first = mirror.maybe_fork(_request("req_1"))
    await _copies_end(mirror)
    second = mirror.maybe_fork(_request("req_2"))
    await mirror.stop()

    assert "mirror_request_id" in first
    assert second == {"test_id": TEST_ID, "declined": "backoff"}
    assert len(candidate.calls) == 1
    rows = store.merged()
    failed = rows["req_1"].mirror
    assert (failed.status, failed.error_class, failed.status_code) == ("error", "http_503", 503)
    assert failed.cost_usd is None
    assert rows["req_2"].decline_reason == "backoff"
    assert CANDIDATE in mirror.status()["backing_off"]


async def test_a_request_the_target_refuses_for_its_content_does_not_back_it_off(started):
    _, candidate, table = _routes(error=_http_error(400))
    mirror, _store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    await _copies_end(mirror)
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_2"))
    await _copies_end(mirror)
    assert len(candidate.calls) == 2
    assert mirror.status()["backing_off"] == {}


async def test_a_copy_refused_for_its_callers_role_does_not_back_the_target_off(started):
    """Keys reserved above one caller's role still serve the roles that own them."""
    _, candidate, table = _routes(error=KeyPoolRoleRestricted("reserved for pro"))
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1", role="free"))
    await _copies_end(mirror)
    # A request of a role the keys serve is still copied.
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_2", role="pro"))
    await _copies_end(mirror)
    await mirror.stop()

    refused = store.merged()["req_1"].mirror
    assert (refused.status, refused.error_class) == ("not_sent", "key_pool_role_restricted")
    assert len(candidate.calls) == 2
    assert mirror.status()["backing_off"] == {}


async def test_a_local_failure_says_nothing_about_the_target(started):
    """An error of the gateway's own, such as an adapter refusing the request, backs nothing off."""
    _, candidate, table = _routes(error=ValueError("the adapter cannot send this content"))
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    await _copies_end(mirror)
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_2"))
    await _copies_end(mirror)
    await mirror.stop()

    failed = store.merged()["req_1"].mirror
    assert (failed.status, failed.error_class) == ("error", "ValueError")
    assert len(candidate.calls) == 2
    assert mirror.status()["backing_off"] == {}


@pytest.mark.parametrize(
    ("settings", "caps", "reason"),
    [
        ({MAX_IN_FLIGHT_KEY: 1}, MirrorCaps(max_in_flight=4), "global_cap"),
        ({}, MirrorCaps(max_in_flight=1), "test_cap"),
    ],
)
async def test_a_full_cap_declines_new_samples_rather_than_queue_them(
    started, settings, caps, reason
):
    gate = asyncio.Event()
    _, candidate, table = _routes(gate=gate)
    mirror, store = await started(
        running_test(caps=caps), table=table, settings=FakeSettings(**settings)
    )
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_1"))
    assert mirror.maybe_fork(_request("req_2")) == {"test_id": TEST_ID, "declined": reason}
    gate.set()
    await _copies_end(mirror)
    # The copy's end frees its place.
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_3"))
    await _copies_end(mirror)
    await mirror.stop()
    assert len(candidate.calls) == 2
    assert store.merged()["req_2"].decline_reason == reason
    assert mirror.status()["in_flight"] == 0


async def test_a_shared_capacity_target_takes_at_most_two_copies_at_once(started):
    gate = asyncio.Event()
    prod = FakeUpstream(
        "chat-a:prod", route_id="prod", base_url="https://prod.example.test/v1", api_key="sk-same"
    )
    candidate = FakeUpstream(CANDIDATE, route_id="candidate", api_key="sk-same", gate=gate)
    table = FakeRouteTable({"chat-a": [(prod, 1.0), (candidate, 0.0)]})
    test = running_test(allow_shared_capacity=True, caps=MirrorCaps(max_in_flight=8))
    mirror, _ = await started(test, table=table)
    tags = [mirror.maybe_fork(_request(f"req_{n}")) for n in range(3)]
    assert ["mirror_request_id" in tag for tag in tags] == [True, True, False]
    assert tags[2] == {"test_id": TEST_ID, "declined": "test_cap"}
    gate.set()


async def test_the_daily_request_cap_counts_each_copy_as_it_starts(started):
    _, _candidate, table = _routes()
    test = running_test(caps=MirrorCaps(daily_budget_usd=None, daily_requests=1))
    mirror, _ = await started(test, table=table)
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_1"))
    assert mirror.maybe_fork(_request("req_2")) == {
        "test_id": TEST_ID,
        "declined": "daily_requests",
    }


async def test_the_daily_budget_counts_the_stored_spend_and_this_processs_copies(started):
    _, _candidate, table = _routes()
    # Each copy costs $0.00002 (see the first test).
    test = running_test(caps=MirrorCaps(daily_budget_usd=0.00005))
    store = FakeResultStore()
    store.spend[TEST_ID] = DailySpend(cost_usd=Decimal("0.00004"), mirrored=2)
    mirror, store = await started(test, table=table, store=store)
    await mirror.refresh_spend()
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_1"))
    await _copies_end(mirror)
    assert mirror.maybe_fork(_request("req_2")) == {"test_id": TEST_ID, "declined": "daily_budget"}


async def _copied(mirror: TrafficMirror, request_id: str) -> dict[str, Any] | None:
    """Fork *request_id*, and wait for its copy to end and its row to be written."""
    tag = mirror.maybe_fork(_request(request_id))
    await _copies_end(mirror)
    await _ticks(lambda: mirror.handoff_report()["unwritten"] == 0)
    return tag


async def test_a_copy_counts_once_when_the_table_holds_its_row(started):
    _, _candidate, table = _routes()
    # Each copy costs $0.00002.
    test = running_test(caps=MirrorCaps(daily_budget_usd=0.00005))
    mirror, store = await started(test, table=table)
    await mirror.refresh_spend()
    assert "mirror_request_id" in await _copied(mirror, "req_1")
    # Read again, the table holds req_1's copy: it counts there, not here as well.
    store.spend[TEST_ID] = DailySpend(cost_usd=Decimal("0.00002"), mirrored=1)
    await mirror.refresh_spend()
    assert "mirror_request_id" in await _copied(mirror, "req_2")
    assert "mirror_request_id" in await _copied(mirror, "req_3")
    assert mirror.maybe_fork(_request("req_4")) == {"test_id": TEST_ID, "declined": "daily_budget"}


async def test_a_copy_still_running_counts_after_the_table_is_read(started):
    _, _candidate, table = _routes(gate=asyncio.Event())
    test = running_test(caps=MirrorCaps(daily_budget_usd=None, daily_requests=1))
    mirror, _store = await started(test, table=table)
    assert "mirror_request_id" in mirror.maybe_fork(_request("req_1"))
    # The table holds nothing of the copy yet.
    await mirror.refresh_spend()
    assert mirror.maybe_fork(_request("req_2")) == {
        "test_id": TEST_ID,
        "declined": "daily_requests",
    }


async def test_a_copy_whose_row_is_never_written_counts_all_day(started):
    _, _candidate, table = _routes()
    test = running_test(caps=MirrorCaps(daily_budget_usd=0.00003))
    store = FakeResultStore()

    async def refuse(sample: Any) -> bool:
        return False

    store.record = refuse  # type: ignore[method-assign]
    mirror, store = await started(test, table=table, store=store)
    assert "mirror_request_id" in await _copied(mirror, "req_1")
    await mirror.refresh_spend()
    assert "mirror_request_id" in await _copied(mirror, "req_2")
    await mirror.refresh_spend()
    # $0.00004 of $0.00003, though the table holds none of it.
    assert mirror.maybe_fork(_request("req_3")) == {"test_id": TEST_ID, "declined": "daily_budget"}


# -- how a copy can end -----------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_a_copy_running_past_its_timeout_is_ended_and_backs_its_target_off(started, stream):
    _, candidate, table = _routes(gate=asyncio.Event())
    mirror, store = await started(_with_timeout(running_test(), 0.05), table=table)
    mirror.maybe_fork(_request(stream=stream))
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("timeout", "timeout")
    assert CANDIDATE in mirror.status()["backing_off"]
    assert candidate.closed == (1 if stream else 0)


async def test_a_stream_that_breaks_is_recorded_with_what_it_carried(started):
    _, _, table = _routes(stream_frames=frames("par"), error=aiohttp.ClientPayloadError("cut"))
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request(stream=True))
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("error", "client_error")
    assert row.mirror.ttft_ms is not None
    assert row.mirror.response_chars == len("par")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("stop", "test_stopped"),
        ("expire", "test_expired"),
        ("delete", "test_deleted"),
        ("switch_off", "mirroring_off"),
        ("stale", "config_stale"),
    ],
)
async def test_copies_are_cancelled_within_a_watch_of_their_test_ending(started, change, reason):
    gate = asyncio.Event()
    _, candidate, table = _routes(gate=gate, stream_frames=frames("B"))
    test = running_test()
    resolver = FakeResolver(test)
    settings = FakeSettings()
    mirror, store = await started(table=table, resolver=resolver, settings=settings)
    mirror.maybe_fork(_request(stream=True))
    await _ticks(lambda: candidate.calls)
    if change == "stop":
        resolver.tests[TEST_ID] = dataclasses.replace(test, state="stopped")
    elif change == "expire":
        resolver.tests[TEST_ID] = dataclasses.replace(
            test, expires_at=datetime.now(UTC) - timedelta(seconds=1)
        )
    elif change == "delete":
        del resolver.tests[TEST_ID]
    elif change == "switch_off":
        settings.values[MIRRORING_ENABLED_KEY] = False
    else:
        resolver.is_ready = False
    mirror.watch_once()
    await _copies_end(mirror)
    assert mirror.running == ()
    mirror.observe_log("req_1", _logged())
    await mirror.stop()

    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("cancelled", reason)
    assert row.primary.status_code == 200
    assert candidate.closed == 1
    # A cancellation says nothing about the target.
    assert mirror.status()["backing_off"] == {}
    assert mirror.status()["in_flight"] == 0


async def test_a_watch_leaves_copies_of_a_running_test_alone(started):
    gate = asyncio.Event()
    _, candidate, table = _routes(gate=gate)
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request())
    await _ticks(lambda: candidate.calls)
    mirror.watch_once()
    gate.set()
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    assert row.mirror.status == "ok"


async def test_a_copy_cancelled_before_it_ran_still_releases_its_place_and_writes_its_row(
    started,
):
    _, candidate, table = _routes()
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request())
    [task] = mirror.running
    task.cancel()
    await _copies_end(mirror)
    await mirror.stop()
    assert candidate.calls == []
    assert mirror.status()["in_flight"] == 0
    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("cancelled", "cancelled")
    assert row.mirror.latency_ms is None


async def test_a_draining_process_copies_nothing_more_and_cancels_copies_after_a_grace(
    started, monkeypatch
):
    monkeypatch.setattr(runner_module, "DRAIN_GRACE_SECONDS", 0.01)
    _, _candidate, table = _routes(gate=asyncio.Event())
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    mirror.set_draining(True)
    assert not mirror.watches("chat-a")
    assert mirror.maybe_fork(_request("req_2")) is None
    assert mirror.handoff_report()["running"] == 1
    assert not mirror.handoff_report()["finished"]
    await _copies_end(mirror)
    await _ticks(lambda: mirror.handoff_report()["finished"])
    assert mirror.handoff_report()["pending_pairs"] == 1  # waiting for its user's arm
    mirror.set_draining(False)
    assert mirror.watches("chat-a")
    await mirror.stop()
    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("cancelled", "draining")


async def test_stopping_cancels_copies_still_running_after_the_grace_and_writes_every_row(
    started,
):
    _, _, table = _routes(gate=asyncio.Event())
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    mirror.observe_log("req_1", _logged())
    await mirror.stop(grace_s=0.01)
    assert not mirror.watches("chat-a")
    assert mirror.maybe_fork(_request("req_2")) is None
    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.error_class) == ("cancelled", "shutdown")
    assert row.primary.status_code == 200
    report = mirror.handoff_report()
    assert (report["running"], report["pending_pairs"], report["unwritten"]) == (0, 0, 0)


# -- the user's arm -----------------------------------------------------------------------


async def test_the_users_arm_of_a_request_that_logged_no_row_comes_from_its_note(started):
    _, _, table = _routes()
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request())
    await _copies_end(mirror)
    mirror.note_primary_unlogged("req_1", status_code=503, error="All routes are down")
    # Requests that were not sampled are ignored, cheaply.
    mirror.note_primary_unlogged("req_unknown", status_code=503)
    mirror.observe_log("req_other", _logged("req_other"))
    await mirror.stop()
    rows = store.merged()
    assert set(rows) == {"req_1"}
    assert (rows["req_1"].primary.status_code, rows["req_1"].primary.error) == (
        503,
        "All routes are down",
    )


async def test_an_unreadable_logged_row_still_gives_the_users_status(started, monkeypatch):
    def _broken(log_data):
        raise ValueError("unreadable")

    monkeypatch.setattr(runner_module.observe, "primary_outcome", _broken)
    _, _, table = _routes()
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request())
    mirror.observe_log("req_1", _logged())
    await _copies_end(mirror)
    await mirror.stop()
    [row] = store.merged().values()
    assert row.primary.status_code == 200
    assert row.primary.response_hash is None


@pytest.mark.parametrize(
    ("settings", "wait_s"),
    [
        # A response must start within 120 s, and may then stream for an hour.
        ({}, 120 + 3600 + 60),
        ({"REQUEST_TIMEOUT_SECONDS": "300", "STREAM_REQUEST_TIMEOUT_SECONDS": "7200"}, 7560),
        # A batch item's attempt may still take an hour.
        ({"STREAM_REQUEST_TIMEOUT_SECONDS": "600"}, 3600 + 60),
        # With no stream cap, six hours.
        ({"STREAM_REQUEST_TIMEOUT_SECONDS": "0"}, 6 * 3600 + 60),
    ],
)
def test_a_sample_waits_for_its_users_arm_as_long_as_the_users_request_may_run(
    monkeypatch, settings, wait_s
):
    for key in ("REQUEST_TIMEOUT_SECONDS", "STREAM_REQUEST_TIMEOUT_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert runner_module.primary_wait_seconds() == wait_s


def test_the_wait_covers_a_batch_items_attempt():
    assert SchedulerTimings().attempt_timeout_seconds == runner_module.BATCH_ATTEMPT_SECONDS


async def test_a_sample_is_written_as_it_stands_once_its_wait_for_the_users_arm_passes(
    started, monkeypatch
):
    monkeypatch.setattr(runner_module, "primary_wait_seconds", lambda: 0.0)
    _, _, table = _routes(supports_tools=False)
    mirror, store = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    mirror.maybe_fork(_request("req_2", params={"tools": TOOLS}))
    await _copies_end(mirror)
    assert set(store.merged()) == {"req_1"}  # the copy's side, written as the copy ended
    mirror.watch_once()
    assert mirror.handoff_report()["pending_pairs"] == 0
    # A user's arm that comes after the wait has no sample left to complete.
    mirror.observe_log("req_1", _logged("req_1"))
    mirror.observe_log("req_2", _logged("req_2"))
    await mirror.stop()
    rows = store.merged()
    assert (rows["req_1"].mirror.status, rows["req_1"].primary) == ("ok", None)
    assert (rows["req_2"].decline_reason, rows["req_2"].primary) == ("capability", None)


# -- routes behind an admission process, and router targets -------------------------------


class _Planner:
    """A model's nimbus router, as far as a route-mode copy asks it for terms."""

    def __init__(self, terms: Any) -> None:
        self.terms = terms
        self.plans: list[dict[str, Any]] = []

    def surface_plan(self, model_id, prompt_tokens, **kwargs):
        self.plans.append({"model_id": model_id, "prompt_tokens": prompt_tokens, **kwargs})
        return SimpleNamespace(terms=self.terms)


class _Registry:
    """The per-model routers: the cached ones, and each model's router kind."""

    def __init__(self, routers: dict[str, Any], kinds: dict[str, str] | None = None) -> None:
        self.routers = routers
        self.kinds = kinds or {}

    def get_cached_router(self, model_id: str) -> Any:
        return self.routers.get(model_id)

    def get_router_name(self, model_id: str) -> str:
        return self.kinds.get(model_id, "routewise")


async def test_a_route_behind_an_admission_process_is_sent_its_models_terms(started):
    _, candidate, table = _routes(admission="nimbus")
    terms = object()
    planner = _Planner(terms)
    mirror, _ = await started(
        running_test(), table=table, model_router_registry=_Registry({"chat-a": planner})
    )
    tag = mirror.maybe_fork(_request(params={"tools": TOOLS, "tool_choice": "auto"}))
    await _copies_end(mirror)
    [call] = candidate.calls
    assert call["context"][req_ctx.UPSTREAM_ADMISSION] is terms
    [plan] = planner.plans
    assert plan["model_id"] == "chat-a"
    assert plan["request_id"] == tag["mirror_request_id"]
    assert plan["session_id"] == namespaced(TEST_ID, "sess-1")
    assert plan["asks"] == {"tools": TOOLS, "tool_choice": "auto"}
    assert plan["prompt_tokens"] > 0


class _TargetRouter:
    """Model ``chat-b``'s own router: it answers copies and learns from their observations."""

    def __init__(self, *, error: BaseException | None = None, gate: asyncio.Event | None = None):
        self.error = error
        self.gate = gate
        self.calls: list[dict[str, Any]] = []
        self.observations: list[Any] = []

    def _record(self, model: str, messages: Any, params: dict[str, Any], stream: bool) -> None:
        self.calls.append(
            {
                "model": model,
                "messages": messages,
                "params": params,
                "stream": stream,
                "context": dict(req_ctx.get()),
            }
        )

    async def chat_completion(self, model, messages, **params):
        self._record(model, messages, params, False)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        answer = reply("B answer")
        answer["_routing"] = {"provider": "b-provider", "endpoint_id": "chat-b:own"}
        return answer

    async def stream_chat_completion(self, model, messages, **params):
        self._record(model, messages, params, True)
        yield 'data: {"choices": [], "_routing": {"endpoint_id": "chat-b:own"}}\n\n'
        for frame in frames("B ", "answer"):
            yield frame

    def record_observation(self, observation: Any) -> None:
        self.observations.append(observation)


def _router_target_table() -> FakeRouteTable:
    """``chat-a`` for users, and ``chat-b``: a model only administrators may use."""
    prod = FakeUpstream(
        "chat-a:prod", route_id="prod", base_url="https://prod.example.test/v1", api_key="sk-prod"
    )
    own = FakeUpstream(
        "chat-b:own", route_id="own", base_url="https://b.example.test/v1", api_key="sk-b"
    )
    return FakeRouteTable(
        {"chat-a": [(prod, 1.0)], "chat-b": [(own, 1.0)]}, roles={"chat-b": "admin"}
    )


def _router_test(**changes: Any):
    return running_test(target=MirrorTarget(mode="router", model="chat-b"), **changes)


@pytest.mark.parametrize("stream", [False, True])
async def test_a_router_target_runs_through_its_own_router_which_learns_from_it(started, stream):
    router = _TargetRouter()
    mirror, store = await started(
        _router_test(),
        table=_router_target_table(),
        model_router_registry=_Registry({"chat-b": router}),
        completions_logger=CompletionsLogger(log_store=None),
    )
    tag = mirror.maybe_fork(_request(stream=stream, required_modalities=frozenset({"text"})))
    await _copies_end(mirror)
    await mirror.stop()

    mirror_id = tag["mirror_request_id"]
    [call] = router.calls
    assert (call["model"], call["stream"]) == ("chat-b", stream)
    assert call["params"]["request_id"] == mirror_id
    assert call["params"]["routing_options"].required_modalities == frozenset({"text"})
    assert call["context"]["request_id"] == mirror_id
    [observation] = router.observations
    assert observation.request_id == mirror_id
    assert (observation.model_id, observation.endpoint_id) == ("chat-b", "chat-b:own")
    assert observation.success is True
    assert observation.completion_tokens == (2 if stream else 5)
    [row] = store.merged().values()
    assert (row.mirror_mode, row.mirror_target_model, row.mirror_route_id) == (
        "router",
        "chat-b",
        None,
    )
    assert (row.mirror.status, row.mirror.endpoint_id) == ("ok", "chat-b:own")


async def test_a_router_target_learns_from_a_failed_copy(started):
    router = _TargetRouter(error=_http_error(502))
    mirror, _store = await started(
        _router_test(),
        table=_router_target_table(),
        model_router_registry=_Registry({"chat-b": router}),
        completions_logger=CompletionsLogger(log_store=None),
    )
    mirror.maybe_fork(_request())
    await _copies_end(mirror)
    [observation] = router.observations
    assert observation.success is False
    assert observation.status_code == 502
    # Router mode backs off the router as a whole.
    assert "router:chat-b" in mirror.status()["backing_off"]


async def test_a_router_that_fails_to_take_the_observation_leaves_the_copy_as_it_went(started):
    router = _TargetRouter()

    def refuse(observation: Any) -> None:
        raise RuntimeError("router state broke")

    router.record_observation = refuse
    mirror, store = await started(
        _router_test(),
        table=_router_target_table(),
        model_router_registry=_Registry({"chat-b": router}),
        completions_logger=CompletionsLogger(log_store=None),
    )
    mirror.maybe_fork(_request())
    await _copies_end(mirror)
    await mirror.stop()

    [row] = store.merged().values()
    assert (row.mirror.status, row.mirror.endpoint_id) == ("ok", "chat-b:own")
    assert row.mirror.response_chars == len("B answer")
    assert mirror.counts["copy:ok"] == 1
    assert mirror.status()["backing_off"] == {}


@pytest.mark.parametrize("ending", ["cancelled", "timeout"])
async def test_a_router_target_learns_nothing_from_a_copy_cut_short(started, ending):
    router = _TargetRouter(gate=asyncio.Event())
    test = _router_test()
    if ending == "timeout":
        test = _with_timeout(test, 0.05)
    mirror, _ = await started(
        test,
        table=_router_target_table(),
        model_router_registry=_Registry({"chat-b": router}),
        completions_logger=CompletionsLogger(log_store=None),
    )
    mirror.maybe_fork(_request())
    await _ticks(lambda: router.calls)
    if ending == "cancelled":
        mirror.set_draining(True)
        mirror._cancel_all("draining")
    await _copies_end(mirror)
    assert router.observations == []


async def test_a_router_target_whose_router_is_not_running_is_declined(started):
    mirror, _ = await started(
        _router_test(),
        table=_router_target_table(),
        model_router_registry=_Registry({}, kinds={"chat-b": "routewise"}),
    )
    assert mirror.maybe_fork(_request()) == {"test_id": TEST_ID, "declined": "target_unavailable"}


async def test_a_fixed_router_target_runs_through_the_shared_router(started):
    table = _router_target_table()
    shared = _TargetRouter()
    table.chat_completion = shared.chat_completion
    table.record_observation = shared.record_observation
    mirror, _ = await started(
        _router_test(),
        table=table,
        model_router_registry=_Registry({}, kinds={"chat-b": "fixed"}),
        completions_logger=CompletionsLogger(log_store=None),
    )
    assert "mirror_request_id" in mirror.maybe_fork(_request())
    await _copies_end(mirror)
    assert [call["model"] for call in shared.calls] == ["chat-b"]
    assert len(shared.observations) == 1


async def test_a_router_target_none_of_whose_routes_can_serve_the_request_is_declined(started):
    table = _router_target_table()
    table.table["chat-b"][0][0].config.supports_tools = False
    router = _TargetRouter()
    mirror, _ = await started(
        _router_test(), table=table, model_router_registry=_Registry({"chat-b": router})
    )
    assert mirror.maybe_fork(_request(params={"tools": TOOLS})) == {
        "test_id": TEST_ID,
        "declined": "capability",
    }
    assert router.calls == []


# -- background loops ----------------------------------------------------------------------


async def test_the_refresh_loop_reads_the_inventory_only_while_a_test_runs(monkeypatch):
    _, _, table = _routes()
    resolver = FakeResolver(running_test(state="stopped"))
    mirror = TrafficMirror(
        resolver=resolver, store=FakeResultStore(), runtime_settings=FakeSettings(), router=table
    )
    await mirror.start()
    try:
        await asyncio.sleep(0)
        assert mirror.status()["inventory_age_s"] is None
    finally:
        await mirror.stop()

    resolver.tests[TEST_ID] = running_test()
    mirror = TrafficMirror(
        resolver=resolver, store=FakeResultStore(), runtime_settings=FakeSettings(), router=table
    )
    await mirror.start()
    try:
        await _ticks(lambda: mirror.status()["inventory_age_s"] is not None)
    finally:
        await mirror.stop()


async def test_a_test_that_starts_running_has_its_spend_read_at_the_next_tick(monkeypatch):
    monkeypatch.setattr(runner_module, "INVENTORY_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(runner_module, "SPEND_INTERVAL_SECONDS", 3600.0)
    _, _, table = _routes()
    resolver = FakeResolver(running_test(), running_test(test_id="later", state="stopped"))
    store = FakeResultStore()
    reads: list[set[str]] = []
    read = store.spend_today

    async def recorded(epochs: Any, *, now: Any = None) -> dict[str, DailySpend]:
        reads.append(set(epochs))
        return await read(epochs, now=now)

    store.spend_today = recorded  # type: ignore[method-assign]
    mirror = TrafficMirror(
        resolver=resolver, store=store, runtime_settings=FakeSettings(), router=table
    )
    await mirror.start()
    try:
        await _within(lambda: reads)
        resolver.tests["later"] = running_test(test_id="later")
        # Until read, this process would count only its own copies of it.
        await _within(lambda: len(reads) > 1)
        assert reads == [{TEST_ID}, {TEST_ID, "later"}]
    finally:
        await mirror.stop()


async def test_the_status_reports_what_the_process_did(started):
    _, _, table = _routes(supports_tools=False)
    mirror, _ = await started(running_test(), table=table)
    mirror.maybe_fork(_request("req_1"))
    mirror.maybe_fork(_request("req_2", params={"tools": TOOLS}))
    await _copies_end(mirror)
    status = mirror.status()
    assert status["enabled"] is True
    assert status["counts"] == {"forked": 1, "copy:ok": 1, "declined:capability": 1}
    assert status["handoff_pending_pairs"] == 2
