"""Shared in-process benchmark instrumentation for single-worker gateway runs.

Installed once in a disposable loopback benchmark worker to observe auth/gate/log/ledger
progress, per-request charges, pre-admission DatabaseBusyError refusals, cancellation
evidence, and client-to-server request ID mappings without recording payloads or secrets.
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date, timedelta
from functools import wraps
from time import perf_counter_ns, time_ns
from typing import Any

from serving import spend_ledger
from serving.experiments import isolation
from serving.servers import auth
from serving.servers.routers.completions_cost import CostTracker
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.shared_spend import ledger as shared_spend_ledger, mode
from serving.shared_spend.store import SharedSpendStore, quantized_amount
from serving.storage.pools import DatabaseBusyError
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.utils import context


def install(
    app: Any,
    detail: bool,
    skip_log: bool,
    *,
    worker_id: str = "w0",
    generation: int = 1,
) -> None:
    """Capture bounded per-trial samples without recording payloads, identities, or SQL text."""
    from fastapi.responses import JSONResponse

    samples: dict[str, list[int]] = defaultdict(list)
    writes: dict[str, int] = {}
    charges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unattributed_charges = 0
    request_id_map: dict[str, list[str]] = defaultdict(list)
    enqueued: dict[str, int] = {}
    timeline: list[dict[str, Any]] = []
    origin = perf_counter_ns()

    busy: set[str | None] = set()
    cancelled: dict[str, dict[str, Any]] = {}
    busy_handler = app.exception_handlers[DatabaseBusyError]

    async def refused(request: Any, exc: Any) -> Any:
        busy.add(request.headers.get("x-request-id"))
        return await busy_handler(request, exc)

    app.exception_handlers[DatabaseBusyError] = refused

    def time_async(owner: Any, method: str, label: str) -> None:
        original = getattr(owner, method)

        @wraps(original)
        async def timed(*args: Any, **kwargs: Any) -> Any:
            start = perf_counter_ns()
            try:
                return await original(*args, **kwargs)
            finally:
                samples[label].append((perf_counter_ns() - start) // 1000)

        setattr(owner, method, timed)

    if detail:
        time_async(auth, "_authenticate_by_api_key", "auth")
        time_async(auth, "_gate", "gate")
        time_async(spend_ledger.SpendCheck, "reserve", "reserve")
        time_async(PostgresOperationalStore, "increment_user_costs", "local_batch")
        time_async(SharedSpendStore, "settle", "shared_batch")
        time_async(PostgresLogStore, "log_request", "log_write")
        time_async(PostgresLogStore, "log_requests", "log_write")
        original_charge = CostTracker.charge

        @wraps(original_charge)
        def charge(self: Any, **kwargs: Any) -> Any:
            start = perf_counter_ns()
            try:
                return original_charge(self, **kwargs)
            finally:
                samples["charge"].append((perf_counter_ns() - start) // 1000)

        CostTracker.charge = charge  # type: ignore[method-assign]

        def _record_charge_event(
            *,
            user_id: str,
            api_key_id: int | None,
            amount_micro: int,
            day: str | None,
            day_ambiguous: bool = False,
            day_candidates: list[str] | None = None,
        ) -> None:
            nonlocal unattributed_charges
            ctx = context.get() or {}
            cid = ctx.get("client_request_id")
            if cid:
                entry: dict[str, Any] = {
                    "user_id": user_id,
                    "api_key_id": api_key_id,
                    "project_id": ctx.get(context.PROJECT_ID) or None,
                    "day": day,
                    "amount": amount_micro,
                    "request_id": ctx.get("request_id") or None,
                }
                if day_ambiguous:
                    entry["day_ambiguous"] = True
                    if day_candidates:
                        entry["day_candidates"] = day_candidates
                charges[cid].append(entry)
            else:
                unattributed_charges += 1

        orig_local_record = spend_ledger.SpendLedger.record
        adjacent_day_cache: tuple[str, str, str] | None = None

        def _adjacent_utc_days(day_str: str) -> tuple[str, str]:
            nonlocal adjacent_day_cache
            if adjacent_day_cache is not None and adjacent_day_cache[0] == day_str:
                return adjacent_day_cache[1], adjacent_day_cache[2]
            parsed = date.fromisoformat(day_str)
            prev_day = (parsed - timedelta(days=1)).isoformat()
            next_day = (parsed + timedelta(days=1)).isoformat()
            adjacent_day_cache = (day_str, prev_day, next_day)
            return prev_day, next_day

        def _pending_requests(
            pending: Any, user_id: str, api_key_id: int | None, day_str: str, project_id: Any
        ) -> int:
            if not isinstance(pending, dict):
                return 0
            bucket = pending.get((user_id, api_key_id, day_str, project_id))
            return int(bucket.requests) if bucket is not None else 0

        @wraps(orig_local_record)
        def local_record(
            self: Any, user_id: str, cost_usd: Any, *, api_key_id: int | None = None
        ) -> Any:
            ctx = context.get() or {}
            project_id = ctx.get(context.PROJECT_ID) or None
            day_before = spend_ledger.utc_day()
            prev_day, next_day = _adjacent_utc_days(day_before)
            pending = getattr(self, "_pending", None)
            req_before_prev = _pending_requests(
                pending, user_id, api_key_id, day_before, project_id
            )
            req_before_adj = {
                prev_day: _pending_requests(pending, user_id, api_key_id, prev_day, project_id),
                next_day: _pending_requests(pending, user_id, api_key_id, next_day, project_id),
            }
            result = orig_local_record(self, user_id, cost_usd, api_key_id=api_key_id)
            day_after = spend_ledger.utc_day()
            if user_id and cost_usd > 0 and isolation.shadow_run() is None:
                ceiling = spend_ledger.max_request_cost()
                capped = ceiling if cost_usd > ceiling else cost_usd
                counted = spend_ledger.counted_amount(capped)
                resolved_day: str | None = day_before
                ambiguous = False
                if day_before != day_after:
                    # Disambiguate midnight boundary from the real ledger's _pending bucket.
                    req_after_prev = _pending_requests(
                        pending, user_id, api_key_id, day_before, project_id
                    )
                    req_after_next = _pending_requests(
                        pending, user_id, api_key_id, day_after, project_id
                    )
                    req_before_next = req_before_adj.get(day_after, 0)
                    inc_prev = req_after_prev > req_before_prev
                    inc_next = req_after_next > req_before_next
                    if inc_prev and not inc_next:
                        resolved_day = day_before
                    elif inc_next and not inc_prev:
                        resolved_day = day_after
                    else:
                        resolved_day = None
                        ambiguous = True
                _record_charge_event(
                    user_id=user_id,
                    api_key_id=api_key_id,
                    amount_micro=round(float(counted) * 1e6),
                    day=resolved_day,
                    day_ambiguous=ambiguous,
                    day_candidates=[day_before, day_after] if ambiguous else None,
                )
            return result

        spend_ledger.SpendLedger.record = local_record  # type: ignore[method-assign]

        orig_shared_record = shared_spend_ledger.SharedSpendLedger.record

        @wraps(orig_shared_record)
        def shared_record(
            self: Any, user_id: str, cost_usd: Any, *, api_key_id: int | None = None
        ) -> Any:
            ctx = context.get() or {}
            reservation = ctx.get(context.SPEND_RESERVATION)
            day_before = spend_ledger.utc_day()
            res_before = (
                {d: reqs for d, _c, reqs in reservation.charged_by_day()}
                if reservation is not None and hasattr(reservation, "charged_by_day")
                else None
            )
            inc_len_before = (
                len(self._increments) if isinstance(getattr(self, "_increments", None), list) else 0
            )
            result = orig_shared_record(self, user_id, cost_usd, api_key_id=api_key_id)
            day_after = spend_ledger.utc_day()
            if user_id and cost_usd > 0 and isolation.shadow_run() is None:
                ceiling = spend_ledger.max_request_cost()
                capped = ceiling if cost_usd > ceiling else cost_usd
                counted = quantized_amount(capped)
                resolved_day: str | None = day_before
                ambiguous = False
                if day_before != day_after:
                    resolved_day = None
                    if res_before is not None and hasattr(reservation, "charged_by_day"):
                        res_after = {d: reqs for d, _c, reqs in reservation.charged_by_day()}
                        changed = [d for d, r in res_after.items() if r > res_before.get(d, 0)]
                        if len(changed) == 1:
                            resolved_day = changed[0]
                    if (
                        resolved_day is None
                        and isinstance(getattr(self, "_increments", None), list)
                        and len(self._increments) > inc_len_before
                    ):
                        resolved_day = getattr(self._increments[-1], "day", None)
                    if resolved_day is None:
                        ambiguous = True
                _record_charge_event(
                    user_id=user_id,
                    api_key_id=api_key_id,
                    amount_micro=round(float(counted) * 1e6),
                    day=resolved_day,
                    day_ambiguous=ambiguous,
                    day_candidates=[day_before, day_after] if ambiguous else None,
                )
            return result

        shared_spend_ledger.SharedSpendLedger.record = shared_record  # type: ignore[method-assign]
        write = PostgresLogStore.log_request

        async def persist(self: Any, **data: Any) -> Any:
            result = await write(self, **data)
            uid = data["request_id"]
            writes[uid] = time_ns() // 1000
            if uid in enqueued:
                samples["enqueue_to_commit"].append((perf_counter_ns() - enqueued.pop(uid)) // 1000)
            return result

        PostgresLogStore.log_request = persist  # type: ignore[method-assign]
        write_many = PostgresLogStore.log_requests

        async def persist_many(self: Any, rows: Any) -> Any:
            result = await write_many(self, rows)
            committed_us = time_ns() // 1000
            committed_ns = perf_counter_ns()
            for data in rows:
                uid = data["request_id"]
                writes[uid] = committed_us
                if uid in enqueued:
                    samples["enqueue_to_commit"].append((committed_ns - enqueued.pop(uid)) // 1000)
            return result

        PostgresLogStore.log_requests = persist_many  # type: ignore[method-assign]

    schedule = CompletionsLogger.schedule_log

    def enqueue(self: Any, request_id: str, log_data: dict[str, Any]) -> None:
        # Keep only evidence of cancellation and ID mapping, even when persistence is disabled.
        # The synthetic stream consists exclusively of numbered ASCII frames.
        metadata = log_data.get("metadata") or {}
        uid = (
            metadata.get("client_request_id")
            or context.get().get("client_request_id")
            or metadata.get("user_agent")
        )
        if detail and uid and request_id:
            request_id_map[uid].append(request_id)
        status = log_data.get("status_code")
        if status in (499, 504):
            response = log_data.get("response") or {}
            choices = response.get("choices") or [{}]
            message = choices[0].get("message") or {}
            if uid:
                cancelled[uid] = {
                    "status": status,
                    "estimated": bool(metadata.get("usage_estimated")),
                    "usage": bool(log_data.get("usage")),
                    "chars": len(message.get("content") or ""),
                }
        if not skip_log:
            if detail:
                enqueued[request_id] = perf_counter_ns()
            schedule(self, request_id, log_data)

    CompletionsLogger.schedule_log = enqueue  # type: ignore[method-assign]

    @app.post("/__bench__/begin")
    async def begin() -> dict[str, Any]:
        nonlocal origin, unattributed_charges
        origin = perf_counter_ns()
        unattributed_charges = 0
        for collection in (
            samples,
            writes,
            charges,
            request_id_map,
            enqueued,
            timeline,
            busy,
            cancelled,
        ):
            collection.clear()
        return {
            "mode": mode.current(),
            "worker_id": worker_id,
            "pid": os.getpid(),
            "generation": int(generation),
        }

    @app.get("/__bench__/progress")
    async def progress(phase: str = "steady") -> dict[str, Any]:
        reports = spend_ledger.handoff_report()
        pending = app.state.services.completions_logger.pending()
        reserved = sum(
            v[1]
            for ledger in spend_ledger._LEDGERS.values()
            for v in ledger._reserved_users.values()
        )
        reserved += sum(r.get("holdings", {}).get("active", 0) for r in reports)
        point = {
            "worker_id": worker_id,
            "pid": os.getpid(),
            "generation": int(generation),
            "mode": mode.current(),
            "phase": phase,
            "elapsed_ms": (perf_counter_ns() - origin) // 1000000,
            "persisted": len(writes),
            "scheduled": len(writes) + len(enqueued),
            "logs": pending,
            "reserved": reserved,
            "ledgers": reports,
        }
        timeline.append(point)
        return point

    @app.get("/__bench__/samples")
    async def snapshot() -> JSONResponse:
        return JSONResponse(
            {
                "worker_id": worker_id,
                "pid": os.getpid(),
                "generation": int(generation),
                "mode": mode.current(),
                "detail_enabled": detail,
                "skip_log": skip_log,
                "us": samples,
                "writes": writes,
                "charges": charges,
                "unattributed_charges": unattributed_charges,
                "request_id_map": request_id_map,
                "timeline": timeline,
                "busy": [b for b in busy if b],
                "cancelled": cancelled,
            }
        )
