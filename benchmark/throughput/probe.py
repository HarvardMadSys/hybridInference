"""Request-only instrumentation. Installed once in a disposable benchmark worker."""

from collections import defaultdict
from functools import wraps
from time import perf_counter_ns, time_ns

from serving import spend_ledger
from serving.servers import auth
from serving.servers.routers.completions_cost import CostTracker
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.shared_spend import mode
from serving.shared_spend.store import SharedSpendStore
from serving.storage.pools import DatabaseBusyError
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.utils import context


def install(app, detail, skip_log):
    """Capture bounded Phase 1 samples without recording payloads, identities or SQL text."""
    from fastapi.responses import JSONResponse

    samples = defaultdict(list)
    writes = {}
    charges = defaultdict(list)
    enqueued = {}
    timeline = []
    origin = perf_counter_ns()

    busy = set()
    cancelled = {}
    busy_handler = app.exception_handlers[DatabaseBusyError]

    async def refused(request, exc):
        busy.add(request.headers.get("x-request-id"))
        return await busy_handler(request, exc)

    app.exception_handlers[DatabaseBusyError] = refused

    def time_async(owner, method, label):
        original = getattr(owner, method)

        @wraps(original)
        async def timed(*args, **kwargs):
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
        def charge(self, **kwargs):
            start = perf_counter_ns()
            result = original_charge(self, **kwargs)
            samples["charge"].append((perf_counter_ns() - start) // 1000)
            charges[context.get().get("client_request_id")].append(
                [kwargs.get("api_key_id"), round(float(result.charged or 0) * 1e6)]
            )
            return result

        CostTracker.charge = charge
        write = PostgresLogStore.log_request

        async def persist(self, **data):
            result = await write(self, **data)
            uid = data["request_id"]
            writes[uid] = time_ns() // 1000
            if uid in enqueued:
                samples["enqueue_to_commit"].append((perf_counter_ns() - enqueued.pop(uid)) // 1000)
            return result

        PostgresLogStore.log_request = persist
        write_many = PostgresLogStore.log_requests

        async def persist_many(self, rows):
            result = await write_many(self, rows)
            committed_us = time_ns() // 1000
            committed_ns = perf_counter_ns()
            for data in rows:
                uid = data["request_id"]
                writes[uid] = committed_us
                if uid in enqueued:
                    samples["enqueue_to_commit"].append((committed_ns - enqueued.pop(uid)) // 1000)
            return result

        PostgresLogStore.log_requests = persist_many

    schedule = CompletionsLogger.schedule_log

    def enqueue(self, request_id, log_data):
        # Keep only evidence of cancellation, even when persistence is disabled.
        # The synthetic stream consists exclusively of numbered ASCII frames.
        status = log_data.get("status_code")
        if status in (499, 504):
            metadata = log_data.get("metadata") or {}
            response = log_data.get("response") or {}
            choices = response.get("choices") or [{}]
            message = choices[0].get("message") or {}
            uid = metadata.get("client_request_id") or context.get().get("client_request_id")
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

    CompletionsLogger.schedule_log = enqueue

    @app.post("/__bench__/begin")
    async def begin():
        nonlocal origin
        origin = perf_counter_ns()
        for collection in (samples, writes, charges, enqueued, timeline, busy, cancelled):
            collection.clear()
        return {"mode": mode.current()}

    @app.get("/__bench__/progress")
    async def progress():
        reports = spend_ledger.handoff_report()
        pending = app.state.services.completions_logger.pending()
        reserved = sum(
            v[1]
            for ledger in spend_ledger._LEDGERS.values()
            for v in ledger._reserved_users.values()
        )
        reserved += sum(r.get("holdings", {}).get("active", 0) for r in reports)
        point = {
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
    async def snapshot():
        return JSONResponse(
            {
                "us": samples,
                "writes": writes,
                "charges": charges,
                "timeline": timeline,
                "busy": list(busy),
                "cancelled": cancelled,
            }
        )
