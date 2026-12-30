"""Shared per-request billing, log, counter, upstream, and resource reconciliation for benchmarks.

Covers single-worker long streaming, short JSON, and short streaming workloads without
assuming ``frames == completion_tokens`` globally, without treating client timeouts as free,
and without returning ``accounted=True`` when required per-request or drain evidence is missing.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal

_CLIENT_REQUEST_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")
_INTERRUPTED_RESULTS = frozenset(
    {"timeout", "read", "transport", "truncated", "corrupt", "drain_timeout", "stream_err"}
)
_INVALID_RESPONSE_RESULTS = frozenset(
    {"invalid_body", "missing_usage", "usage_mismatch", "invalid_usage"}
)
_REQUIRED_LOG_QUEUE_FIELDS = (
    "qsize",
    "dropped_window",
    "failed_window",
    "post_drain_dropped_window",
    "post_drain_failed_window",
)


@dataclass(frozen=True)
class UsageContract:
    """Fixture-specific token and pricing contract for deterministic reconciliation."""

    prompt_tokens: int = 16
    completion_tokens: int = 1
    price_per_million_prompt: Decimal = Decimal("1")
    price_per_million_completion: Decimal = Decimal("1")
    store_full_content: bool = False
    frames: int = 0
    prompt_bytes: int = 1024
    frame_interval_ms: float = 0.0
    padding_style: Literal["throughput", "streaming"] = "throughput"
    require_usage: bool = True
    protocol: str = "chat"
    input_profile: str = "custom"
    expected_surface: str | None = None
    response_plan: str | None = None
    ttft_ms: float | None = None
    stall_spec: str = ""

    @classmethod
    def standard_synthetic(
        cls,
        *,
        frames: int,
        price_per_million: str | Decimal = "1",
        store_full_content: bool = False,
        prompt_bytes: int = 1024,
        frame_interval_ms: float = 0.0,
        padding_style: Literal["throughput", "streaming"] = "throughput",
        prompt_tokens: int = 16,
        completion_tokens: int | None = None,
        require_usage: bool = True,
        protocol: str = "chat",
        input_profile: str = "custom",
        expected_surface: str | None = None,
        response_plan: str | None = None,
        ttft_ms: float | None = None,
        stall_spec: str = "",
    ) -> UsageContract:
        """Build the standard synthetic fixture contract (16 prompt, max(1, frames) completion)."""
        price = Decimal(str(price_per_million))
        comp = max(1, frames) if completion_tokens is None else completion_tokens
        return cls(
            prompt_tokens=prompt_tokens,
            completion_tokens=comp,
            price_per_million_prompt=price,
            price_per_million_completion=price,
            store_full_content=store_full_content,
            frames=frames,
            prompt_bytes=prompt_bytes,
            frame_interval_ms=frame_interval_ms,
            padding_style=padding_style,
            require_usage=require_usage,
            protocol=protocol,
            input_profile=input_profile,
            expected_surface=expected_surface,
            response_plan=response_plan,
            ttft_ms=ttft_ms,
            stall_spec=stall_spec,
        )

    def expected_micro_usd(self, prompt_tokens: int, completion_tokens: int) -> int:
        """Compute expected integer micro-USD cost from token counts and configured prices."""
        micro_usd = (
            Decimal(prompt_tokens) * self.price_per_million_prompt
            + Decimal(completion_tokens) * self.price_per_million_completion
        )
        return int(micro_usd.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def distribution_ms(values_us: Iterable[int | float]) -> dict[str, float | int | None]:
    """Nearest-rank percentiles in milliseconds from microsecond samples."""
    ordered = sorted(values_us)
    return {
        "n": len(ordered),
        **{
            k: round(ordered[math.ceil(q * len(ordered)) - 1] / 1000, 4) if ordered else None
            for k, q in [("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("p999", 0.999), ("max", 1)]
        },
    }


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _bool_or_none(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _is_iso_day(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _parse_spend_charged_days(
    raw: Any, expected_amount: int
) -> tuple[list[tuple[str, int, int]] | None, bool]:
    """Parse ``metadata.spend_charged_days`` matching ``serving.shared_spend.reconcile``.

    Returns ``(days, invalid)`` where *days* is ``[(day, micro_usd, requests), ...]`` or
    ``None`` if absent/invalid, and *invalid* is True when the field is present but malformed
    or disagrees with *expected_amount*.
    """
    if raw is None:
        return None, False
    parsed = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None, True
    if not isinstance(parsed, list) or not parsed:
        return None, True
    days: list[tuple[str, int, int]] = []
    seen_days: set[str] = set()
    total_micro = 0
    for entry in parsed:
        if not isinstance(entry, Mapping):
            return None, True
        day = entry.get("day")
        reqs = entry.get("requests")
        amt_raw = entry.get("amount") if entry.get("amount") is not None else entry.get("usd")
        if not _is_iso_day(day) or day in seen_days or type(reqs) is not int or reqs < 0:
            return None, True
        try:
            micro = int(
                (Decimal(str(amt_raw)) * Decimal("1000000")).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
            )
        except (InvalidOperation, ValueError):
            return None, True
        if micro <= 0:
            return None, True
        seen_days.add(str(day))
        days.append((str(day), micro, reqs))
        total_micro += micro
    if total_micro != expected_amount:
        return None, True
    return days, False


def _parse_charge_entry(entry: Any) -> dict[str, Any] | None:
    """Normalize a probe charge entry (rich dict or legacy ``[api_key_id, amount]`` pair)."""
    if isinstance(entry, Mapping):
        amt = _int_or_none(entry.get("amount"))
        if amt is None:
            return None
        has_new_id_fields = "transport_request_id" in entry or "log_request_id" in entry
        return {
            "rich": True,
            "has_new_id_fields": has_new_id_fields,
            "user_id": entry.get("user_id"),
            "api_key_id": entry.get("api_key_id"),
            "project_id": entry.get("project_id"),
            "day": entry.get("day"),
            "day_ambiguous": bool(entry.get("day_ambiguous")),
            "amount": amt,
            "request_id": entry.get("request_id"),
            "transport_request_id": entry.get("transport_request_id"),
            "client_request_id": entry.get("client_request_id"),
            "log_request_id": entry.get("log_request_id"),
        }
    if isinstance(entry, (list, tuple)) and len(entry) == 2:
        amt = _int_or_none(entry[1])
        if amt is None:
            return None
        return {
            "rich": False,
            "has_new_id_fields": False,
            "user_id": None,
            "api_key_id": entry[0],
            "project_id": None,
            "day": None,
            "amount": amt,
            "request_id": None,
            "transport_request_id": None,
            "client_request_id": None,
            "log_request_id": None,
        }
    return None


def build_drain_state(
    *,
    window_telemetry: Mapping[str, Any] | None,
    post_drain_telemetry: Mapping[str, Any] | None,
    progress: Mapping[str, Any] | None,
    mock_stats: Mapping[str, Any] | None,
    reservations_after: int | None,
    backend_drain_timed_out: bool = False,
    mock_dropped_timings: int | None = None,
    mock_dropped_events: int | None = None,
    mock_total_requests: int | None = None,
) -> dict[str, Any]:
    """Assemble a uniform post-drain state dict without silently filling missing fields with 0."""
    win_lq = (
        window_telemetry.get("log_queue")
        if isinstance(window_telemetry, Mapping)
        and isinstance(window_telemetry.get("log_queue"), Mapping)
        else None
    )
    post_lq = (
        post_drain_telemetry.get("log_queue")
        if isinstance(post_drain_telemetry, Mapping)
        and isinstance(post_drain_telemetry.get("log_queue"), Mapping)
        else None
    )
    if win_lq is None and post_lq is None:
        log_queue: dict[str, Any] | None = None
    else:
        log_queue = {
            "qsize": _int_or_none(post_lq.get("qsize")) if post_lq is not None else None,
            "dropped_window": (
                _int_or_none(win_lq.get("dropped_window")) if win_lq is not None else None
            ),
            "failed_window": (
                _int_or_none(win_lq.get("failed_window")) if win_lq is not None else None
            ),
            "post_drain_dropped_window": (
                _int_or_none(post_lq.get("dropped_window")) if post_lq is not None else None
            ),
            "post_drain_failed_window": (
                _int_or_none(post_lq.get("failed_window")) if post_lq is not None else None
            ),
        }

    upstream_http = (
        post_drain_telemetry.get("upstream_http")
        if isinstance(post_drain_telemetry, Mapping)
        and isinstance(post_drain_telemetry.get("upstream_http"), Mapping)
        else None
    )
    db_pools = (
        post_drain_telemetry.get("db_pools")
        if isinstance(post_drain_telemetry, Mapping)
        and isinstance(post_drain_telemetry.get("db_pools"), Mapping)
        else None
    )
    req_pool = (
        db_pools.get("request_pool")
        if db_pools is not None and isinstance(db_pools.get("request_pool"), Mapping)
        else None
    )
    prog_logs = (
        progress.get("logs")
        if isinstance(progress, Mapping) and isinstance(progress.get("logs"), Mapping)
        else None
    )
    ledgers_raw = progress.get("ledgers") if isinstance(progress, Mapping) else None

    return {
        "reservations_after": _int_or_none(reservations_after),
        "progress_reserved": (
            _int_or_none(progress.get("reserved")) if isinstance(progress, Mapping) else None
        ),
        "ledgers": list(ledgers_raw) if isinstance(ledgers_raw, list) else None,
        "log_queue": log_queue,
        "logs_finished": (
            _bool_or_none(prog_logs.get("finished")) if prog_logs is not None else None
        ),
        "upstream_http_acquired": (
            _int_or_none(upstream_http.get("acquired")) if upstream_http is not None else None
        ),
        "request_pool_in_use": (
            _int_or_none(req_pool.get("in_use")) if req_pool is not None else None
        ),
        "mock_active_streams": (
            _int_or_none(mock_stats.get("active_streams"))
            if isinstance(mock_stats, Mapping)
            else None
        ),
        "mock_total_requests": (
            _int_or_none(mock_total_requests)
            if mock_total_requests is not None
            else (
                _int_or_none(mock_stats.get("total_requests"))
                if isinstance(mock_stats, Mapping)
                else None
            )
        ),
        "mock_dropped_timings": _int_or_none(mock_dropped_timings),
        "mock_dropped_events": _int_or_none(mock_dropped_events),
        "backend_drain_timed_out": bool(backend_drain_timed_out),
    }


def build_cluster_drain_state(
    *,
    expected_worker_ids: Sequence[str],
    window_telemetry_by_worker: Mapping[str, Mapping[str, Any] | None],
    post_drain_telemetry_by_worker: Mapping[str, Mapping[str, Any] | None],
    progress_by_worker: Mapping[str, Mapping[str, Any] | None],
    mock_stats: Mapping[str, Any] | None,
    reservations_after: int | None,
    backend_drain_timed_out: bool = False,
    mock_dropped_timings: int | None = None,
    mock_dropped_events: int | None = None,
    mock_total_requests: int | None = None,
) -> dict[str, Any]:
    """Assemble post-drain state across W workers while reading shared DB & Mock once.

    Any missing worker telemetry or progress leaves the corresponding aggregate field as
    ``None`` so strict reconciliation rejects missing evidence instead of assuming zero.
    """
    wids = list(expected_worker_ids)
    if not wids:
        return build_drain_state(
            window_telemetry=None,
            post_drain_telemetry=None,
            progress=None,
            mock_stats=mock_stats,
            reservations_after=reservations_after,
            backend_drain_timed_out=backend_drain_timed_out,
            mock_dropped_timings=mock_dropped_timings,
            mock_dropped_events=mock_dropped_events,
            mock_total_requests=mock_total_requests,
        )

    all_win = [window_telemetry_by_worker.get(w) for w in wids]
    all_post = [post_drain_telemetry_by_worker.get(w) for w in wids]
    all_prog = [progress_by_worker.get(w) for w in wids]

    def _sum_nested(docs: Sequence[Mapping[str, Any] | None], *path: str) -> int | None:
        total = 0
        for doc in docs:
            cur: Any = doc
            for key in path:
                if not isinstance(cur, Mapping):
                    return None
                cur = cur.get(key)
            val = _int_or_none(cur)
            if val is None:
                return None
            total += val
        return total

    win_drops = _sum_nested(all_win, "log_queue", "dropped_window")
    win_failed = _sum_nested(all_win, "log_queue", "failed_window")
    post_qsize = _sum_nested(all_post, "log_queue", "qsize")
    post_drops = _sum_nested(all_post, "log_queue", "dropped_window")
    post_failed = _sum_nested(all_post, "log_queue", "failed_window")

    if all(v is None for v in (win_drops, win_failed, post_qsize, post_drops, post_failed)):
        log_queue: dict[str, Any] | None = None
    else:
        log_queue = {
            "qsize": post_qsize,
            "dropped_window": win_drops,
            "failed_window": win_failed,
            "post_drain_dropped_window": post_drops,
            "post_drain_failed_window": post_failed,
        }

    prog_reserved = _sum_nested(all_prog, "reserved")
    logs_finished_vals = [
        _bool_or_none((p.get("logs") or {}).get("finished"))
        if isinstance(p, Mapping) and isinstance(p.get("logs"), Mapping)
        else None
        for p in all_prog
    ]
    logs_finished = None if any(v is None for v in logs_finished_vals) else all(logs_finished_vals)

    ledgers_all: list[Any] | None = []
    ledgers_by_worker: dict[str, list[Any] | None] = {}
    for wid, p in zip(expected_worker_ids, all_prog, strict=True):
        if not isinstance(p, Mapping) or not isinstance(p.get("ledgers"), list):
            ledgers_by_worker[wid] = None
            ledgers_all = None
        else:
            w_ledgers = list(p["ledgers"])
            ledgers_by_worker[wid] = w_ledgers
            if ledgers_all is not None:
                ledgers_all.extend(w_ledgers)

    return {
        "reservations_after": _int_or_none(reservations_after),
        "progress_reserved": prog_reserved,
        "ledgers": ledgers_all,
        "ledgers_by_worker": ledgers_by_worker,
        "log_queue": log_queue,
        "logs_finished": logs_finished,
        "upstream_http_acquired": _sum_nested(all_post, "upstream_http", "acquired"),
        "request_pool_in_use": _sum_nested(all_post, "db_pools", "request_pool", "in_use"),
        "mock_active_streams": (
            _int_or_none(mock_stats.get("active_streams"))
            if isinstance(mock_stats, Mapping)
            else None
        ),
        "mock_total_requests": (
            _int_or_none(mock_total_requests)
            if mock_total_requests is not None
            else (
                _int_or_none(mock_stats.get("total_requests"))
                if isinstance(mock_stats, Mapping)
                else None
            )
        ),
        "mock_dropped_timings": _int_or_none(mock_dropped_timings),
        "mock_dropped_events": _int_or_none(mock_dropped_events),
        "backend_drain_timed_out": bool(backend_drain_timed_out),
    }


def _build_streaming_padding(target_bytes: int) -> str:
    if target_bytes <= 64:
        return ""
    unit = "HybridInference高并发流式压测上下文填充数据 benchmark padding text. "
    chunks: list[str] = []
    byte_len = 0
    limit = target_bytes - 64
    unit_bytes = len(unit.encode("utf-8"))
    while byte_len < limit:
        chunks.append(unit)
        byte_len += unit_bytes
    raw = "".join(chunks).encode("utf-8")
    if len(raw) > limit:
        raw = raw[:limit]
        while raw and (raw[-1] & 0xC0) == 0x80:
            raw = raw[:-1]
        if raw and raw[-1] >= 0x80:
            raw = raw[:-1]
    return raw.decode("utf-8", errors="ignore")


def _reconstruct_sent_payload(bench_id: str, contract: UsageContract) -> dict[str, Any]:
    """Reconstruct the exact JSON payload sent by Go for *bench_id* and *contract*.

    For non-``custom`` profiles, builds the ``__BENCH_TAG__`` template identical to
    ``write_payload_template`` and applies the exact Go tag replacement without altering
    padding length. For ``custom``, matches Go's ``streaming``/``throughput``/``mixed`` tag
    and padding rules verbatim.
    """
    from benchmark.common.protocols import build_go_rendered_payload, format_go_bench_tag

    if contract.input_profile != "custom":
        body, _ = build_go_rendered_payload(
            protocol=contract.protocol,
            model="bench-chat",
            input_profile=contract.input_profile,
            bench_id=bench_id,
            stream=contract.frames > 0,
            frames=contract.frames,
            interval_ms=contract.frame_interval_ms,
            prompt_bytes=contract.prompt_bytes,
            padding_style=contract.padding_style,
            plan=contract.response_plan,
            ttft_ms=contract.ttft_ms,
            stall_spec=contract.stall_spec,
        )
        return body

    tag = format_go_bench_tag(
        bench_id=bench_id,
        padding_style=contract.padding_style,
        frames=contract.frames,
        interval_ms=contract.frame_interval_ms,
        plan=contract.response_plan,
        ttft_ms=contract.ttft_ms,
        stall_spec=contract.stall_spec,
    )
    if contract.padding_style == "streaming":
        padding = _build_streaming_padding(contract.prompt_bytes)
        content = f"{tag} {padding}"
    else:
        pad_len = max(0, contract.prompt_bytes - len(tag))
        content = tag + ("bench text " * (contract.prompt_bytes // 11 + 1))[:pad_len]
    return {"model": "bench-chat", "messages": [{"role": "user", "content": content}]}


def _replay_texts_tokens_with_phase(
    texts: list[str], *, max_chars: int, phase: float | None = None
) -> int:
    """Replay ``serving.utils.tokens.estimate_texts_tokens_bounded`` deterministically for *phase*.

    When ``sum(len(t) for t in texts) <= max_chars`` (exact path), calls the production
    function directly. Beyond ``max_chars``, replays the exact window-sampling formula using
    the observed per-request *phase* without mutating any production or global RNG state.
    """
    import bisect
    import itertools

    from serving.utils.tokens import (
        _SAMPLE_WINDOW_BYTES,
        _count_with_tiktoken,
        _dense_floor,
        _utf8_size,
        estimate_texts_tokens_bounded,
    )

    non_empty = [t for t in texts if t]
    if sum(len(t) for t in non_empty) <= max_chars:
        return int(estimate_texts_tokens_bounded(non_empty, max_chars=max_chars))
    if phase is None:
        return int(estimate_texts_tokens_bounded(non_empty, max_chars=max_chars))

    sizes = [_utf8_size(t) for t in non_empty]
    total = sum(sizes)
    width = _SAMPLE_WINDOW_BYTES
    windows = max(1, max_chars // width)
    stride = total / windows
    starts = list(itertools.accumulate(sizes, initial=0))
    encoded: dict[int, bytes] = {}
    estimate = 0.0
    for window_index in range(windows):
        offset = min(int((window_index + phase) * stride), total - 1)
        index = bisect.bisect_right(starts, offset) - 1
        text, size = non_empty[index], sizes[index]
        if size <= width:
            estimate += _count_with_tiktoken(text) * stride / size
            continue
        begin = max(0, min(offset - starts[index] - width // 2, size - width))
        cut_edges = (begin > 0) + (begin + width < size)
        if size == len(text):
            window = text[begin : begin + width]
        else:
            data = encoded.get(index)
            if data is None:
                data = encoded[index] = text.encode("utf-8", "surrogatepass")
            window = data[begin : begin + width].decode("utf-8", "ignore")
        window_size = _utf8_size(window)
        if not window_size:
            continue
        toks = max(_count_with_tiktoken(window) - cut_edges / 2, 0.0)
        estimate += toks * stride / window_size
    return max(round(estimate), _dense_floor(non_empty, sizes))


def _prompt_token_parts_for_body(
    body: Mapping[str, Any], protocol: str
) -> tuple[int, list[str], int]:
    """Extract ``(fixed_tokens, text_parts, total_chars)`` matching gateway prompt estimators."""
    from serving.utils.tokens import _prompt_token_parts, tool_and_reasoning_texts

    raw_msgs = body.get("messages")
    est_messages: list[dict[str, Any]] = list(raw_msgs) if isinstance(raw_msgs, list) else []
    if protocol == "messages":
        system = body.get("system")
        if system:
            est_messages = [{"role": "system", "content": system}, *est_messages]
    tool_texts: tuple[str, ...] = ()
    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        tool_texts = (json.dumps(tools, ensure_ascii=False),)
    fixed, texts = _prompt_token_parts(est_messages)
    texts.extend(tool_texts)
    texts.extend(tool_and_reasoning_texts(raw_msgs))
    non_empty = [t for t in texts if t]
    return int(fixed), non_empty, sum(len(t) for t in non_empty)


def estimate_body_prompt_tokens(
    body: Mapping[str, Any],
    protocol: str,
    *,
    prompt_sample_phase: float | None = None,
) -> tuple[int, bool]:
    """Compute exact or phase-replayed prompt tokens for *body*, returning ``(tokens, sampled)``."""
    from serving.utils.tokens import INLINE_ESTIMATE_MAX_CHARS

    fixed, texts, total_chars = _prompt_token_parts_for_body(body, protocol)
    needs_sampling = total_chars > INLINE_ESTIMATE_MAX_CHARS
    if not needs_sampling and protocol == "messages":
        from serving.servers.routers.anthropic_messages import _estimate_request_input_tokens

        return int(_estimate_request_input_tokens(dict(body))), False
    est = fixed + _replay_texts_tokens_with_phase(
        texts, max_chars=INLINE_ESTIMATE_MAX_CHARS, phase=prompt_sample_phase
    )
    return int(est), needs_sampling


def cancelled_usage_needs_sampling(
    bench_id: str, contract: UsageContract, chars: int
) -> tuple[bool, bool]:
    """Return ``(prompt_needs_sampling, output_needs_sampling)`` for a cancelled request."""
    from serving.utils.tokens import INLINE_ESTIMATE_MAX_CHARS

    body = _reconstruct_sent_payload(bench_id, contract)
    _, _, total_chars = _prompt_token_parts_for_body(body, contract.protocol)
    prompt_sampled = total_chars > INLINE_ESTIMATE_MAX_CHARS
    output_sampled = contract.protocol != "messages" and chars > INLINE_ESTIMATE_MAX_CHARS
    return prompt_sampled, output_sampled


def _is_valid_sample_phase(val: Any) -> bool:
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
        and 0.0 <= float(val) < 1.0
    )


def estimate_cancelled_usage(
    bench_id: str,
    contract: UsageContract,
    chars: int,
    *,
    prompt_sample_phase: float | None = None,
    output_sample_phase: float | None = None,
) -> tuple[int, int]:
    """Recompute gateway estimated usage independently from the exact sent payload.

    Reuses the real production estimators (``anthropic_messages._estimate_request_input_tokens``
    and ``tokens.estimate_prompt_tokens_bounded`` / ``estimate_text_tokens``) on the exact
    Go-rendered request body. For prompts exceeding ``INLINE_ESTIMATE_MAX_CHARS``, pass the
    per-request ``prompt_sample_phase`` observed by the benchmark probe to replay the exact
    token count with zero tolerance and without modifying production RNG state.
    """
    from serving.utils.tokens import INLINE_ESTIMATE_MAX_CHARS, estimate_text_tokens

    body = _reconstruct_sent_payload(bench_id, contract)
    prompt, _ = estimate_body_prompt_tokens(
        body, contract.protocol, prompt_sample_phase=prompt_sample_phase
    )

    frames_text = "".join(f"[{i:06d}]" for i in range(contract.frames))
    partial_text = frames_text[:chars]
    if contract.protocol == "messages":
        output = (
            max(1, len(partial_text) // 4)
            if len(partial_text) > 400_000
            else estimate_text_tokens(partial_text)
        )
    else:
        output = _replay_texts_tokens_with_phase(
            [partial_text],
            max_chars=INLINE_ESTIMATE_MAX_CHARS,
            phase=output_sample_phase,
        )
    return prompt, output


async def snapshot_counters(
    db: Any, *, bucketed: bool = True
) -> dict[tuple[str, ...], tuple[int, int]]:
    """Read per-user, per-key, and per-scope billing counters from PostgreSQL.

    When *bucketed* is True (default), keys include the accounting period/day
    ``(kind, entity_id, period)`` so runs crossing UTC day or month boundaries
    never subtract counters across different accounting periods.
    """
    if bucketed:
        rows = await db.fetch(
            """
            SELECT 'user' AS kind, user_id AS entity, day AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM user_daily_cost
            UNION ALL
            SELECT 'key' AS kind, key_id::text AS entity, day AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM api_key_daily_cost
            UNION ALL
            SELECT 'scope' AS kind, scope_id AS entity, period AS bucket,
                   requests::bigint AS reqs, round(cost_usd * 1000000)::bigint AS micro
            FROM spend_counters
            """
        )
        return {(r[0], r[1], r[2]): (int(r[3]), int(r[4])) for r in rows}
    rows = await db.fetch(
        """
        SELECT 'user', user_id, sum(requests), round(sum(cost_usd) * 1000000)::bigint
        FROM user_daily_cost GROUP BY 2
        UNION ALL
        SELECT 'key', key_id::text, sum(requests), round(sum(cost_usd) * 1000000)::bigint
        FROM api_key_daily_cost GROUP BY 2
        UNION ALL
        SELECT 'scope', scope_id || left(period, 2), sum(requests),
               round(sum(cost_usd) * 1000000)::bigint
        FROM spend_counters GROUP BY 2
        """
    )
    return {(r[0], r[1]): (int(r[2]), int(r[3])) for r in rows}


def _normalize_upstream(
    upstream: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, list[dict[str, Any]]], int, int, int, bool]:
    """Normalize mock upstream records (per-attempt event list or legacy timings dict)."""
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    invalid_events = 0
    if upstream is None:
        return by_id, 0, 0, 0, False
    if isinstance(upstream, Mapping):
        for bench_id, timing_us in upstream.items():
            if not bench_id:
                invalid_events += 1
                continue
            by_id[str(bench_id)].append(
                {
                    "bench_id": str(bench_id),
                    "endpoint_alias": "primary",
                    "attempt_seq": 1,
                    "first_content_us": (
                        int(timing_us) if isinstance(timing_us, (int, float)) else -1
                    ),
                    "status": 200,
                    "outcome": "ok",
                }
            )
        total_attempts = sum(len(evs) for evs in by_id.values())
        return by_id, total_attempts, 0, invalid_events, False

    for ev in upstream:
        if not isinstance(ev, Mapping):
            invalid_events += 1
            continue
        if ev.get("is_probe") is True:
            continue
        bench_id = str(ev.get("bench_id") or "")
        alias = str(ev.get("endpoint_alias") or "")
        attempt_seq = _int_or_none(ev.get("attempt_seq"))
        status_val = _int_or_none(ev.get("status"))
        outcome = str(ev.get("outcome") or "")
        if (
            not bench_id
            or not alias
            or attempt_seq is None
            or attempt_seq < 1
            or status_val is None
            or not outcome
        ):
            invalid_events += 1
            continue
        by_id[bench_id].append(dict(ev))
    total_attempts = sum(len(evs) for evs in by_id.values())
    multi_attempt = sum(1 for evs in by_id.values() if len(evs) > 1)
    return by_id, total_attempts, multi_attempt, invalid_events, True


def _validate_attempt_sequence(
    attempts: list[dict[str, Any]], issues: Counter[str]
) -> list[dict[str, Any]]:
    """Validate attempt_seq uniqueness and contiguity (1..N) for one logical request."""
    seqs = [int(ev["attempt_seq"]) for ev in attempts]
    if len(set(seqs)) != len(seqs):
        issues["duplicate_upstream_attempt"] += len(seqs) - len(set(seqs))
    ordered = sorted(attempts, key=lambda ev: int(ev["attempt_seq"]))
    expected_seqs = list(range(1, len(ordered) + 1))
    if [int(ev["attempt_seq"]) for ev in ordered] != expected_seqs and len(set(seqs)) == len(seqs):
        issues["upstream_attempt_sequence"] += 1
    return ordered


def _normalize_request_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize Go ``requests`` arrival rows and Go ``load`` streamRecord rows."""
    bench_id = str(row.get("ID") if "ID" in row else row.get("id", ""))
    account = int(row.get("Account") if "Account" in row else row.get("account", 0))
    result = str(row.get("Result") if "Result" in row else row.get("result", ""))
    status = int(row.get("Status") if "Status" in row else row.get("status", 0))
    finish = int(row.get("Finish") if "Finish" in row else row.get("finish_unix_us", 0))
    phase = str(row.get("phase") or row.get("Phase") or "window")
    frames_seen = row.get("frames_seen") if "frames_seen" in row else row.get("FramesSeen")
    expected_frames = (
        row.get("expected_frames") if "expected_frames" in row else row.get("ExpectedFrames")
    )
    saw_done = row.get("saw_done") if "saw_done" in row else row.get("SawDone")
    saw_usage = row.get("saw_usage") if "saw_usage" in row else row.get("SawUsage")
    usage_prompt = row.get("usage_prompt") if "usage_prompt" in row else row.get("UsagePrompt")
    usage_completion = (
        row.get("usage_completion") if "usage_completion" in row else row.get("UsageCompletion")
    )
    raw_widx = row.get("worker_index") if "worker_index" in row else row.get("WorkerIndex")
    worker_index = (
        int(raw_widx) if isinstance(raw_widx, int) and not isinstance(raw_widx, bool) else None
    )
    raw_winner_src = row.get("winner_source") if "winner_source" in row else row.get("WinnerSource")
    winner_source = str(raw_winner_src).strip() if isinstance(raw_winner_src, str) else ""
    raw_src_tags = row.get("source_tags") if "source_tags" in row else row.get("SourceTags")
    source_tags = (
        [str(t) for t in raw_src_tags if isinstance(t, str) and t]
        if isinstance(raw_src_tags, (list, tuple))
        else []
    )
    spliced = bool(row.get("spliced") if "spliced" in row else row.get("Spliced", False))
    return {
        "bench_id": bench_id,
        "account": account,
        "result": result,
        "status": status,
        "finish_unix_us": finish,
        "phase": phase,
        "worker_index": worker_index,
        "frames_seen": int(frames_seen) if isinstance(frames_seen, int) else None,
        "expected_frames": int(expected_frames) if isinstance(expected_frames, int) else None,
        "saw_done": bool(saw_done) if isinstance(saw_done, bool) else None,
        "saw_usage": bool(saw_usage) if isinstance(saw_usage, bool) else None,
        "usage_prompt": _int_or_none(usage_prompt),
        "usage_completion": _int_or_none(usage_completion),
        "winner_source": winner_source,
        "source_tags": source_tags,
        "spliced": spliced,
    }


def _is_bucketed_counters(
    before: Mapping[tuple[str, ...], tuple[int, int]],
    after: Mapping[tuple[str, ...], tuple[int, int]],
) -> bool:
    for key in before:
        return len(key) == 3
    for key in after:
        return len(key) == 3
    return False


def _counter_summary_by_kind(
    before: Mapping[tuple[str, ...], tuple[int, int]],
    after: Mapping[tuple[str, ...], tuple[int, int]],
    *,
    bucketed: bool,
) -> tuple[dict[tuple[str, str], tuple[int, int]], int]:
    """Collapse period-bucketed deltas to ``(kind, entity_scope)`` while checking negative buckets."""
    collapsed: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    negative_buckets = 0
    for key in before.keys() | after.keys():
        n1, c1 = after.get(key, (0, 0))
        n0, c0 = before.get(key, (0, 0))
        dn, dc = n1 - n0, c1 - c0
        if dn < 0 or dc < 0:
            negative_buckets += 1
        if bucketed:
            kind, entity, bucket = key[0], key[1], key[2]
            target = ("scope", entity + bucket[:2]) if kind == "scope" else (kind, entity)
        else:
            target = (key[0], key[1])
        collapsed[target][0] += dn
        collapsed[target][1] += dc
    return {k: (v[0], v[1]) for k, v in collapsed.items()}, negative_buckets


def _winning_upstream_attempt(
    attempts: list[dict[str, Any]],
    *,
    winner_source: str = "",
    allow_hedge_winner: bool = False,
    require_provenance: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """Select the terminal/winning upstream attempt.

    For all non-hedge runs (``allow_hedge_winner=False``), strictly enforce that
    ``attempts[-1]`` is the final attempt (so an earlier 200 followed by a 503 fails
    ``upstream_attempt_status``) and reject extra ``200/ok`` legs.

    Only explicit hedged runs (``allow_hedge_winner=True``) may select a winning
    ``200/ok`` leg when another leg terminated later, and even then require explicit
    frame-level ``winner_source`` provenance and reject duplicate same-endpoint ``200/ok``.
    """
    ok_attempts = [
        ev for ev in attempts if _int_or_none(ev.get("status")) == 200 and ev.get("outcome") == "ok"
    ]
    if not allow_hedge_winner:
        last_ev = attempts[-1]
        if len(attempts) <= 1:
            if (
                require_provenance
                and winner_source
                and str(last_ev.get("endpoint_alias") or "") != winner_source
            ):
                return last_ev, "winner_source_mismatch"
            return last_ev, None
        if len(ok_attempts) > 1:
            return last_ev, "unexpected_multi_ok_non_hedge"
        if require_provenance and (
            _int_or_none(last_ev.get("status")) == 200 and last_ev.get("outcome") == "ok"
        ):
            if not winner_source:
                return last_ev, "missing_winner_source"
            if str(last_ev.get("endpoint_alias") or "") != winner_source:
                return last_ev, "winner_source_mismatch"
        return last_ev, None

    if len(attempts) <= 1:
        if winner_source and str(attempts[-1].get("endpoint_alias") or "") != winner_source:
            return attempts[-1], "winner_source_mismatch"
        return attempts[-1], None

    # Reject duplicate 200/ok attempts on the same endpoint alias.
    ok_aliases = [str(ev.get("endpoint_alias") or "") for ev in ok_attempts]
    if len(ok_aliases) > len(set(ok_aliases)):
        return ok_attempts[-1], "duplicate_ok_same_endpoint"

    if not winner_source:
        if len(ok_attempts) > 1:
            return ok_attempts[-1], "ambiguous_winning_attempt"
        if len(ok_attempts) == 1:
            return ok_attempts[0], "missing_winner_source"
        return attempts[-1], None

    matched = [ev for ev in ok_attempts if str(ev.get("endpoint_alias") or "") == winner_source]
    if len(matched) == 1:
        return matched[0], None
    if len(matched) > 1:
        return matched[-1], "duplicate_ok_same_endpoint"
    return (ok_attempts[0] if ok_attempts else attempts[-1]), "winner_source_mismatch"


def reconcile_trial(
    *,
    requests: Sequence[Mapping[str, Any]] | None,
    logs: Sequence[Mapping[str, Any]] | None,
    samples: Mapping[str, Any] | None,
    owners: Sequence[tuple[str, int, str]] | None,
    before_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    after_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    contract: UsageContract,
    endpoint_contracts: Mapping[str, UsageContract] | None = None,
    alias_to_endpoint_id: Mapping[str, str] | None = None,
    allow_hedge_winner: bool = False,
    request_probe: str | None = "detail",
    upstream: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    drain_state: Mapping[str, Any] | None = None,
    require_drain_evidence: bool = True,
    require_upstream_evidence: bool = True,
    require_probe_evidence: bool = True,
    verify_db_counters: bool = True,
    _expected_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit per-request delivery, upstream attempts, logs, charges, counters, and resource release.

    ``accounted`` is ``True`` only when all required evidence is present and zero
    discrepancies exist. Missing or degraded evidence (e.g. ``light`` or ``no-log`` probe,
    deleted ``writes``/``request_id_map``, missing upstream events, or missing drain fields)
    yields ``accounted=None`` (never ``True``); concrete discrepancies yield ``accounted=False``.
    """
    issues: Counter[str] = Counter()
    missing_evidence: list[str] = []

    if request_probe is None:
        missing_evidence.append("missing_request_probe")
    elif request_probe == "no-log":
        missing_evidence.append("no_log_mode_unaccounted")
    elif request_probe == "light" and require_probe_evidence:
        missing_evidence.extend(
            [
                "light_probe_missing_per_request_charges",
                "light_probe_missing_request_id_map",
                "light_probe_missing_write_acks",
            ]
        )

    if requests is None:
        missing_evidence.append("missing_client_requests")
    if logs is None:
        missing_evidence.append("missing_api_logs")
    if owners is None or len(owners) == 0:
        missing_evidence.append("missing_account_owners")
    if before_counters is None or after_counters is None:
        missing_evidence.append("missing_account_counters")
    if samples is None:
        missing_evidence.append("missing_probe_samples")

    if require_upstream_evidence and upstream is None:
        missing_evidence.append("missing_upstream_events")

    sample_map = dict(samples or {})
    has_charges_map = isinstance(sample_map.get("charges"), Mapping)
    has_writes_map = isinstance(sample_map.get("writes"), Mapping)
    has_req_id_map = isinstance(sample_map.get("request_id_map"), Mapping)

    if require_probe_evidence and samples is not None:
        if sample_map.get("detail_enabled") is False and request_probe == "detail":
            missing_evidence.append("probe_detail_disabled")
        if request_probe == "detail":
            if not has_charges_map:
                missing_evidence.append("missing_probe_charges")
            if not has_writes_map:
                missing_evidence.append("missing_probe_writes")
            if not has_req_id_map:
                missing_evidence.append("missing_probe_request_id_map")

    if require_drain_evidence:
        if drain_state is None:
            missing_evidence.append("missing_drain_state")
        else:
            if _int_or_none(drain_state.get("reservations_after")) is None:
                missing_evidence.append("missing_reservations_count")
            if _int_or_none(drain_state.get("progress_reserved")) is None:
                missing_evidence.append("missing_progress_reserved")
            if not isinstance(drain_state.get("ledgers"), list):
                missing_evidence.append("missing_ledger_handoff_state")
            if _int_or_none(drain_state.get("mock_active_streams")) is None:
                missing_evidence.append("missing_mock_active_streams")
            if _int_or_none(drain_state.get("upstream_http_acquired")) is None:
                missing_evidence.append("missing_upstream_http_acquired")
            if _int_or_none(drain_state.get("request_pool_in_use")) is None:
                missing_evidence.append("missing_request_pool_in_use")
            if request_probe != "no-log":
                if _bool_or_none(drain_state.get("logs_finished")) is None:
                    missing_evidence.append("missing_logs_finished_state")
                lq = drain_state.get("log_queue")
                if not isinstance(lq, Mapping):
                    missing_evidence.append("missing_log_queue_state")
                else:
                    for field_name in _REQUIRED_LOG_QUEUE_FIELDS:
                        if _int_or_none(lq.get(field_name)) is None:
                            missing_evidence.append(f"missing_log_queue_{field_name}")

    norm_requests = [_normalize_request_row(r) for r in (requests or ())]
    raw_logs = list(logs or ())
    owner_list = list(owners or ())
    before_map = dict(before_counters or {})
    after_map = dict(after_counters or {})

    (
        upstream_by_id,
        upstream_attempts,
        multi_attempt,
        invalid_upstream,
        is_full_upstream_events,
    ) = _normalize_upstream(upstream)
    upstream_keys = set(upstream_by_id.keys())
    if require_upstream_evidence and upstream is not None and not is_full_upstream_events:
        missing_evidence.append("missing_full_upstream_attempt_events")
    if invalid_upstream > 0:
        issues["invalid_upstream_attempt"] += invalid_upstream

    busy_ids = set(sample_map.get("busy") or ())
    cancelled_map = sample_map.get("cancelled") or {}
    charges_map = sample_map.get("charges") if has_charges_map else {}
    writes_map = sample_map.get("writes") if has_writes_map else {}
    req_id_map = sample_map.get("request_id_map") if has_req_id_map else {}
    unattr_charges = _int_or_none(sample_map.get("unattributed_charges")) or 0
    if unattr_charges > 0:
        issues["unattributed_charge"] += unattr_charges

    worker_attr = (
        sample_map.get("worker_attribution")
        if isinstance(sample_map.get("worker_attribution"), Mapping)
        else None
    )
    per_worker_raw = (
        sample_map.get("per_worker") if isinstance(sample_map.get("per_worker"), Mapping) else {}
    )
    write_worker_by_rid: Mapping[str, str] = (
        worker_attr.get("write_worker_by_rid")
        if worker_attr and isinstance(worker_attr.get("write_worker_by_rid"), Mapping)
        else {}
    )
    map_workers_by_cid: Mapping[str, Sequence[str]] = (
        worker_attr.get("map_workers_by_cid")
        if worker_attr and isinstance(worker_attr.get("map_workers_by_cid"), Mapping)
        else {}
    )
    charge_workers_by_cid: Mapping[str, Sequence[str]] = (
        worker_attr.get("charge_workers_by_cid")
        if worker_attr and isinstance(worker_attr.get("charge_workers_by_cid"), Mapping)
        else {}
    )
    busy_workers_by_cid: Mapping[str, Sequence[str]] = (
        worker_attr.get("busy_workers_by_cid")
        if worker_attr and isinstance(worker_attr.get("busy_workers_by_cid"), Mapping)
        else {}
    )
    cancel_workers_by_cid: Mapping[str, Sequence[str]] = (
        worker_attr.get("cancel_workers_by_cid")
        if worker_attr and isinstance(worker_attr.get("cancel_workers_by_cid"), Mapping)
        else {}
    )
    expected_worker_ids: list[str] = (
        [str(w) for w in (worker_attr.get("expected_worker_ids") or ())]
        if worker_attr is not None
        else []
    )
    if worker_attr is not None:
        dup_writes = list(worker_attr.get("duplicate_worker_writes") or ())
        if dup_writes:
            issues["duplicate_worker_write"] += len(dup_writes)
        dup_cancels = list(worker_attr.get("duplicate_worker_cancels") or ())
        if dup_cancels:
            issues["duplicate_worker_cancel"] += len(dup_cancels)

    per_worker_evidence: dict[str, dict[str, Any]] = {}

    def _worker_ev(wid: str) -> dict[str, Any]:
        if wid not in per_worker_evidence:
            pw_meta = (
                per_worker_raw.get(wid) if isinstance(per_worker_raw.get(wid), Mapping) else {}
            )
            per_worker_evidence[wid] = {
                "worker_id": wid,
                "pid": pw_meta.get("pid"),
                "planned_requests": 0,
                "handled_requests": 0,
                "mapped_requests": 0,
                "writes": 0,
                "charges": 0,
                "cancellations": 0,
                "busy": 0,
                "mismatches": 0,
            }
        return per_worker_evidence[wid]

    if worker_attr is not None:
        for wid in expected_worker_ids:
            _worker_ev(wid)
        for wid in sorted(per_worker_raw):
            _worker_ev(str(wid))

    persisted: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    seen_server_req_ids: set[str] = set()
    for log in raw_logs:
        uid = str(log.get("client") or "")
        if uid in persisted:
            issues["duplicate"] += 1
        persisted[uid].append(log)
        srv_id = str(log.get("request_id") or "")
        if require_probe_evidence:
            if not srv_id:
                issues["missing_server_request_id"] += 1
            elif srv_id in seen_server_req_ids:
                issues["duplicate_server_request_id"] += 1
            else:
                seen_server_req_ids.add(srv_id)

    seen_bench_ids: set[str] = set()
    consumed_write_rids: set[str] = set()
    consumed_charge_cids: set[str] = set()
    expected_counts: Counter[tuple[str, str]] = Counter()
    expected_amounts: Counter[tuple[str, str]] = Counter()
    expected_bucket_counts: Counter[tuple[str, str, str]] = Counter()
    expected_bucket_amounts: Counter[tuple[str, str, str]] = Counter()
    bucketed = _is_bucketed_counters(before_map, after_map)
    all_charges_have_day = True
    missing_charge_attribution = False
    missing_charge_day = False
    ambiguous_charge_day = False

    phase_counts: Counter[str] = Counter()
    commit_lags_us: list[int] = []
    client_ok = 0
    routed_requests = 0
    expected_logs = 0
    logged_micro_usd = sum(int(log.get("amount") or 0) for log in raw_logs)

    for req in norm_requests:
        uid = req["bench_id"]
        phase_counts[req["phase"]] += 1
        if not uid or not _CLIENT_REQUEST_ID_RE.fullmatch(uid):
            issues["invalid_bench_id"] += 1
        elif uid in seen_bench_ids:
            issues["duplicate_bench_id"] += 1
        else:
            seen_bench_ids.add(uid)

        matches = persisted.pop(uid, [])
        consumed_charge_cids.add(uid)
        for _mlog in matches:
            _mrid = str(_mlog.get("request_id") or "")
            if _mrid and _mrid in writes_map:
                consumed_write_rids.add(_mrid)
        raw_attempts = upstream_by_id.pop(uid, [])
        attempts = (
            _validate_attempt_sequence(raw_attempts, issues)
            if is_full_upstream_events and raw_attempts
            else raw_attempts
        )
        has_upstream = bool(attempts)

        if not owner_list or req["account"] < 0 or req["account"] >= len(owner_list):
            issues["invalid_account_index"] += 1
            continue
        owner, key, project = owner_list[req["account"]]
        cancellation = cancelled_map.get(uid)
        observed_charges = charges_map.get(uid, [])
        mapped_server_ids = req_id_map.get(uid)

        result = req["result"]
        status = req["status"]
        if result not in ("dropped", "late_cutoff"):
            routed_requests += 1

        if result in ("dropped", "late_cutoff"):
            if has_upstream or matches or observed_charges:
                issues[f"{result}_request_activity"] += 1
            continue

        if worker_attr is not None:
            for _ewid in expected_worker_ids:
                _worker_ev(_ewid)
            exp_wid = f"w{req['worker_index']}" if req["worker_index"] is not None else None
            if exp_wid is not None:
                _worker_ev(exp_wid)["planned_requests"] += 1
            elif len(expected_worker_ids) > 1:
                issues["missing_worker_index"] += 1
            map_ws = {str(w) for w in (map_workers_by_cid.get(uid) or ())}
            charge_ws = {str(w) for w in (charge_workers_by_cid.get(uid) or ())}
            cancel_ws = {str(w) for w in (cancel_workers_by_cid.get(uid) or ())}
            busy_ws = {str(w) for w in (busy_workers_by_cid.get(uid) or ())}
            write_ws = {
                str(write_worker_by_rid[rid])
                for log in matches
                if (rid := str(log.get("request_id") or "")) in write_worker_by_rid
            }
            for w_obs in map_ws:
                _worker_ev(w_obs)["mapped_requests"] += 1
            for w_obs in write_ws:
                _worker_ev(w_obs)["writes"] += 1
            for w_obs in charge_ws:
                _worker_ev(w_obs)["charges"] += 1
            for w_obs in cancel_ws:
                _worker_ev(w_obs)["cancellations"] += 1
            for w_obs in busy_ws:
                _worker_ev(w_obs)["busy"] += 1
            all_obs_ws = map_ws | charge_ws | cancel_ws | busy_ws | write_ws
            for w_obs in all_obs_ws:
                _worker_ev(w_obs)["handled_requests"] += 1
            if len(all_obs_ws) > 1:
                issues["cross_worker_attribution_mismatch"] += 1
                for w_obs in all_obs_ws:
                    _worker_ev(w_obs)["mismatches"] += 1
                if exp_wid is not None and exp_wid not in all_obs_ws:
                    _worker_ev(exp_wid)["mismatches"] += 1
            elif len(all_obs_ws) == 1 and exp_wid is not None:
                actual_wid = next(iter(all_obs_ws))
                if actual_wid != exp_wid:
                    issues["worker_attribution_mismatch"] += 1
                    _worker_ev(exp_wid)["mismatches"] += 1
                    _worker_ev(actual_wid)["mismatches"] += 1

        success = result == "ok"
        if req["spliced"] or len(req["source_tags"]) > 1:
            issues["spliced_stream"] += 1
        # HTTP 4xx/5xx responses (e.g. 504 with "timeout" in body) already carry an observed
        # server status and must never be reclassified as client transport interruptions.
        interrupted = result in _INTERRUPTED_RESULTS and status in (0, 200)
        invalid_response = result in _INVALID_RESPONSE_RESULTS
        usage: tuple[int, int] | None = None
        estimated = False
        usage_unverifiable = False
        winning_attempt: dict[str, Any] | None = None
        winning_issue_recorded = False

        def _compute_cancel_usage(
            chars_val: int,
            *,
            req_uid: str = uid,
            req_cancel: Mapping[str, Any] | None = cancellation,
        ) -> tuple[int, int] | None:
            nonlocal usage_unverifiable
            p_sampled, o_sampled = cancelled_usage_needs_sampling(req_uid, contract, chars_val)
            raw_p_phase = (
                req_cancel.get("prompt_sample_phase") if isinstance(req_cancel, Mapping) else None
            )
            raw_o_phase = (
                req_cancel.get("output_sample_phase") if isinstance(req_cancel, Mapping) else None
            )
            p_phase: float | None = None
            o_phase: float | None = None
            if p_sampled:
                if raw_p_phase is None:
                    missing_evidence.append("missing_cancel_sample_phase")
                    usage_unverifiable = True
                    return None
                if not _is_valid_sample_phase(raw_p_phase):
                    issues["invalid_cancel_sample_phase"] += 1
                    return None
                p_phase = float(raw_p_phase)
            if o_sampled:
                if raw_o_phase is None:
                    missing_evidence.append("missing_cancel_sample_phase")
                    usage_unverifiable = True
                    return None
                if not _is_valid_sample_phase(raw_o_phase):
                    issues["invalid_cancel_sample_phase"] += 1
                    return None
                o_phase = float(raw_o_phase)
            return estimate_cancelled_usage(
                req_uid,
                contract,
                chars_val,
                prompt_sample_phase=p_phase,
                output_sample_phase=o_phase,
            )

        if success:
            client_ok += 1
            if cancellation:
                issues["unexpected_cancellation"] += 1
            if contract.frames > 0:
                if req["frames_seen"] is not None and req["frames_seen"] != contract.frames:
                    issues["incomplete_stream_delivery"] += 1
                if req["saw_done"] is False:
                    issues["missing_stream_done"] += 1
            usage = (contract.prompt_tokens, contract.completion_tokens)
            if contract.require_usage:
                if req["saw_usage"] is False:
                    issues["missing_stream_usage"] += 1
                elif (req["usage_prompt"] is not None or req["usage_completion"] is not None) and (
                    req["usage_prompt"],
                    req["usage_completion"],
                ) != usage:
                    issues["client_usage_mismatch"] += 1
            if require_upstream_evidence and upstream is not None:
                if not has_upstream:
                    issues["missing_upstream"] += 1
                elif is_full_upstream_events:
                    final_ev, win_issue = _winning_upstream_attempt(
                        attempts,
                        winner_source=req["winner_source"],
                        allow_hedge_winner=allow_hedge_winner,
                        require_provenance=(endpoint_contracts is not None),
                    )
                    winning_attempt = final_ev
                    if win_issue is not None:
                        issues[win_issue] += 1
                        winning_issue_recorded = True
                    if (
                        _int_or_none(final_ev.get("status")) != 200
                        or final_ev.get("outcome") != "ok"
                    ):
                        issues["upstream_attempt_status"] += 1
                    if (
                        final_ev.get("usage_reported") is not True
                        or (
                            _int_or_none(final_ev.get("prompt_tokens")),
                            _int_or_none(final_ev.get("completion_tokens")),
                        )
                        != usage
                    ):
                        issues["upstream_attempt_usage"] += 1
                    if (
                        contract.frames > 0
                        and "frames_sent" in final_ev
                        and _int_or_none(final_ev.get("frames_sent")) != contract.frames
                    ):
                        issues["upstream_attempt_frames"] += 1
        elif invalid_response:
            expected_usage = (contract.prompt_tokens, contract.completion_tokens)
            if result == "missing_usage" or (
                contract.require_usage and status == 200 and req["saw_usage"] is False
            ):
                issues["missing_stream_usage"] += 1
            elif result in ("usage_mismatch", "invalid_usage") or (
                contract.require_usage
                and status == 200
                and req["saw_usage"] is True
                and (req["usage_prompt"], req["usage_completion"]) != expected_usage
            ):
                issues["client_usage_mismatch"] += 1
            else:
                issues["invalid_client_response"] += 1

            if cancellation:
                status = cancellation["status"]
                estimated = bool(cancellation["estimated"])
                if estimated:
                    chars = int(cancellation["chars"])
                    if chars > contract.frames * 8 or chars % 8:
                        issues["invalid_prefix"] += 1
                    if not cancellation["usage"]:
                        issues["missing_usage"] += 1
                    if chars > 0 and require_upstream_evidence and upstream is not None:
                        required_frames = max(1, (chars + 7) // 8)
                        if not has_upstream:
                            issues["missing_upstream"] += 1
                        elif is_full_upstream_events and not any(
                            (_int_or_none(ev.get("frames_sent")) or 0) >= required_frames
                            and (_int_or_none(ev.get("first_content_us")) or -1) >= 0
                            for ev in attempts
                        ):
                            issues["upstream_attempt_frames"] += 1
                    usage = _compute_cancel_usage(chars)
                elif cancellation["usage"]:
                    usage = expected_usage
                    if not has_upstream:
                        issues["missing_upstream"] += 1
                elif has_upstream:
                    issues["missing_usage"] += 1
            elif status == 200:
                upstream_completed_ok = has_upstream and (
                    not is_full_upstream_events
                    or (
                        _int_or_none(attempts[-1].get("status")) == 200
                        and attempts[-1].get("outcome") == "ok"
                    )
                )
                logged_200 = bool(matches) and int(matches[0].get("status_code") or 0) == 200
                if upstream_completed_ok or logged_200 or observed_charges:
                    usage = expected_usage
                    if require_upstream_evidence and upstream is not None and not has_upstream:
                        issues["missing_upstream"] += 1
        elif cancellation and (interrupted or status in (499, 504)):
            if not interrupted and status != cancellation["status"]:
                issues["status"] += 1
            status = cancellation["status"]
            estimated = bool(cancellation["estimated"])
            if estimated:
                chars = int(cancellation["chars"])
                if chars > contract.frames * 8 or chars % 8:
                    issues["invalid_prefix"] += 1
                if not cancellation["usage"]:
                    issues["missing_usage"] += 1
                if chars > 0 and require_upstream_evidence and upstream is not None:
                    required_frames = max(1, (chars + 7) // 8)
                    if not has_upstream:
                        issues["missing_upstream"] += 1
                    elif is_full_upstream_events and not any(
                        (_int_or_none(ev.get("frames_sent")) or 0) >= required_frames
                        and (_int_or_none(ev.get("first_content_us")) or -1) >= 0
                        for ev in attempts
                    ):
                        issues["upstream_attempt_frames"] += 1
                usage = _compute_cancel_usage(chars)
            elif cancellation["usage"]:
                usage = (contract.prompt_tokens, contract.completion_tokens)
                if not has_upstream:
                    issues["missing_upstream"] += 1
            elif has_upstream:
                issues["missing_usage"] += 1
        elif interrupted:
            status = int(matches[0]["status_code"]) if matches else 0
            if status == 200 or (status == 0 and has_upstream):
                usage = (contract.prompt_tokens, contract.completion_tokens)
                if not has_upstream:
                    issues["missing_upstream"] += 1
            elif status in (499, 504):
                issues["missing_cancellation"] += 1

        effective_contract = contract
        if endpoint_contracts is not None and usage:
            # Resolve expected endpoint independently from winning frame provenance / Mock leg,
            # NEVER trusting api_logs.endpoint_id to choose its own expected price.
            win_alias = req["winner_source"]
            if not win_alias and has_upstream and is_full_upstream_events:
                if winning_attempt is None:
                    winning_attempt, win_issue = _winning_upstream_attempt(
                        attempts,
                        winner_source="",
                        allow_hedge_winner=allow_hedge_winner,
                        require_provenance=True,
                    )
                    if win_issue is not None and not winning_issue_recorded:
                        issues[win_issue] += 1
                        winning_issue_recorded = True
                if winning_attempt is not None:
                    win_alias = str(winning_attempt.get("endpoint_alias") or "")
            expected_ep_id: str | None = None
            if win_alias:
                if alias_to_endpoint_id is not None:
                    expected_ep_id = alias_to_endpoint_id.get(win_alias)
                elif win_alias in endpoint_contracts:
                    expected_ep_id = win_alias
            if expected_ep_id is None or expected_ep_id not in endpoint_contracts:
                issues["unknown_endpoint_pricing"] += 1
            else:
                effective_contract = endpoint_contracts[expected_ep_id]
                if matches:
                    ep_id_logged = matches[0].get("endpoint_id")
                    if ep_id_logged is None or str(ep_id_logged) != expected_ep_id:
                        issues["endpoint_attribution_mismatch"] += 1
        amount = effective_contract.expected_micro_usd(*usage) if usage else 0
        server_completed_200 = bool(usage) and not estimated
        persisted_billed = bool(usage) or bool(cancellation)

        # Verify terminal upstream attempt for ANY request the server completed 200 and billed
        # (including client timeout / read interruption after server completion; estimated
        # cancellations are verified above without treating them as successful 200/ok legs).
        if (
            not success
            and server_completed_200
            and require_upstream_evidence
            and upstream is not None
        ):
            if not has_upstream:
                issues["missing_upstream"] += 1
            elif is_full_upstream_events:
                final_ev, win_issue = _winning_upstream_attempt(
                    attempts,
                    winner_source=req["winner_source"],
                    allow_hedge_winner=allow_hedge_winner,
                    require_provenance=(endpoint_contracts is not None),
                )
                if win_issue is not None and not winning_issue_recorded:
                    issues[win_issue] += 1
                    winning_issue_recorded = True
                if _int_or_none(final_ev.get("status")) != 200 or final_ev.get("outcome") != "ok":
                    issues["upstream_attempt_status"] += 1
                if (
                    final_ev.get("usage_reported") is not True
                    or (
                        _int_or_none(final_ev.get("prompt_tokens")),
                        _int_or_none(final_ev.get("completion_tokens")),
                    )
                    != usage
                ):
                    issues["upstream_attempt_usage"] += 1
                if (
                    contract.frames > 0
                    and "frames_sent" in final_ev
                    and _int_or_none(final_ev.get("frames_sent")) != contract.frames
                ):
                    issues["upstream_attempt_frames"] += 1

        if (
            (success or persisted_billed)
            and require_probe_evidence
            and request_probe == "detail"
            and has_req_id_map
        ):
            if not mapped_server_ids:
                issues["missing_request_id_map"] += 1
            elif len(mapped_server_ids) != 1:
                issues["duplicate_request_id_map"] += 1

        for log in matches:
            log_project = log.get("project_id")
            col_key_mismatch = "col_key_id" in log and str(log.get("col_key_id")) != str(key)
            col_proj_mismatch = (
                "col_project_id" in log and bool(project) and log.get("col_project_id") != project
            )
            if (
                log.get("user_id") != owner
                or str(log.get("kid")) != str(key)
                or col_key_mismatch
                or ("project_id" in log and bool(project) and log_project != project)
                or col_proj_mismatch
            ):
                issues["identity"] += 1
            if int(log.get("status_code") or 0) != status:
                issues["status"] += 1
            if mapped_server_ids and log.get("request_id") not in mapped_server_ids:
                issues["request_id_mismatch"] += 1
            if usage:
                if (
                    int(log.get("amount") or 0) != amount
                    or (
                        int(log.get("prompt_tokens") or 0),
                        int(log.get("completion_tokens") or 0),
                    )
                    != usage
                    or bool(log.get("estimated")) != estimated
                ):
                    issues["usage_or_cost"] += 1
            elif not usage_unverifiable and int(log.get("amount") or 0) != 0:
                issues["error_cost"] += 1
            if (success or server_completed_200) and (
                bool(log.get("has_content")) != effective_contract.store_full_content
            ):
                issues["content_mode"] += 1
            if "surface" in log:
                expected_surf = (
                    "anthropic_messages"
                    if (
                        contract.protocol == "messages"
                        or contract.expected_surface == "anthropic_messages"
                    )
                    else contract.expected_surface
                )
                obs_surf = log.get("surface")
                if expected_surf is not None:
                    if obs_surf != expected_surf:
                        issues["protocol_surface_mismatch"] += 1
                elif obs_surf not in (None, ""):
                    issues["protocol_surface_mismatch"] += 1
            if success or persisted_billed:
                req_id = log.get("request_id")
                if has_writes_map:
                    if req_id in writes_map:
                        if req["finish_unix_us"] > 0:
                            commit_lags_us.append(int(writes_map[req_id]) - req["finish_unix_us"])
                    elif require_probe_evidence and request_probe == "detail":
                        issues["missing_write_ack"] += 1

        is_pre_upstream_refusal = (
            upstream is not None
            and not has_upstream
            and ((status == 503 and uid in busy_ids) or status in (401, 429))
        )
        if status in (401, 429) and has_upstream:
            issues["unexpected_upstream_attempt"] += len(attempts)

        should_be_logged = request_probe != "no-log" and (
            bool(usage)
            or bool(cancellation)
            or bool(observed_charges)
            or (status >= 500 and not is_pre_upstream_refusal)
            or (has_upstream and not is_pre_upstream_refusal)
        )
        if should_be_logged:
            expected_logs += 1
        if not matches and request_probe != "no-log":
            if usage or cancellation or observed_charges:
                issues["missing"] += 1
            elif status >= 500 and not is_pre_upstream_refusal:
                issues["unlogged_5xx"] += 1
            elif has_upstream and not is_pre_upstream_refusal:
                issues["unlogged_upstream_attempt"] += 1

        # Validate per-request ledger charge attribution (user, key, project, day, amount).
        parsed_charges: list[dict[str, Any]] = []
        if request_probe not in ("light", None) and has_charges_map:
            if usage_unverifiable:
                pass
            elif not usage:
                if observed_charges:
                    issues["charge"] += 1
            else:
                if len(observed_charges) != 1:
                    issues["charge"] += 1
                else:
                    parsed = _parse_charge_entry(observed_charges[0])
                    if parsed is None:
                        issues["charge"] += 1
                    else:
                        parsed_charges.append(parsed)
                        if parsed["amount"] != amount or str(parsed["api_key_id"]) != str(key):
                            issues["charge"] += 1
                        if parsed["rich"]:
                            if parsed["user_id"] != owner:
                                issues["charge_attribution"] += 1
                            if bool(project) and parsed["project_id"] != project:
                                issues["charge_attribution"] += 1
                            if parsed.get("day_ambiguous"):
                                ambiguous_charge_day = True
                            elif not _is_iso_day(parsed["day"]):
                                issues["charge_attribution"] += 1
                            if (
                                parsed.get("client_request_id") is not None
                                and parsed["client_request_id"] != uid
                            ):
                                issues["request_id_mismatch"] += 1
                            is_messages_surface = (
                                contract.protocol == "messages"
                                or contract.expected_surface == "anthropic_messages"
                            )
                            charge_log_id = parsed.get("log_request_id")
                            charge_transport_id = parsed.get("transport_request_id")
                            charge_req_id = parsed.get("request_id")
                            single_mapped_id = (
                                str(mapped_server_ids[0])
                                if isinstance(mapped_server_ids, (list, tuple))
                                and len(mapped_server_ids) == 1
                                else None
                            )
                            if is_messages_surface:
                                # /v1/messages mints server log ID ``amsg_*`` in schedule_log while
                                # keeping middleware ``ctx.request_id == X-Request-ID`` (bench_id).
                                # New probe format MUST carry client bench_id in transport/request_id
                                # AND single mapped amsg_* in log_request_id; legacy fallback applies
                                # ONLY when neither new field key is present.
                                if parsed.get("has_new_id_fields"):
                                    if charge_transport_id != uid or charge_req_id != uid:
                                        issues["request_id_mismatch"] += 1
                                    if mapped_server_ids and (
                                        single_mapped_id is None
                                        or charge_log_id is None
                                        or charge_log_id != single_mapped_id
                                    ):
                                        issues["request_id_mismatch"] += 1
                                else:
                                    # Legacy charge fixture without transport_request_id / log_request_id keys.
                                    if mapped_server_ids:
                                        if (
                                            charge_req_id is None
                                            or single_mapped_id is None
                                            or charge_req_id != single_mapped_id
                                        ):
                                            issues["request_id_mismatch"] += 1
                                    elif charge_req_id is not None and charge_req_id != uid:
                                        issues["request_id_mismatch"] += 1
                            else:
                                # /v1/chat/completions writes the server log ID back into
                                # ctx.request_id, so charge.request_id MUST match mapped_server_ids.
                                if (
                                    charge_req_id
                                    and mapped_server_ids
                                    and (
                                        single_mapped_id is None
                                        or charge_req_id != single_mapped_id
                                    )
                                ) or (
                                    charge_log_id is not None
                                    and mapped_server_ids
                                    and (
                                        single_mapped_id is None
                                        or charge_log_id != single_mapped_id
                                    )
                                ):
                                    issues["request_id_mismatch"] += 1
                        elif require_probe_evidence:
                            missing_charge_attribution = True

        if usage:
            for scope_key in (
                ("user", owner),
                ("key", str(key)),
                ("scope", project + "d:"),
                ("scope", project + "m:"),
            ):
                expected_counts[scope_key] += 1
                expected_amounts[scope_key] += amount
            if bucketed:
                # Resolve actual ledger charge day(s) without guessing from api_logs.timestamp:
                # 1) metadata.spend_charged_days (shared mode authoritative record)
                # 2) rich ledger charge probe day (SpendLedger.record / SharedSpendLedger.record)
                # 3) legacy explicit billing_day only when require_probe_evidence is False.
                spend_days, spend_days_invalid = (
                    _parse_spend_charged_days(matches[0].get("spend_charged_days"), amount)
                    if matches
                    else (None, False)
                )
                if spend_days_invalid:
                    issues["invalid_spend_charged_days"] += 1
                probe_days: list[tuple[str, int, int]] | None = None
                if (
                    parsed_charges
                    and parsed_charges[0]["rich"]
                    and _is_iso_day(parsed_charges[0]["day"])
                ):
                    probe_days = [(str(parsed_charges[0]["day"]), parsed_charges[0]["amount"], 1)]
                if spend_days is not None and probe_days is not None:
                    spend_by_day = Counter({d: amt for d, amt, _ in spend_days})
                    probe_by_day = Counter({d: amt for d, amt, _ in probe_days})
                    if spend_by_day != probe_by_day:
                        issues["charge_day_mismatch"] += 1
                resolved_days = spend_days or probe_days
                if (
                    resolved_days is None
                    and not require_probe_evidence
                    and matches
                    and _is_iso_day(matches[0].get("billing_day"))
                ):
                    resolved_days = [(str(matches[0]["billing_day"]), amount, 1)]
                if resolved_days is not None:
                    for bday, day_amt, day_reqs in resolved_days:
                        bmonth = bday[:7]
                        for bkey in (
                            ("user", owner, bday),
                            ("key", str(key), bday),
                            ("scope", project, f"d:{bday}"),
                            ("scope", project, f"m:{bmonth}"),
                        ):
                            expected_bucket_counts[bkey] += day_reqs
                            expected_bucket_amounts[bkey] += day_amt
                else:
                    all_charges_have_day = False
                    if require_probe_evidence and not spend_days_invalid:
                        missing_charge_day = True

    if missing_charge_attribution:
        missing_evidence.append("missing_charge_attribution")
    if ambiguous_charge_day:
        missing_evidence.append("ambiguous_charge_day_boundary")
    elif missing_charge_day:
        missing_evidence.append("missing_charge_day")

    if persisted:
        issues["unexpected"] += sum(len(v) for v in persisted.values())
    if upstream_by_id:
        issues["unexpected_upstream_attempt"] += sum(len(v) for v in upstream_by_id.values())
    if require_probe_evidence and has_writes_map and request_probe not in ("light", None):
        for extra_rid in writes_map:
            if str(extra_rid) not in consumed_write_rids:
                issues["unexpected_probe_write"] += 1
    if has_charges_map and request_probe not in ("light", None):
        for extra_cid, extra_chs in charges_map.items():
            if str(extra_cid) not in consumed_charge_cids:
                extra_cnt = len(extra_chs) if isinstance(extra_chs, (list, tuple)) else 1
                if extra_cnt > 0:
                    issues["unexpected_probe_charge"] += extra_cnt

    worker_coverage: dict[str, Any] | None = None
    if worker_attr is not None:
        exp_set = set(expected_worker_ids)
        active_workers = sorted(
            wid
            for wid, ev in per_worker_evidence.items()
            if (
                ev["handled_requests"]
                + ev["mapped_requests"]
                + ev["writes"]
                + ev["charges"]
                + ev["cancellations"]
                + ev["busy"]
            )
            > 0
        )
        idle_workers = [wid for wid in expected_worker_ids if wid not in active_workers]
        unexpected_active = [wid for wid in active_workers if exp_set and wid not in exp_set]
        if unexpected_active:
            issues["unexpected_worker_execution"] += len(unexpected_active)
        if require_probe_evidence and request_probe == "detail":
            for _wid, ev in per_worker_evidence.items():
                actual_total = (
                    ev["handled_requests"]
                    + ev["mapped_requests"]
                    + ev["writes"]
                    + ev["charges"]
                    + ev["cancellations"]
                    + ev["busy"]
                )
                if ev["planned_requests"] > 0 and actual_total == 0:
                    issues["planned_worker_unobserved"] += 1
        worker_coverage = {
            "expected_workers": expected_worker_ids,
            "active_workers": active_workers,
            "idle_workers": idle_workers,
            "unexpected_active_workers": unexpected_active,
            "all_expected_active": bool(expected_worker_ids)
            and all(wid in active_workers for wid in expected_worker_ids),
        }

        if request_probe in ("light", None):
            # Dispatch and occasional busy/cancel samples do not count all executions.
            for ev in per_worker_evidence.values():
                ev["handled_requests"] = None
            worker_coverage["unknown_workers"] = idle_workers
            worker_coverage["idle_workers"] = []
            if idle_workers:
                worker_coverage["all_expected_active"] = None

    if _expected_out is not None:
        _expected_out["collapsed_counts"] = dict(expected_counts)
        _expected_out["collapsed_amounts"] = dict(expected_amounts)
        _expected_out["bucket_counts"] = dict(expected_bucket_counts)
        _expected_out["bucket_amounts"] = dict(expected_bucket_amounts)
        _expected_out["all_charges_have_day"] = all_charges_have_day

    # Compare account / key / project counter deltas.
    collapsed_deltas, neg_buckets = _counter_summary_by_kind(
        before_map, after_map, bucketed=bucketed
    )
    if verify_db_counters and "missing_cancel_sample_phase" not in missing_evidence:
        if neg_buckets > 0:
            issues["negative_counter_delta"] += neg_buckets

        if bucketed and all_charges_have_day and not issues["missing"]:
            for bkey in before_map.keys() | after_map.keys() | expected_bucket_counts.keys():
                n1, c1 = after_map.get(bkey, (0, 0))
                n0, c0 = before_map.get(bkey, (0, 0))
                if (n1 - n0, c1 - c0) != (
                    expected_bucket_counts[bkey],
                    expected_bucket_amounts[bkey],
                ):
                    issues[bkey[0] + "_counter"] += 1
        else:
            for key in collapsed_deltas.keys() | expected_counts.keys():
                dn, dc = collapsed_deltas.get(key, (0, 0))
                if (dn, dc) != (expected_counts[key], expected_amounts[key]):
                    issues[key[0] + "_counter"] += 1

    expected_micro_usd_total = sum(v for k, v in expected_amounts.items() if k[0] == "user")
    charged_micro_usd_total = sum(c for k, (_, c) in collapsed_deltas.items() if k[0] == "user")

    # Check post-drain resource release and queue/ledger health (never default missing fields to 0).
    reservations_after: int | None = None
    mock_active_after: int | None = None
    upstream_http_acquired: int | None = None
    request_pool_in_use: int | None = None
    if drain_state is not None:
        reservations_after = _int_or_none(drain_state.get("reservations_after"))
        if reservations_after is not None and reservations_after != 0:
            issues["unsettled_reservations"] += reservations_after

        progress_reserved = _int_or_none(drain_state.get("progress_reserved"))
        if progress_reserved is not None and progress_reserved != 0:
            issues["unsettled_in_memory_reservations"] += progress_reserved

        mock_active_after = _int_or_none(drain_state.get("mock_active_streams"))
        if mock_active_after is not None and mock_active_after != 0:
            issues["leaked_upstream_streams"] += mock_active_after

        mock_total_reqs = _int_or_none(drain_state.get("mock_total_requests"))
        if require_upstream_evidence and upstream is not None and is_full_upstream_events:
            if mock_total_reqs is None:
                missing_evidence.append("missing_mock_total_requests")
            elif mock_total_reqs != upstream_attempts:
                issues["mock_request_count_mismatch"] += abs(mock_total_reqs - upstream_attempts)

        upstream_http_acquired = _int_or_none(drain_state.get("upstream_http_acquired"))
        if upstream_http_acquired is not None and upstream_http_acquired != 0:
            issues["leaked_upstream_http_connections"] += upstream_http_acquired

        request_pool_in_use = _int_or_none(drain_state.get("request_pool_in_use"))
        if request_pool_in_use is not None and request_pool_in_use != 0:
            issues["leaked_db_pool_connections"] += request_pool_in_use

        dropped_t = _int_or_none(drain_state.get("mock_dropped_timings"))
        if dropped_t is not None and dropped_t > 0:
            issues["mock_dropped_events"] += dropped_t
        dropped_e = _int_or_none(drain_state.get("mock_dropped_events"))
        if dropped_e is not None and dropped_e > 0:
            issues["mock_dropped_events"] += dropped_e

        if drain_state.get("backend_drain_timed_out"):
            issues["drain_timeout"] += 1
        if drain_state.get("logs_finished") is False and request_probe != "no-log":
            issues["unflushed_logs"] += 1
        ledgers_by_worker = drain_state.get("ledgers_by_worker")
        if isinstance(ledgers_by_worker, Mapping) and len(ledgers_by_worker) > 0:
            active_billing_workers: set[str] = set()
            for wid, ev in per_worker_evidence.items():
                if ev["charges"] > 0:
                    active_billing_workers.add(wid)
            for _cid, wlist in charge_workers_by_cid.items():
                for w_name in wlist or ():
                    active_billing_workers.add(str(w_name))
            for wid, w_ledgers in ledgers_by_worker.items():
                if w_ledgers is None:
                    missing_evidence.append(f"missing_worker_ledger_state:{wid}")
                    continue
                if not isinstance(w_ledgers, list):
                    missing_evidence.append(f"missing_worker_ledger_state:{wid}")
                    continue
                if not w_ledgers and wid in active_billing_workers:
                    issues["missing_active_ledger"] += 1
                for ledger in w_ledgers:
                    if not (
                        isinstance(ledger, Mapping)
                        and ledger.get("confirmed") is True
                        and ledger.get("finished") is True
                    ):
                        issues["unconfirmed_ledger"] += 1
            if (
                not any(bool(wl) for wl in ledgers_by_worker.values() if isinstance(wl, list))
                and not active_billing_workers
                and (expected_micro_usd_total > 0 or charged_micro_usd_total > 0)
            ):
                issues["missing_active_ledger"] += 1
        else:
            ledgers = drain_state.get("ledgers")
            if isinstance(ledgers, list):
                if not ledgers and (
                    expected_micro_usd_total > 0
                    or charged_micro_usd_total > 0
                    or any(bool(v) for v in charges_map.values())
                ):
                    issues["missing_active_ledger"] += 1
                for ledger in ledgers:
                    if not (
                        isinstance(ledger, Mapping)
                        and ledger.get("confirmed") is True
                        and ledger.get("finished") is True
                    ):
                        issues["unconfirmed_ledger"] += 1
        log_q = drain_state.get("log_queue")
        if isinstance(log_q, Mapping) and request_probe != "no-log":
            win_drop = _int_or_none(log_q.get("dropped_window"))
            post_drop = _int_or_none(log_q.get("post_drain_dropped_window"))
            if (win_drop is not None and win_drop > 0) or (post_drop is not None and post_drop > 0):
                issues["log_queue_dropped"] += max(win_drop or 0, post_drop or 0)
            win_fail = _int_or_none(log_q.get("failed_window"))
            post_fail = _int_or_none(log_q.get("post_drain_failed_window"))
            if (win_fail is not None and win_fail > 0) or (post_fail is not None and post_fail > 0):
                issues["log_queue_failed"] += max(win_fail or 0, post_fail or 0)
            qsize = _int_or_none(log_q.get("qsize"))
            if qsize is not None and qsize > 0:
                issues["unflushed_logs"] += qsize

    def _delta_sum(kind: str, suffix: str | None = None) -> int:
        return sum(
            dc
            for (k, entity), (_, dc) in collapsed_deltas.items()
            if k == kind and (suffix is None or entity.endswith(suffix))
        )

    expected_micro_usd = sum(expected_amounts.values()) // 4
    charged_micro_usd: int | None = _delta_sum("user") if verify_db_counters else None
    key_delta_val: int | None = _delta_sum("key") if verify_db_counters else None
    scope_daily_val: int | None = _delta_sum("scope", "d:") if verify_db_counters else None
    scope_monthly_val: int | None = _delta_sum("scope", "m:") if verify_db_counters else None

    if issues:
        accounted: bool | None = False
    elif missing_evidence:
        accounted = None
    else:
        accounted = True

    return {
        "accounted": accounted,
        "missing_evidence": list(dict.fromkeys(missing_evidence)),
        "issues": dict(issues),
        "rows": len(raw_logs),
        "expected_logs": expected_logs,
        "client_requests": len(norm_requests),
        "client_ok": client_ok,
        "phase_counts": dict(phase_counts),
        "upstream_attempts": upstream_attempts,
        "upstream_unique_requests": len(
            {r["bench_id"] for r in norm_requests if r["result"] not in ("dropped", "late_cutoff")}
            & upstream_keys
        )
        if upstream is not None
        else 0,
        "multi_attempt_requests": multi_attempt,
        "upstream_amplification": (
            round(upstream_attempts / routed_requests, 4) if routed_requests > 0 else None
        ),
        "expected_micro_usd": expected_micro_usd,
        "logged_micro_usd": logged_micro_usd,
        "charged_micro_usd": charged_micro_usd,
        "key_delta_micro_usd": key_delta_val,
        "scope_daily_delta_micro_usd": scope_daily_val,
        "scope_monthly_delta_micro_usd": scope_monthly_val,
        "reservations_after": reservations_after,
        "mock_active_after": mock_active_after,
        "upstream_http_acquired_after": upstream_http_acquired,
        "request_pool_in_use_after": request_pool_in_use,
        "client_end_to_commit_ack_ms": distribution_ms(commit_lags_us),
        "per_worker_evidence": per_worker_evidence if worker_attr is not None else None,
        "worker_coverage": worker_coverage,
    }


def _slice_probe_samples(
    samples: Mapping[str, Any] | None,
    *,
    allowed_cids: set[str],
    allowed_rids: set[str],
) -> dict[str, Any] | None:
    """Slice merged probe samples to one traffic class while preserving worker attribution."""
    if samples is None:
        return None
    writes_in = samples.get("writes")
    charges_in = samples.get("charges")
    id_map_in = samples.get("request_id_map")
    busy_in = samples.get("busy")
    cancelled_in = samples.get("cancelled")
    wa_in = samples.get("worker_attribution")

    writes_out = (
        {str(k): v for k, v in writes_in.items() if str(k) in allowed_rids}
        if isinstance(writes_in, Mapping)
        else None
    )
    charges_out = (
        {str(k): v for k, v in charges_in.items() if str(k) in allowed_cids}
        if isinstance(charges_in, Mapping)
        else None
    )
    id_map_out = (
        {str(k): v for k, v in id_map_in.items() if str(k) in allowed_cids}
        if isinstance(id_map_in, Mapping)
        else None
    )
    busy_out = (
        [str(b) for b in busy_in if str(b) in allowed_cids] if isinstance(busy_in, list) else []
    )
    cancelled_out = (
        {str(k): v for k, v in cancelled_in.items() if str(k) in allowed_cids}
        if isinstance(cancelled_in, Mapping)
        else {}
    )

    wa_out: dict[str, Any] | None = None
    if isinstance(wa_in, Mapping):
        wa_out = {
            "write_worker_by_rid": {
                str(k): v
                for k, v in (wa_in.get("write_worker_by_rid") or {}).items()
                if str(k) in allowed_rids
            },
            "map_workers_by_cid": {
                str(k): v
                for k, v in (wa_in.get("map_workers_by_cid") or {}).items()
                if str(k) in allowed_cids
            },
            "charge_workers_by_cid": {
                str(k): v
                for k, v in (wa_in.get("charge_workers_by_cid") or {}).items()
                if str(k) in allowed_cids
            },
            "busy_workers_by_cid": {
                str(k): v
                for k, v in (wa_in.get("busy_workers_by_cid") or {}).items()
                if str(k) in allowed_cids
            },
            "cancel_workers_by_cid": {
                str(k): v
                for k, v in (wa_in.get("cancel_workers_by_cid") or {}).items()
                if str(k) in allowed_cids
            },
            "duplicate_worker_writes": [
                str(r)
                for r in (wa_in.get("duplicate_worker_writes") or ())
                if str(r) in allowed_rids
            ],
            "duplicate_worker_cancels": [
                str(c)
                for c in (wa_in.get("duplicate_worker_cancels") or ())
                if str(c) in allowed_cids
            ],
            "expected_worker_ids": list(wa_in.get("expected_worker_ids") or ()),
        }

    out: dict[str, Any] = {
        "detail_enabled": samples.get("detail_enabled", True),
        "skip_log": samples.get("skip_log", False),
        "unattributed_charges": 0,
        "busy": busy_out,
        "cancelled": cancelled_out,
        "per_worker": samples.get("per_worker") or {},
    }
    if writes_out is not None:
        out["writes"] = writes_out
    if charges_out is not None:
        out["charges"] = charges_out
    if id_map_out is not None:
        out["request_id_map"] = id_map_out
    if wa_out is not None:
        out["worker_attribution"] = wa_out
    return out


def _filter_counters_for_owners(
    counters_map: Mapping[tuple[str, ...], tuple[int, int]],
    owners_subset: Sequence[tuple[str, int, str]],
) -> dict[tuple[str, ...], tuple[int, int]]:
    users = {u for u, _k, _p in owners_subset}
    keys = {str(k) for _u, k, _p in owners_subset}
    projs = {p for _u, _k, p in owners_subset}
    out: dict[tuple[str, ...], tuple[int, int]] = {}
    for k, v in counters_map.items():
        kind, entity = k[0], k[1]
        if (
            (kind == "user" and entity in users)
            or (kind == "key" and entity in keys)
            or (
                kind == "scope"
                and (entity in projs or any(entity in (f"{p}d:", f"{p}m:") for p in projs))
            )
        ):
            out[k] = v
    return out


def _audit_mixed_response_plans(
    events: Sequence[Mapping[str, Any]] | None,
    *,
    expected_plan: str,
    expected_stream: bool,
    expected_ttft_ms: float | None = None,
) -> tuple[Counter[str], dict[str, Any]]:
    """Verify upstream attempt response_plan tag, stream mode, and actual TTFT separation."""
    plan_issues: Counter[str] = Counter()
    plan_counts: Counter[str] = Counter()
    first_us_vals: list[int] = []
    if events is None:
        return plan_issues, {
            "events": 0,
            "plan_counts": {},
            "upstream_ttft_ms": distribution_ms([]),
        }
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        plan = str(ev.get("response_plan") or "")
        plan_counts[plan or "<none>"] += 1
        if plan != expected_plan:
            plan_issues["response_plan_mismatch"] += 1
        if isinstance(ev.get("stream"), bool) and ev["stream"] != expected_stream:
            plan_issues["response_stream_mode_mismatch"] += 1
        target_ttft = ev.get("target_ttft_ms")
        if (
            expected_ttft_ms is not None
            and isinstance(target_ttft, (int, float))
            and not isinstance(target_ttft, bool)
            and abs(float(target_ttft) - float(expected_ttft_ms)) > 0.5
        ):
            plan_issues["response_plan_ttft_mismatch"] += 1
        fc = _int_or_none(ev.get("first_content_us"))
        if fc is not None and fc >= 0:
            first_us_vals.append(fc)
    return plan_issues, {
        "events": len(events),
        "plan_counts": dict(plan_counts),
        "upstream_ttft_ms": distribution_ms(first_us_vals),
    }


def reconcile_mixed_trial(
    *,
    long_requests: Sequence[Mapping[str, Any]] | None,
    short_requests: Sequence[Mapping[str, Any]] | None,
    logs: Sequence[Mapping[str, Any]] | None,
    samples: Mapping[str, Any] | None,
    owners: Sequence[tuple[str, int, str]] | None,
    before_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    after_counters: Mapping[tuple[str, ...], tuple[int, int]] | None,
    long_contract: UsageContract,
    short_contract: UsageContract,
    long_endpoint_contracts: Mapping[str, UsageContract] | None = None,
    short_endpoint_contracts: Mapping[str, UsageContract] | None = None,
    alias_to_endpoint_id: Mapping[str, str] | None = None,
    allow_hedge_winner: bool = False,
    long_prefix: str,
    short_prefixes: Sequence[str],
    request_probe: str | None = "detail",
    upstream: Sequence[Mapping[str, Any]] | None = None,
    drain_state: Mapping[str, Any] | None = None,
    long_target_ttft_ms: float | None = None,
    short_target_ttft_ms: float | None = None,
    require_drain_evidence: bool = True,
    require_upstream_evidence: bool = True,
    require_probe_evidence: bool = True,
    require_response_plans: bool = True,
) -> dict[str, Any]:
    """Reconcile long streams, short requests, and their combined DB/drain state independently."""
    combined_issues: Counter[str] = Counter()
    combined_missing: list[str] = []

    norm_long = [_normalize_request_row(r) for r in (long_requests or ())]
    norm_short = [_normalize_request_row(r) for r in (short_requests or ())]
    long_ids = {r["bench_id"] for r in norm_long if r["bench_id"]}
    short_ids = {r["bench_id"] for r in norm_short if r["bench_id"]}
    overlap_ids = long_ids & short_ids
    if overlap_ids:
        combined_issues["cross_class_bench_id_collision"] += len(overlap_ids)

    def _is_long_id(cid: str) -> bool:
        return cid.startswith(long_prefix) or cid in long_ids

    def _is_short_id(cid: str) -> bool:
        return any(cid.startswith(p) for p in short_prefixes) or cid in short_ids

    # Global server request_id uniqueness check BEFORE slicing into long vs short (Finding #9).
    raw_logs = list(logs or ()) if logs is not None else None
    long_logs: list[Mapping[str, Any]] | None = [] if raw_logs is not None else None
    short_logs: list[Mapping[str, Any]] | None = [] if raw_logs is not None else None
    orphan_logs = 0
    long_rids: set[str] = set()
    short_rids: set[str] = set()
    seen_global_server_rids: set[str] = set()
    if raw_logs is not None:
        assert long_logs is not None and short_logs is not None
        for row in raw_logs:
            cid = str(row.get("client") or "")
            rid = str(row.get("request_id") or "")
            if require_probe_evidence and rid:
                if rid in seen_global_server_rids:
                    combined_issues["duplicate_server_request_id"] += 1
                else:
                    seen_global_server_rids.add(rid)
            in_l, in_s = _is_long_id(cid), _is_short_id(cid)
            if in_l and not in_s:
                long_logs.append(row)
                if rid:
                    long_rids.add(rid)
            elif in_s and not in_l:
                short_logs.append(row)
                if rid:
                    short_rids.add(rid)
            else:
                orphan_logs += 1
        if orphan_logs > 0:
            combined_issues["unassigned_log_row"] += orphan_logs

    long_upstream: list[Mapping[str, Any]] | None = [] if upstream is not None else None
    short_upstream: list[Mapping[str, Any]] | None = [] if upstream is not None else None
    orphan_upstream = 0
    if upstream is not None:
        assert long_upstream is not None and short_upstream is not None
        for ev in upstream:
            if not isinstance(ev, Mapping):
                combined_issues["invalid_upstream_attempt"] += 1
                continue
            if ev.get("is_probe") is True:
                continue
            cid = str(ev.get("bench_id") or "")
            in_l, in_s = _is_long_id(cid), _is_short_id(cid)
            if in_l and not in_s:
                long_upstream.append(ev)
            elif in_s and not in_l:
                short_upstream.append(ev)
            else:
                orphan_upstream += 1
        if orphan_upstream > 0:
            combined_issues["unassigned_upstream_attempt"] += orphan_upstream

    # Check orphan probe writes/charges/request_id_map entries across the full merged samples.
    sample_map = dict(samples or {}) if samples is not None else None
    if sample_map is not None:
        unattr = _int_or_none(sample_map.get("unattributed_charges")) or 0
        if unattr > 0:
            combined_issues["unattributed_charge"] += unattr
        id_map_raw = sample_map.get("request_id_map")
        if isinstance(id_map_raw, Mapping):
            for cid, rids in id_map_raw.items():
                cid_s = str(cid)
                if isinstance(rids, list):
                    if _is_long_id(cid_s):
                        long_rids.update(str(r) for r in rids)
                    elif _is_short_id(cid_s):
                        short_rids.update(str(r) for r in rids)
                    elif rids:
                        combined_issues["unassigned_request_id_map"] += len(rids)
        cross_rids = long_rids & short_rids
        if cross_rids:
            combined_issues["cross_class_server_request_id_collision"] += len(cross_rids)
        writes_raw = sample_map.get("writes")
        if isinstance(writes_raw, Mapping) and require_probe_evidence and request_probe == "detail":
            known_rids = long_rids | short_rids
            for rid in writes_raw:
                if str(rid) not in known_rids:
                    combined_issues["unexpected_probe_write"] += 1
        charges_raw = sample_map.get("charges")
        if isinstance(charges_raw, Mapping) and request_probe not in ("light", None):
            for cid, chs in charges_raw.items():
                cid_s = str(cid)
                if not (_is_long_id(cid_s) or _is_short_id(cid_s)):
                    cnt = len(chs) if isinstance(chs, (list, tuple)) else 1
                    if cnt > 0:
                        combined_issues["unexpected_probe_charge"] += cnt

    long_samples = _slice_probe_samples(
        sample_map,
        allowed_cids={
            *long_ids,
            *(
                str(c)
                for c in (
                    *(sample_map.get("charges") or {}),
                    *(sample_map.get("request_id_map") or {}),
                    *(sample_map.get("cancelled") or {}),
                )
                if _is_long_id(str(c))
            ),
        }
        if sample_map is not None
        else set(),
        allowed_rids=long_rids,
    )
    short_samples = _slice_probe_samples(
        sample_map,
        allowed_cids={
            *short_ids,
            *(
                str(c)
                for c in (
                    *(sample_map.get("charges") or {}),
                    *(sample_map.get("request_id_map") or {}),
                    *(sample_map.get("cancelled") or {}),
                )
                if _is_short_id(str(c))
            ),
        }
        if sample_map is not None
        else set(),
        allowed_rids=short_rids,
    )

    # Determine whether long & short account/project entities are strictly disjoint.
    owner_list = list(owners or ())
    long_owner_idxs = {r["account"] for r in norm_long if 0 <= r["account"] < len(owner_list)}
    short_owner_idxs = {r["account"] for r in norm_short if 0 <= r["account"] < len(owner_list)}
    long_owners_used = [owner_list[i] for i in sorted(long_owner_idxs)]
    short_owners_used = [owner_list[i] for i in sorted(short_owner_idxs)]
    long_entities = (
        {u for u, _, _ in long_owners_used}
        | {str(k) for _, k, _ in long_owners_used}
        | {p for _, _, p in long_owners_used}
    )
    short_entities = (
        {u for u, _, _ in short_owners_used}
        | {str(k) for _, k, _ in short_owners_used}
        | {p for _, _, p in short_owners_used}
    )
    counters_disjoint = (
        before_counters is not None
        and after_counters is not None
        and not (long_entities & short_entities)
    )

    long_exp_out: dict[str, Any] = {}
    short_exp_out: dict[str, Any] = {}

    long_audit = reconcile_trial(
        requests=long_requests,
        logs=long_logs,
        samples=long_samples,
        owners=owners,
        before_counters=_filter_counters_for_owners(before_counters, long_owners_used)
        if counters_disjoint and before_counters is not None
        else before_counters,
        after_counters=_filter_counters_for_owners(after_counters, long_owners_used)
        if counters_disjoint and after_counters is not None
        else after_counters,
        contract=long_contract,
        endpoint_contracts=long_endpoint_contracts,
        alias_to_endpoint_id=alias_to_endpoint_id,
        allow_hedge_winner=allow_hedge_winner,
        request_probe=request_probe,
        upstream=long_upstream,
        drain_state=None,
        require_drain_evidence=False,
        require_upstream_evidence=require_upstream_evidence and bool(norm_long),
        require_probe_evidence=require_probe_evidence,
        verify_db_counters=counters_disjoint,
        _expected_out=long_exp_out,
    )
    short_audit = reconcile_trial(
        requests=short_requests,
        logs=short_logs,
        samples=short_samples,
        owners=owners,
        before_counters=_filter_counters_for_owners(before_counters, short_owners_used)
        if counters_disjoint and before_counters is not None
        else before_counters,
        after_counters=_filter_counters_for_owners(after_counters, short_owners_used)
        if counters_disjoint and after_counters is not None
        else after_counters,
        contract=short_contract,
        endpoint_contracts=short_endpoint_contracts,
        alias_to_endpoint_id=alias_to_endpoint_id,
        allow_hedge_winner=allow_hedge_winner,
        request_probe=request_probe,
        upstream=short_upstream,
        drain_state=None,
        require_drain_evidence=False,
        require_upstream_evidence=require_upstream_evidence and bool(norm_short),
        require_probe_evidence=require_probe_evidence,
        verify_db_counters=counters_disjoint,
        _expected_out=short_exp_out,
    )

    # Response plan isolation audit on each class's upstream attempt events.
    long_plan_issues, long_plan_stats = _audit_mixed_response_plans(
        long_upstream,
        expected_plan="long",
        expected_stream=True,
        expected_ttft_ms=long_target_ttft_ms,
    )
    short_plan_issues, short_plan_stats = _audit_mixed_response_plans(
        short_upstream,
        expected_plan="short",
        expected_stream=short_contract.frames > 0,
        expected_ttft_ms=short_target_ttft_ms,
    )
    if require_response_plans:
        for k, v in long_plan_issues.items():
            long_audit["issues"][k] = int(long_audit["issues"].get(k, 0)) + v
        for k, v in short_plan_issues.items():
            short_audit["issues"][k] = int(short_audit["issues"].get(k, 0)) + v
        # When both sides are active with clearly distinct configured TTFTs (>= 50ms apart),
        # detect actual upstream latency cross-contamination from measured medians!
        if (
            long_target_ttft_ms is not None
            and short_target_ttft_ms is not None
            and abs(long_target_ttft_ms - short_target_ttft_ms) >= 50.0
            and long_plan_stats["upstream_ttft_ms"]["p50"] is not None
            and short_plan_stats["upstream_ttft_ms"]["p50"] is not None
        ):
            l_p50 = float(long_plan_stats["upstream_ttft_ms"]["p50"])
            s_p50 = float(short_plan_stats["upstream_ttft_ms"]["p50"])
            midpoint = (long_target_ttft_ms + short_target_ttft_ms) / 2.0
            if long_target_ttft_ms > short_target_ttft_ms:
                if l_p50 < midpoint:
                    long_audit["issues"]["ttft_plan_cross_contamination"] = 1
                if s_p50 > midpoint:
                    short_audit["issues"]["ttft_plan_cross_contamination"] = 1
            else:
                if l_p50 > midpoint:
                    long_audit["issues"]["ttft_plan_cross_contamination"] = 1
                if s_p50 < midpoint:
                    short_audit["issues"]["ttft_plan_cross_contamination"] = 1

    if long_audit["issues"]:
        long_audit["accounted"] = False
    if short_audit["issues"]:
        short_audit["accounted"] = False
    long_audit["active_side"] = bool(norm_long)
    short_audit["active_side"] = bool(norm_short)
    long_audit["response_plan"] = long_plan_stats
    short_audit["response_plan"] = short_plan_stats

    # Combined exact DB counter delta verification across ALL accounts/keys/projects.
    before_map = dict(before_counters or {})
    after_map = dict(after_counters or {})
    if before_counters is None or after_counters is None:
        combined_missing.append("missing_account_counters")
    else:
        bucketed = _is_bucketed_counters(before_map, after_map)
        collapsed_deltas, neg_buckets = _counter_summary_by_kind(
            before_map, after_map, bucketed=bucketed
        )
        if neg_buckets > 0:
            combined_issues["negative_counter_delta"] += neg_buckets

        comb_counts: Counter[tuple[str, str]] = Counter(long_exp_out.get("collapsed_counts") or {})
        comb_counts.update(short_exp_out.get("collapsed_counts") or {})
        comb_amounts: Counter[tuple[str, str]] = Counter(
            long_exp_out.get("collapsed_amounts") or {}
        )
        comb_amounts.update(short_exp_out.get("collapsed_amounts") or {})

        comb_b_counts: Counter[tuple[str, str, str]] = Counter(
            long_exp_out.get("bucket_counts") or {}
        )
        comb_b_counts.update(short_exp_out.get("bucket_counts") or {})
        comb_b_amounts: Counter[tuple[str, str, str]] = Counter(
            long_exp_out.get("bucket_amounts") or {}
        )
        comb_b_amounts.update(short_exp_out.get("bucket_amounts") or {})

        all_have_day = bool(long_exp_out.get("all_charges_have_day", True)) and bool(
            short_exp_out.get("all_charges_have_day", True)
        )
        missing_cancel_phase = "missing_cancel_sample_phase" in (
            long_audit.get("missing_evidence") or ()
        ) or "missing_cancel_sample_phase" in (short_audit.get("missing_evidence") or ())
        if not missing_cancel_phase:
            if (
                bucketed
                and all_have_day
                and not long_audit["issues"].get("missing")
                and not short_audit["issues"].get("missing")
            ):
                for bkey in before_map.keys() | after_map.keys() | comb_b_counts.keys():
                    n1, c1 = after_map.get(bkey, (0, 0))
                    n0, c0 = before_map.get(bkey, (0, 0))
                    if (n1 - n0, c1 - c0) != (comb_b_counts[bkey], comb_b_amounts[bkey]):
                        combined_issues[bkey[0] + "_counter"] += 1
            else:
                for ckey in collapsed_deltas.keys() | comb_counts.keys():
                    dn, dc = collapsed_deltas.get(ckey, (0, 0))
                    if (dn, dc) != (comb_counts[ckey], comb_amounts[ckey]):
                        combined_issues[ckey[0] + "_counter"] += 1

        def _comb_delta_sum(kind: str, suffix: str | None = None) -> int:
            return sum(
                dc
                for (k, entity), (_, dc) in collapsed_deltas.items()
                if k == kind and (suffix is None or entity.endswith(suffix))
            )

        charged_micro_usd = _comb_delta_sum("user")
        key_delta_micro_usd = _comb_delta_sum("key")
        scope_daily_delta = _comb_delta_sum("scope", "d:")
        scope_monthly_delta = _comb_delta_sum("scope", "m:")
    if before_counters is None or after_counters is None:
        charged_micro_usd = 0
        key_delta_micro_usd = 0
        scope_daily_delta = 0
        scope_monthly_delta = 0

    expected_micro_usd = int(long_audit["expected_micro_usd"]) + int(
        short_audit["expected_micro_usd"]
    )
    logged_micro_usd = sum(int(log.get("amount") or 0) for log in (raw_logs or ()))
    total_upstream_attempts = int(long_audit["upstream_attempts"]) + int(
        short_audit["upstream_attempts"]
    )

    # Full post-drain resource & queue/ledger verification (reusing exact strict contract).
    reservations_after: int | None = None
    mock_active_after: int | None = None
    upstream_http_acquired: int | None = None
    request_pool_in_use: int | None = None
    if require_drain_evidence:
        if drain_state is None:
            combined_missing.append("missing_drain_state")
        else:
            for field_name, missing_tag in (
                ("reservations_after", "missing_reservations_count"),
                ("progress_reserved", "missing_progress_reserved"),
                ("mock_active_streams", "missing_mock_active_streams"),
                ("upstream_http_acquired", "missing_upstream_http_acquired"),
                ("request_pool_in_use", "missing_request_pool_in_use"),
            ):
                if _int_or_none(drain_state.get(field_name)) is None:
                    combined_missing.append(missing_tag)
            if not isinstance(drain_state.get("ledgers"), list):
                combined_missing.append("missing_ledger_handoff_state")
            if request_probe != "no-log":
                if _bool_or_none(drain_state.get("logs_finished")) is None:
                    combined_missing.append("missing_logs_finished_state")
                lq = drain_state.get("log_queue")
                if not isinstance(lq, Mapping):
                    combined_missing.append("missing_log_queue_state")
                else:
                    for fname in _REQUIRED_LOG_QUEUE_FIELDS:
                        if _int_or_none(lq.get(fname)) is None:
                            combined_missing.append(f"missing_log_queue_{fname}")

    if drain_state is not None:
        reservations_after = _int_or_none(drain_state.get("reservations_after"))
        if reservations_after is not None and reservations_after != 0:
            combined_issues["unsettled_reservations"] += reservations_after
        prog_res = _int_or_none(drain_state.get("progress_reserved"))
        if prog_res is not None and prog_res != 0:
            combined_issues["unsettled_in_memory_reservations"] += prog_res
        mock_active_after = _int_or_none(drain_state.get("mock_active_streams"))
        if mock_active_after is not None and mock_active_after != 0:
            combined_issues["leaked_upstream_streams"] += mock_active_after
        mock_total_reqs = _int_or_none(drain_state.get("mock_total_requests"))
        if require_upstream_evidence and upstream is not None:
            if mock_total_reqs is None:
                combined_missing.append("missing_mock_total_requests")
            elif mock_total_reqs != total_upstream_attempts:
                combined_issues["mock_request_count_mismatch"] += abs(
                    mock_total_reqs - total_upstream_attempts
                )
        upstream_http_acquired = _int_or_none(drain_state.get("upstream_http_acquired"))
        if upstream_http_acquired is not None and upstream_http_acquired != 0:
            combined_issues["leaked_upstream_http_connections"] += upstream_http_acquired
        request_pool_in_use = _int_or_none(drain_state.get("request_pool_in_use"))
        if request_pool_in_use is not None and request_pool_in_use != 0:
            combined_issues["leaked_db_pool_connections"] += request_pool_in_use
        for drop_k in ("mock_dropped_timings", "mock_dropped_events"):
            dv = _int_or_none(drain_state.get(drop_k))
            if dv is not None and dv > 0:
                combined_issues["mock_dropped_events"] += dv
        if drain_state.get("backend_drain_timed_out"):
            combined_issues["drain_timeout"] += 1
        if drain_state.get("logs_finished") is False and request_probe != "no-log":
            combined_issues["unflushed_logs"] += 1
        # Merge per-worker evidence first so missing_active_ledger knows which workers billed!
        active_billing_workers: set[str] = set()
        for pwe_src in (
            long_audit.get("per_worker_evidence"),
            short_audit.get("per_worker_evidence"),
        ):
            if isinstance(pwe_src, Mapping):
                for wid, ev in pwe_src.items():
                    if isinstance(ev, Mapping) and int(ev.get("charges") or 0) > 0:
                        active_billing_workers.add(str(wid))
        wa_map = (
            sample_map.get("worker_attribution")
            if isinstance(sample_map, Mapping)
            and isinstance(sample_map.get("worker_attribution"), Mapping)
            else {}
        )
        for wlist in (wa_map.get("charge_workers_by_cid") or {}).values():
            for w_name in wlist or ():
                active_billing_workers.add(str(w_name))
        charges_present = bool(
            isinstance(sample_map, Mapping)
            and isinstance(sample_map.get("charges"), Mapping)
            and any(bool(v) for v in sample_map["charges"].values())
        )
        ledgers_by_w = drain_state.get("ledgers_by_worker")
        if isinstance(ledgers_by_w, Mapping) and ledgers_by_w:
            for wid, w_ledgers in ledgers_by_w.items():
                if not isinstance(w_ledgers, list):
                    combined_missing.append(f"missing_worker_ledger_state:{wid}")
                    continue
                if not w_ledgers and wid in active_billing_workers:
                    combined_issues["missing_active_ledger"] += 1
                for ledger in w_ledgers:
                    if not (
                        isinstance(ledger, Mapping)
                        and ledger.get("confirmed") is True
                        and ledger.get("finished") is True
                    ):
                        combined_issues["unconfirmed_ledger"] += 1
            if (
                not any(bool(wl) for wl in ledgers_by_w.values() if isinstance(wl, list))
                and not active_billing_workers
                and (expected_micro_usd > 0 or charged_micro_usd > 0 or charges_present)
            ):
                combined_issues["missing_active_ledger"] += 1
        elif isinstance(drain_state.get("ledgers"), list):
            if not drain_state["ledgers"] and (
                expected_micro_usd > 0 or charged_micro_usd > 0 or charges_present
            ):
                combined_issues["missing_active_ledger"] += 1
            for ledger in drain_state["ledgers"]:
                if not (
                    isinstance(ledger, Mapping)
                    and ledger.get("confirmed") is True
                    and ledger.get("finished") is True
                ):
                    combined_issues["unconfirmed_ledger"] += 1
        lq = drain_state.get("log_queue")
        if isinstance(lq, Mapping) and request_probe != "no-log":
            win_drop = _int_or_none(lq.get("dropped_window"))
            post_drop = _int_or_none(lq.get("post_drain_dropped_window"))
            if (win_drop is not None and win_drop > 0) or (post_drop is not None and post_drop > 0):
                combined_issues["log_queue_dropped"] += max(win_drop or 0, post_drop or 0)
            win_fail = _int_or_none(lq.get("failed_window"))
            post_fail = _int_or_none(lq.get("post_drain_failed_window"))
            if (win_fail is not None and win_fail > 0) or (post_fail is not None and post_fail > 0):
                combined_issues["log_queue_failed"] += max(win_fail or 0, post_fail or 0)
            qsize = _int_or_none(lq.get("qsize"))
            if qsize is not None and qsize > 0:
                combined_issues["unflushed_logs"] += qsize

    # Merge per-worker evidence across long and short while preserving None under light/no-log probe (Finding #10).
    combined_pwe: dict[str, dict[str, Any]] | None = None
    combined_wcov: dict[str, Any] | None = None
    l_pwe = long_audit.get("per_worker_evidence")
    s_pwe = short_audit.get("per_worker_evidence")
    if isinstance(l_pwe, Mapping) or isinstance(s_pwe, Mapping):
        combined_pwe = {}
        all_wids = sorted({*(l_pwe or {}), *(s_pwe or {})})
        for wid in all_wids:
            le = (l_pwe or {}).get(wid) or {}
            se = (s_pwe or {}).get(wid) or {}
            l_handled = le.get("handled_requests")
            s_handled = se.get("handled_requests")
            if (
                request_probe in ("light", None)
                or ("handled_requests" in le and l_handled is None)
                or ("handled_requests" in se and s_handled is None)
            ):
                handled_val: int | None = None
            else:
                handled_val = int(l_handled or 0) + int(s_handled or 0)
            combined_pwe[wid] = {
                "worker_id": wid,
                "pid": le.get("pid") or se.get("pid"),
                "planned_requests": int(le.get("planned_requests") or 0)
                + int(se.get("planned_requests") or 0),
                "handled_requests": handled_val,
                "mapped_requests": int(le.get("mapped_requests") or 0)
                + int(se.get("mapped_requests") or 0),
                "writes": int(le.get("writes") or 0) + int(se.get("writes") or 0),
                "charges": int(le.get("charges") or 0) + int(se.get("charges") or 0),
                "cancellations": int(le.get("cancellations") or 0)
                + int(se.get("cancellations") or 0),
                "busy": int(le.get("busy") or 0) + int(se.get("busy") or 0),
                "mismatches": int(le.get("mismatches") or 0) + int(se.get("mismatches") or 0),
            }
        exp_wids = list(
            ((sample_map or {}).get("worker_attribution") or {}).get("expected_worker_ids")
            or all_wids
        )
        active_ws = sorted(
            wid
            for wid, ev in combined_pwe.items()
            if (
                int(ev["handled_requests"] or 0)
                + ev["mapped_requests"]
                + ev["writes"]
                + ev["charges"]
                + ev["cancellations"]
                + ev["busy"]
            )
            > 0
        )
        idle_ws = [wid for wid in exp_wids if wid not in active_ws]
        combined_wcov = {
            "expected_workers": exp_wids,
            "active_workers": active_ws,
            "idle_workers": [] if request_probe in ("light", None) else idle_ws,
            "unknown_workers": idle_ws if request_probe in ("light", None) else [],
            "all_expected_active": (
                None
                if request_probe in ("light", None) and idle_ws
                else (bool(exp_wids) and all(wid in active_ws for wid in exp_wids))
            ),
        }

    # Fold class issues and missing evidence into overall status.
    merged_issues: dict[str, int] = dict(combined_issues)
    for k, v in (long_audit.get("issues") or {}).items():
        merged_issues[f"long:{k}"] = int(merged_issues.get(f"long:{k}", 0)) + int(v)
    for k, v in (short_audit.get("issues") or {}).items():
        merged_issues[f"short:{k}"] = int(merged_issues.get(f"short:{k}", 0)) + int(v)

    merged_missing = list(
        dict.fromkeys(
            [
                *combined_missing,
                *(f"long:{m}" for m in (long_audit.get("missing_evidence") or ())),
                *(f"short:{m}" for m in (short_audit.get("missing_evidence") or ())),
            ]
        )
    )

    if merged_issues or long_audit["accounted"] is False or short_audit["accounted"] is False:
        overall_accounted: bool | None = False
    elif merged_missing or long_audit["accounted"] is None or short_audit["accounted"] is None:
        overall_accounted = None
    else:
        overall_accounted = True

    return {
        "accounted": overall_accounted,
        "counters_disjoint": counters_disjoint,
        "missing_evidence": merged_missing,
        "issues": merged_issues,
        "rows": len(raw_logs or ()),
        "expected_logs": int(long_audit["expected_logs"]) + int(short_audit["expected_logs"]),
        "client_requests": int(long_audit["client_requests"]) + int(short_audit["client_requests"]),
        "client_ok": int(long_audit["client_ok"]) + int(short_audit["client_ok"]),
        "upstream_attempts": total_upstream_attempts,
        "expected_micro_usd": expected_micro_usd,
        "logged_micro_usd": logged_micro_usd,
        "charged_micro_usd": charged_micro_usd,
        "key_delta_micro_usd": key_delta_micro_usd,
        "scope_daily_delta_micro_usd": scope_daily_delta,
        "scope_monthly_delta_micro_usd": scope_monthly_delta,
        "reservations_after": reservations_after,
        "mock_active_after": mock_active_after,
        "upstream_http_acquired_after": upstream_http_acquired,
        "request_pool_in_use_after": request_pool_in_use,
        "per_worker_evidence": combined_pwe,
        "worker_coverage": combined_wcov,
        "long": long_audit,
        "short": short_audit,
        "combined_issues": dict(combined_issues),
    }
