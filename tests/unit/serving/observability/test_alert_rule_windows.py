"""The alert rules' sliding windows: O(1) per record, and the same answers.

The rules used to copy and rescan their whole window for every record, and the
p95 rule sorted it, so an hour's window at 50 requests a second cost about as
much as the requests themselves. They now keep running tallies in step with
the window. These tests hold the rework to two promises:

* **The same answers.** The tally and the latency window rank and select as a
  counter and a sort over the same random samples do.
* **Work per record does not grow with the window.** Counted as Python lines
  run in ``alert_rules.py`` rather than timed, so a busy machine cannot make it
  flaky: a pass over the window shows up as lines in proportion to its size.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import random
import sys
from typing import Any

import pytest

from serving.observability import alert_rules
from serving.observability.alert_config import (
    AlertConfig,
    AuthIpBlockedConfig,
    ClientErrorBurstConfig,
    CountRule,
    KeyPoolExhaustionBurstConfig,
    LatencyRule,
    RateRule,
    RequestLogQueueSaturationConfig,
    StreamFailureRateConfig,
    TrackedTaskFailureRateConfig,
)
from serving.observability.alert_rules import (
    AlertEngine,
    AuthFailureSpikeRule,
    AuthIpBlockedRule,
    ClientErrorBurstRule,
    FailedRequestRateRule,
    FivexxRateRule,
    KeyPoolExhaustionBurstRule,
    P95LatencyRule,
    RequestLogQueueSaturationRule,
    StreamFailureRateRule,
    TrackedTaskFailureRateRule,
    _LatencyWindow,
    _Tally,
    _top_offenders,
)
from serving.observability.alerts import reset_transition_state
from serving.observability.log_handler import AlertingLogHandler

_STALE_WINDOW_FACTOR = alert_rules._STALE_WINDOW_FACTOR


@pytest.fixture(autouse=True)
def _clean_transition_state():
    reset_transition_state()
    yield
    reset_transition_state()


# --------------------------------------------------------------------------- #
# Records.
# --------------------------------------------------------------------------- #


def _record(name: str = alert_rules._REQUEST_LOG_LOGGER, **fields: Any) -> logging.LogRecord:
    record = logging.LogRecord(
        name=name,
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg=fields.get("event", "http_request"),
        args=None,
        exc_info=None,
    )
    for key, value in fields.items():
        setattr(record, key, value)
    return record


def _recorder(calls: list[dict[str, Any]]):
    """Stand in for ``alert_on_transition``, reading the card on every evaluation.

    The real one reads it only for a breach; no card may depend on being read.
    """

    async def record(**kwargs: Any) -> bool:
        context = kwargs.pop("context")
        calls.append({**kwargs, "context": context()})
        return False

    return record


# --------------------------------------------------------------------------- #
# The same answers as a rescan.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("seed", range(2))
def test_a_tally_ranks_exactly_as_a_counter_over_the_window(seed):
    """Same keys, counts and tie order as ``Counter(window).most_common``."""
    rng = random.Random(seed)
    tally = _Tally()
    window: collections.deque[tuple[str, Any]] = collections.deque()
    for arrival in range(3000):
        if window and rng.random() < 0.45:
            _key, token = window.popleft()
            tally.discard(token)
        else:
            # A fresh, equal string each time, as one per request would be.
            key = "".join(rng.choice("abcde") for _ in range(rng.choice([1, 1, 2])))
            window.append((key, tally.add(key, arrival)))
        rescan = collections.Counter(key for key, _token in window)
        assert len(tally) == len(rescan)
        for n in (1, 3, 40):
            assert tally.most_common(n) == rescan.most_common(n)
        assert _top_offenders(tally) == _top_offenders(rescan)


def test_a_tallys_samples_share_one_copy_of_their_key():
    tally = _Tally()
    first = "/v1/" + "x" * 2000
    tokens = [tally.add("/v1/" + "x" * 2000, arrival) for arrival in range(100)]
    assert all(token is tokens[0] for token in tokens)
    assert tally.add(first, 100) is tokens[0]


@pytest.mark.parametrize("seed", range(2))
def test_latency_window_selects_exactly_what_a_sort_selects(seed):
    rng = random.Random(seed)
    window = _LatencyWindow(window_sec=50)
    reference: collections.deque[tuple[float, int]] = collections.deque()
    now = 0.0
    for _ in range(2500):
        now += rng.expovariate(4.0)
        duration = rng.choice(
            [rng.randrange(-3, 3), rng.randrange(0, 5000), rng.randrange(0, 3_000_000), 1024]
        )
        samples = window.add(now, duration)
        reference.append((now, duration))
        while reference and reference[0][0] < now - 50:
            reference.popleft()
        assert samples == len(reference)
        ordered = sorted(duration for _ts, duration in reference)
        for k in {0, len(ordered) // 2, int(0.95 * (len(ordered) - 1)), len(ordered) - 1}:
            assert window.kth_smallest(k) == ordered[k]
        threshold = rng.choice([0, 1024, 2500, 100_000])
        assert window.at_or_above(threshold) == sum(1 for d in ordered if d >= threshold)


@pytest.mark.parametrize("rule_type", [FailedRequestRateRule, FivexxRateRule, P95LatencyRule])
async def test_a_rule_counts_only_measured_requests_inside_its_window(rule_type, monkeypatch):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_rules, "alert_on_transition", _recorder(calls))
    clock = [1_000_000.0]
    monkeypatch.setattr(alert_rules.time, "time", lambda: clock[0])
    if rule_type is P95LatencyRule:
        rule = rule_type(LatencyRule(window_sec=60, threshold_ms=1000, min_samples=1))
    else:
        rule = rule_type(RateRule(window_sec=60, threshold_pct=50.0, min_samples=1))

    # Another logger's record, and a request line without what the rule measures.
    bad = {"status_code": 500, "provider": "p", "duration_ms": 5000}
    await rule.on_record(_record(name="serving.something.else", **bad))
    await rule.on_record(_record(provider="p", duration_ms=None, status_code=None))
    await rule.on_record(_record(provider=None, duration_ms=5000, status_code=None))
    assert calls == []

    for _ in range(3):
        await rule.on_record(_record(**bad))
    clock[0] += 61
    await rule.on_record(_record(status_code=200, provider="p", duration_ms=10))
    assert [call["breached"] for call in calls] == [True, True, True, False]


# --------------------------------------------------------------------------- #
# Work per record does not grow with the window.
# --------------------------------------------------------------------------- #


class _LinesRun:
    """Count the Python lines run in ``alert_rules.py`` while active.

    A deterministic stand-in for a timer: a pass over the window shows up as
    lines in proportion to its size, however busy the machine is.
    """

    def __init__(self) -> None:
        self.lines = 0
        self._filename = alert_rules.__file__

    def _local(self, frame, event, arg):
        if event == "line":
            self.lines += 1
        return self._local

    def _global(self, frame, event, arg):
        return self._local if frame.f_code.co_filename == self._filename else None

    def __enter__(self) -> _LinesRun:
        self._previous = sys.gettrace()
        sys.settrace(self._global)
        return self

    def __exit__(self, *exc_info: object) -> None:
        sys.settrace(self._previous)


#: Window lengths compared. Powers of two keep the record spacing exact, so at
#: steady state every record evicts exactly one.
_SMALL_WINDOW = 64
_LARGE_WINDOW = 4096
_WINDOW_SEC = 1024
_MEASURED = 24


def _request(
    status: int,
    *,
    provider: str = "openai",
    path: str = "/v1/chat/completions",
    duration_ms: int = 100,
) -> logging.LogRecord:
    return _record(status_code=status, provider=provider, path=path, duration_ms=duration_ms)


def _cycle(*records: logging.LogRecord):
    def make(i: int) -> logging.LogRecord:
        return records[i % len(records)]

    return make


_HEALTHY_TRAFFIC = _cycle(_request(200), _request(201), _request(200, provider="zai"))
_FAILING_TRAFFIC = _cycle(
    _request(200),
    _request(500, path="/a", duration_ms=40_000),
    _request(502, provider="zai", path="/b", duration_ms=9_000),
    _request(404, provider="", path="/c", duration_ms=70_000),
    _request(200, duration_ms=3_000),
    _request(503, path="/a", duration_ms=50_000),
)


def _event(event: str, **fields: Any):
    return _cycle(_record(name="x", event=event, **fields))


# Each case: a rule over a _WINDOW_SEC window, the records it sees, and whether
# they hold it in breach, so the card is built on every record too.
_SCALING_CASES = {
    "failed_request_rate healthy": (
        lambda: FailedRequestRateRule(RateRule(window_sec=_WINDOW_SEC, min_samples=1)),
        _HEALTHY_TRAFFIC,
        False,
    ),
    "failed_request_rate breached": (
        lambda: FailedRequestRateRule(RateRule(window_sec=_WINDOW_SEC, min_samples=1)),
        _FAILING_TRAFFIC,
        True,
    ),
    "fivexx_rate healthy": (
        lambda: FivexxRateRule(RateRule(window_sec=_WINDOW_SEC, min_samples=1)),
        _HEALTHY_TRAFFIC,
        False,
    ),
    "fivexx_rate breached": (
        lambda: FivexxRateRule(RateRule(window_sec=_WINDOW_SEC, min_samples=1)),
        _FAILING_TRAFFIC,
        True,
    ),
    "p95_latency healthy": (
        lambda: P95LatencyRule(LatencyRule(window_sec=_WINDOW_SEC, min_samples=1)),
        _HEALTHY_TRAFFIC,
        False,
    ),
    "p95_latency breached": (
        lambda: P95LatencyRule(
            LatencyRule(window_sec=_WINDOW_SEC, min_samples=1, threshold_ms=1000)
        ),
        _cycle(*(_request(200, duration_ms=d) for d in (900, 40_000, 9_000, 70_000, 3_000))),
        True,
    ),
    "tracked_task_failure_rate breached": (
        lambda: TrackedTaskFailureRateRule(
            TrackedTaskFailureRateConfig(window_sec=_WINDOW_SEC, min_samples=1)
        ),
        _cycle(
            _record(name="t", event="tracked_task_completed", task_name="t", success=False),
            _record(name="t", event="tracked_task_completed", task_name="t", success=True),
        ),
        True,
    ),
    "client_error_burst breached": (
        lambda: ClientErrorBurstRule(
            ClientErrorBurstConfig(window_sec=_WINDOW_SEC, threshold_count=1)
        ),
        _cycle(
            *(
                _record(name="x", event="client_error_skip_breaker", endpoint_id=e, status=s)
                for e, s in (("m:a", 400), ("m:b", 422), ("m:a", 404), ("m:c", 400))
            )
        ),
        True,
    ),
    "stream_failure_rate breached": (
        lambda: StreamFailureRateRule(
            StreamFailureRateConfig(window_sec=_WINDOW_SEC, threshold_count=1)
        ),
        _cycle(
            *(
                _record(name="x", event="stream_failed", model="m", error_type=t)
                for t in ("ValueError", "TimeoutError", "ValueError")
            )
        ),
        True,
    ),
    "key_pool_exhaustion_burst breached": (
        lambda: KeyPoolExhaustionBurstRule(
            KeyPoolExhaustionBurstConfig(window_sec=_WINDOW_SEC, threshold_count=1)
        ),
        _event("key_pool_exhausted_skip_breaker", endpoint_id="m:a"),
        True,
    ),
    "auth_ip_blocked breached": (
        lambda: AuthIpBlockedRule(AuthIpBlockedConfig(window_sec=_WINDOW_SEC)),
        _event("auth_ip_blocked", ip_bucket="203.0.113.7", block_seconds=60),
        True,
    ),
    # These three build their card from the window, but only for a breached
    # evaluation; a window short of the threshold must cost nothing extra.
    "auth_failure_spike healthy": (
        lambda: AuthFailureSpikeRule(
            CountRule(window_sec=_WINDOW_SEC, threshold_count=10 * _LARGE_WINDOW)
        ),
        _event("auth_failure", remote_ip="203.0.113.7", key_prefix="sk-x", reason="bad"),
        False,
    ),
    "request_log_queue_saturation healthy": (
        lambda: RequestLogQueueSaturationRule(
            RequestLogQueueSaturationConfig(
                window_sec=_WINDOW_SEC, threshold_count=10 * _LARGE_WINDOW
            )
        ),
        _event("request_log_queue_saturated", dropped_total=1, queue_maxsize=1024),
        False,
    ),
}


async def _lines_per_record(monkeypatch, make_rule, make_record, window: int) -> tuple[float, set]:
    """Lines of ``alert_rules.py`` run per record once the window holds ``window``."""
    verdicts: set[bool] = set()

    async def evaluate(**kwargs: Any) -> bool:
        verdicts.add(kwargs["breached"])
        if kwargs["breached"]:
            kwargs["context"]()  # as alert_on_transition does
        return False

    monkeypatch.setattr(alert_rules, "alert_on_transition", evaluate)
    clock = [1_000_000.0]
    monkeypatch.setattr(alert_rules.time, "time", lambda: clock[0])
    spacing = _WINDOW_SEC / window
    rule = make_rule()
    for i in range(window + 8):
        clock[0] += spacing
        await rule.on_record(make_record(i))
    verdicts.clear()
    with _LinesRun() as run:
        for i in range(window + 8, window + 8 + _MEASURED):
            clock[0] += spacing
            await rule.on_record(make_record(i))
    return run.lines / _MEASURED, verdicts


@pytest.mark.parametrize("case", list(_SCALING_CASES))
async def test_work_per_record_does_not_grow_with_the_window(case, monkeypatch):
    make_rule, make_record, breached = _SCALING_CASES[case]
    small, small_verdicts = await _lines_per_record(
        monkeypatch, make_rule, make_record, _SMALL_WINDOW
    )
    large, large_verdicts = await _lines_per_record(
        monkeypatch, make_rule, make_record, _LARGE_WINDOW
    )
    # The scenario really exercised the path it names.
    assert small_verdicts == large_verdicts == {breached}
    # A rescan would make this 64 times larger; allow noise, not growth.
    assert large <= small * 1.25 + 2, (case, small, large)


# --------------------------------------------------------------------------- #
# Bounds on what a window holds.
# --------------------------------------------------------------------------- #


async def test_a_scan_of_random_paths_cannot_grow_the_path_tally(monkeypatch):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_rules, "alert_on_transition", _recorder(calls))
    start = 1_000_000.0
    clock = [start]
    monkeypatch.setattr(alert_rules.time, "time", lambda: clock[0])
    rule = FailedRequestRateRule(RateRule(window_sec=3600, min_samples=1, threshold_pct=1.0))
    cap = alert_rules._MAX_TRACKED_PATHS

    # One failure a second: failures on a scan of distinct paths (a 5xx counts
    # whoever answered it), then a real outage.
    for i in range(cap + 100):
        clock[0] += 1
        await rule.on_record(_request(502, provider="", path=f"/scan/{i}"))
    for _ in range(5):
        clock[0] += 1
        await rule.on_record(_request(500, path="/v1/chat/completions"))

    assert len(rule._paths) == cap
    card = calls[-1]["context"]
    # The rate still counts every failure; only the path tally is capped, and
    # its line says how much it left out.
    assert card["rate"] == f"100.0% ({cap + 105} of {cap + 105} requests, last 3600s)"
    assert card["top_status_codes"] == f"502 ({cap + 100}), 500 (5)"
    assert (
        card["top_paths"] == "/scan/0 (1), /scan/1 (1), /scan/2 (1), +105 on other paths (capped)"
    )

    # The tracked paths age out first, while the failures they crowded out are
    # still in the window: the freed slots take new paths, and the line still
    # owns up to what it never counted.
    clock[0] = start + cap + 3600.5
    await rule.on_record(_request(500, path="/v1/messages"))
    assert len(rule._paths) == 1
    assert calls[-1]["context"]["top_paths"] == "/v1/messages (1), +105 on other paths (capped)"

    # And once everything has aged out, nothing is capped any more.
    clock[0] += 3601
    await rule.on_record(_request(500, path="/v1/chat/completions"))
    assert calls[-1]["context"]["top_paths"] == "/v1/chat/completions (1)"
    assert rule._paths.untracked == 0


async def test_the_sample_cap_bounds_a_window_and_the_card_says_so(monkeypatch):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_rules, "alert_on_transition", _recorder(calls))
    monkeypatch.setattr(alert_rules, "_MAX_WINDOW_SAMPLES", 50)
    clock = [1_000_000.0]
    monkeypatch.setattr(alert_rules.time, "time", lambda: clock[0])
    rule = FailedRequestRateRule(RateRule(window_sec=3600, min_samples=10, threshold_pct=10.0))

    for i in range(200):
        clock[0] += 1
        await rule.on_record(_request(500 if i % 4 == 0 else 200))

    # The latest 50 are records 150-199, and 12 of those failed.
    assert len(rule._window.window._items) == 50
    assert rule._window.marked == 12
    card = calls[-1]["context"]
    assert card["rate"] == (
        "24.0% (12 of 50 requests, last 3600s; only the latest 50 samples are kept)"
    )
    # Once the clock, not the cap, bounds the window again, the note goes.
    clock[0] += 3601
    for _ in range(10):
        await rule.on_record(_request(200))
    assert calls[-1]["context"]["rate"] == "0.0% (0 of 10 requests, last 3600s)"


async def test_the_sample_cap_leaves_a_count_rules_verdict_alone(monkeypatch):
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_rules, "alert_on_transition", _recorder(calls))
    monkeypatch.setattr(alert_rules, "_MAX_WINDOW_SAMPLES", 20)
    rule = ClientErrorBurstRule(ClientErrorBurstConfig(window_sec=600, threshold_count=12))
    for _ in range(100):
        await rule.on_record(
            _record(name="x", event="client_error_skip_breaker", endpoint_id="m:a", status=400)
        )
    assert all(call["breached"] for call in calls[12:])
    assert calls[-1]["context"]["count"] == 20


# --------------------------------------------------------------------------- #
# The drain lets the loop run while a backlog is queued.
# --------------------------------------------------------------------------- #


async def test_the_drain_yields_while_a_backlog_is_queued():
    handler = AlertingLogHandler(maxsize=10_000)
    engine = AlertEngine(
        handler=handler, config=AlertConfig(), scheduler=None, op_store=None, log_store=None
    )
    batch = alert_rules._DRAIN_YIELD_EVERY
    backlog = 5 * batch
    for _ in range(backlog):
        handler.queue.put_nowait(_request(200))

    seen: list[int] = []
    await engine.start()
    try:
        for _ in range(10 * backlog):
            if not handler.queue.qsize():
                break
            await asyncio.sleep(0)
            seen.append(handler.queue.qsize())
    finally:
        await engine.stop()

    assert seen[-1] == 0
    # Other tasks ran while records were still queued, never more than one
    # batch apart.
    assert any(0 < size < backlog for size in seen)
    drained_between_turns = [
        before - after for before, after in zip([backlog, *seen], seen, strict=False)
    ]
    assert max(drained_between_turns) <= batch
