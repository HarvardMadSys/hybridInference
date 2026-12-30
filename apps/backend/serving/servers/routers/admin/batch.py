"""Admin endpoints for the per-model batch concurrency caps.

An administrator caps how many batch requests each model runs at once across
the whole deployment: the worker enforces the cap in the query that claims
work (``serving.batch.scheduler``), however many gateway processes run. A model
without a cap of its own takes ``BATCH_MODEL_CONCURRENCY``, set with the other
batch settings in Admin -> Settings -> Batch; a cap of 0 pauses
batch work on the model. Every process reads the caps through
``BatchModelLimits``: the process that serves a write sees it at once, the
others within seconds.

It also gives administrators an overview of every user's batches
(``/admin/batch/jobs``, ``/admin/batch/summary``) and lets them cancel one,
and shows what the batch workers are doing (``/admin/batch/health``) and how
one batch's requests stand (``/admin/batch/jobs/{id}/items``), neither of which
returns what a request sent or was answered.
"""

from __future__ import annotations

import time
from typing import Any, get_args

from fastapi import APIRouter, Depends, HTTPException, Query

from serving.audit import AuditActor, AuditTarget
from serving.batch.config import batch_config
from serving.batch.interactive_load import LOAD_TTL_SECONDS
from serving.batch.renderers import CATEGORIES, FINISHED, PROCESSING_STATUSES
from serving.batch.schemas import BatchStatus
from serving.config.batch_routes import batch_may_use_lab_route, batch_route_paused
from serving.schemas_admin import (
    BatchModelLimitItem,
    ListBatchModelLimitsResponse,
    UpdateBatchModelLimitRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.concurrency import canonical_model_id
from serving.servers.deps import (
    get_admin_audit_actor,
    get_batch_model_limits,
    get_batch_store,
    get_log_store,
    get_operational_store,
    get_services,
    model_router_transition_lock,
    verify_admin_access,
)
from serving.servers.routers.admin._common import is_canonical_model
from serving.servers.routers.files import epoch, require_prompts_readable
from serving.utils.logging import get_logger

router = APIRouter(prefix="/admin")
logger = get_logger(__name__)

#: The statuses a batch shows; the overview filters on these, not the stored ones.
_STATUS_PATTERN = f"^({'|'.join(get_args(BatchStatus))})$"
#: The console's groups of those statuses (``renderers.display_category``),
#: and every finished batch whatever its group.
_CATEGORY_PATTERN = f"^({'|'.join((*CATEGORIES, FINISHED))})$"


def _item(
    model_id: str,
    override: int | None,
    default: int,
    stats: dict[str, int] | None,
) -> BatchModelLimitItem:
    stats = stats or {}
    return BatchModelLimitItem(
        model_id=model_id,
        max_concurrency=override,
        effective_concurrency=default if override is None else override,
        running=int(stats.get("running", 0)),
        queued=int(stats.get("queued", 0)),
    )


@router.get("/batch/models", response_model=ListBatchModelLimitsResponse)
async def list_batch_model_limits(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    batch_store=Depends(get_batch_store),
) -> ListBatchModelLimitsResponse:
    """List each model's batch concurrency cap and the batch requests it holds now.

    Canonical published chat models are listed, and so is any other model that
    still has a cap or open batch requests, such as one taken out of the route
    table while its batches wait.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    from serving.routing_runtime.view import resolve_readonly_routing_snapshot

    default = batch_config().default_model_concurrency
    overrides = await batch_store.list_model_limits()
    stats = await batch_store.model_stats()
    snapshot = resolve_readonly_routing_snapshot(services, getattr(services, "router", None))
    if snapshot is not None:
        model_ids = {
            mid
            for mid, view in snapshot.models.items()
            if view.model_type != "embedding" and view.active_endpoints
        }
    else:
        model_ids = {
            model_id
            for model_id, route in services.router.routes.items()
            if is_canonical_model(model_id, route)
        }
    model_ids.update(overrides, stats)

    return ListBatchModelLimitsResponse(
        default_concurrency=default,
        models=[
            _item(model_id, overrides.get(model_id), default, stats.get(model_id))
            for model_id in sorted(model_ids)
        ],
    )


@router.patch("/batch/models/{model_id:path}", response_model=BatchModelLimitItem)
async def update_batch_model_limit(
    model_id: str,
    payload: UpdateBatchModelLimitRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    services=Depends(get_services),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
    limits=Depends(get_batch_model_limits),
) -> BatchModelLimitItem:
    """Set a model's batch concurrency cap, or clear it (null) to use the default.

    Setting a cap needs a canonical published chat model. Clearing one also
    works for a model that has left the route table with its cap still stored.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")

    from serving.routing_runtime.view import (
        resolve_active_live_routing_table,
        resolve_readonly_model_view,
    )

    new = payload.max_concurrency
    async with model_router_transition_lock(services, model_id):
        active_table = resolve_active_live_routing_table(
            services, getattr(services, "router", None)
        )
        if active_table is not None:
            view = resolve_readonly_model_view(services, model_id, live_table=active_table)
            routed = (
                view is not None
                and view.model_type != "embedding"
                and view.model_id == model_id
                and bool(view.active_endpoints)
            )
        else:
            route = services.router.routes.get(model_id)
            routed = route is not None and is_canonical_model(model_id, route)
        if not routed and new is not None:
            raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
        old = (await batch_store.list_model_limits()).get(model_id)
        if not routed and old is None:
            # Not routed, and no cap to clear.
            raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")

        try:
            if new is None:
                await batch_store.delete_model_limit(model_id)
            else:
                await batch_store.set_model_limit(model_id, new, admin_id)
        finally:
            # Fence stale cap reads even when a committed write reports an
            # ambiguous transport failure.
            if limits is not None:
                limits.invalidate()

        await log_admin_action(
            op_store,
            action="batch.models.update",
            actor=actor,
            target=AuditTarget.model(model_id),
            details={
                "model_id": model_id,
                "old_max_concurrency": old,
                "new_max_concurrency": new,
            },
        )

    stats = await batch_store.model_stats()
    return _item(model_id, new, batch_config().default_model_concurrency, stats.get(model_id))


# -- every user's batches -------------------------------------------------------------


@router.get("/batch/jobs")
async def list_all_batches(
    user_id: str | None = Query(None, description="Only this user's batches"),
    status: str | None = Query(
        None,
        pattern=_STATUS_PATTERN,
        description="Only batches showing this status (the one listed with them)",
    ),
    category: str | None = Query(
        None,
        pattern=_CATEGORY_PATTERN,
        description=(
            "Only batches in this group: processing, completed, issues or cancelled; "
            "or finished, every batch outside processing"
        ),
    ),
    # Up to 500, so the console lists every open batch on one page.
    limit: int = Query(50, ge=1, le=500),
    after: str | None = Query(None),
    _admin_id: str = Depends(verify_admin_access),
    batch_store=Depends(get_batch_store),
) -> dict[str, Any]:
    """Every user's batches, newest first, with counts, tokens and known cost.

    Each batch also carries its owner's ``user_name`` and ``user_email``
    (None for an account without one, or one that no longer exists), and
    ``activity``: for an open batch (one showing a processing status), how its
    open requests stand now (``BatchStore.batch_activity``, with
    ``next_attempt_at`` in epoch seconds and ``models``, the queued and
    deferred requests of each model it has open requests of); None for a
    finished one.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    from serving.servers.routers.batch_console import batch_view

    rows = await batch_store.list_batches(
        user_id=user_id, limit=limit + 1, after=after, status=status, category=category
    )
    data = [batch_view(row) for row in rows[:limit]]
    labels = await batch_store.user_labels([batch["user_id"] for batch in data])
    # A finished batch has no open request to count.
    activity = await batch_store.batch_activity(
        [batch["id"] for batch in data if batch["status"] in PROCESSING_STATUSES]
    )
    for batch in data:
        label = labels.get(batch["user_id"]) or {}
        batch["user_name"] = label.get("user_name")
        batch["user_email"] = label.get("email")
        counts = activity.get(batch["id"])
        batch["activity"] = (
            None
            if counts is None
            else {**counts, "next_attempt_at": epoch(counts["next_attempt_at"])}
        )
    return {
        "object": "list",
        "data": data,
        "has_more": len(rows) > limit,
        "last_id": data[-1]["id"] if data else None,
    }


@router.get("/batch/summary")
async def batch_summary(
    _admin_id: str = Depends(verify_admin_access),
    batch_store=Depends(get_batch_store),
) -> dict[str, Any]:
    """Per-user batch totals: requests by outcome, tokens (cached ones too) and known cost.

    Each user row carries the owner's ``user_name`` and ``email`` as well.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    users = await batch_store.batch_summary()
    for user in users:
        created = user.get("last_created_at")
        user["last_created_at"] = int(created.timestamp()) if created is not None else None
    totals = {
        key: sum(user[key] for user in users)
        for key in (
            "batches",
            "active",
            "requests",
            "completed",
            "failed",
            "cancelled",
            "expired",
            "prompt_tokens",
            "completion_tokens",
            "unknown_cost_attempts",
            "cached_tokens",
            "cache_unrecorded_batches",
        )
    }
    totals["cost_usd"] = sum(user["cost_usd"] for user in users)
    return {"users": users, "totals": totals}


#: How recent a worker's heartbeat must be for the health view to list it
#: idle. An idle worker publishes one about every ten seconds, a busy one every two
#: (the shared interactive load).
HEALTH_SEEN_SECONDS = 30.0

#: The statuses a batch item has.
_ITEM_STATUS_PATTERN = "^(queued|running|completed|failed|cancelled|expired)$"


def _lab_paused(services: Any, model_id: str) -> bool:
    """Whether *model_id*'s batch work waits for a lab machine to be switched back on.

    False when the route table cannot tell: a hint for the console, which must
    never cost the rest of the health view.
    """
    try:
        return bool(batch_route_paused(services, model_id))
    except Exception:
        logger.warning(
            "Could not tell whether model %s waits for a lab machine", model_id, exc_info=True
        )
        return False


def _lab_routes(services: Any, model_id: str) -> bool:
    """Whether *model_id*'s batch work may run on a lab machine.

    Only a lab route batch work may use counts, switched on or not
    (:func:`batch_may_use_lab_route`): one under another router strategy, or
    one its stored choice refuses, never runs it. False when the route table
    cannot tell, as for :func:`_lab_paused`.
    """
    try:
        return bool(batch_may_use_lab_route(services, model_id))
    except Exception:
        logger.warning("Could not tell whether model %s has a lab route", model_id, exc_info=True)
        return False


@router.get("/batch/health")
async def batch_health(
    _admin_id: str = Depends(verify_admin_access),
    services=Depends(get_services),
    batch_store=Depends(get_batch_store),
) -> dict[str, Any]:
    """What batch work is doing now, across the deployment, and why it waits.

    ``models`` lists each model with open batch requests: running, stalled
    (a lease ran out), ready (waiting only for capacity), backing off (waiting
    out a retry), paused (the owner's quota, budget or role), held, and how
    many have failed an attempt already; with its cap, the interactive
    requests in flight that batch work yields to, ``lab_paused`` (it runs
    batch work only on lab machines, which are switched off for it now) and
    ``lab_routes`` (its batch work may run on a lab machine, switched on or
    not).
    ``workers`` lists the batch workers holding requests or seen lately, and
    ``paused`` the paused batches by reason. ``this_worker`` is what only the
    worker of the process answering knows: models it gives no new claims for a
    while (after failures in a row, or while their upstream queues them for
    capacity), and those it probes with one request after such a wait. Nothing
    a request sent or was answered is returned.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    cfg = batch_config()
    health = await batch_store.health(
        seen_seconds=HEALTH_SEEN_SECONDS,
        # Interactive load as the workers count it, so `room` is what they see.
        load_ttl_seconds=LOAD_TTL_SECONDS,
    )
    overrides = await batch_store.list_model_limits()
    default = cfg.default_model_concurrency
    interactive = health.pop("interactive")
    from serving.servers.concurrency import _make_model_view_lookup

    router_exec = getattr(services, "router", None)
    view_lookup = _make_model_view_lookup(services, router_exec)
    embeddings = None if view_lookup is not None else getattr(services, "embedding_adapters", None)
    for row in health["models"]:
        override = overrides.get(row["model_id"])
        row["max_concurrency"] = override
        row["effective_concurrency"] = default if override is None else override
        # Interactive load is published under the canonical id, as the worker
        # reads it (BatchScheduler._canonical): an alias's batch work yields to
        # the traffic of the model it names.
        canonical = (
            canonical_model_id(
                row["model_id"],
                router=router_exec,
                embedding_adapters=embeddings,
                model_view_lookup=view_lookup,
            )
            or row["model_id"]
        )
        row["interactive"] = int(interactive.get(canonical, 0))
        # The batch requests the model may start now, deployment-wide, as a
        # worker sizes its claims (BatchScheduler._top_up, claim_items): the
        # cap, less what interactive traffic takes and the reserve kept for
        # it, less what runs under a live lease. A stalled request takes no
        # room: the next claim takes it back.
        cap = row["effective_concurrency"]
        if cfg.yield_to_interactive:
            cap -= row["interactive"] + cfg.interactive_reserve
        row["room"] = max(0, cap - row["running"])
        # Room or not, a worker claims nothing for the model while its only
        # batch routes are lab routes switched off (BatchScheduler._top_up).
        row["lab_paused"] = _lab_paused(services, canonical)
        # A wait for a GPU may then be a lab machine's batch engine that is not
        # up, not only an on-demand GPU job: the console words it so. Only a
        # lab route batch work may use counts: under another router strategy
        # its engine never takes the model's batch work.
        row["lab_routes"] = _lab_routes(services, canonical)
        row["oldest_ready_at"] = epoch(row["oldest_ready_at"])
        row["next_retry_at"] = epoch(row["next_retry_at"])
    for row in health["workers"]:
        row["lease_expires_at"] = epoch(row["lease_expires_at"])
        row["seen_at"] = epoch(row["seen_at"])
    for row in health["paused"]:
        row["until"] = epoch(row["until"])
    scheduler = getattr(services, "batch_scheduler", None)
    return {
        "generated_at": int(time.time()),
        "enabled": cfg.enabled,
        "default_concurrency": default,
        "yield_to_interactive": cfg.yield_to_interactive,
        "interactive_reserve": cfg.interactive_reserve,
        # Each owner's batch quota by role: how many of their requests one
        # worker runs at a time (0: no cap).
        "role_concurrency": dict(sorted(cfg.role_concurrency.items())),
        **health,
        "this_worker": scheduler.status_snapshot() if scheduler is not None else None,
    }


@router.get("/batch/jobs/{batch_id}/items")
async def admin_batch_items(
    batch_id: str,
    status: str | None = Query(
        None, pattern=_ITEM_STATUS_PATTERN, description="Only items with this status"
    ),
    after: int = Query(0, ge=0, description="The last item id of the previous page"),
    limit: int = Query(50, ge=1, le=200),
    _admin_id: str = Depends(verify_admin_access),
    batch_store=Depends(get_batch_store),
) -> dict[str, Any]:
    """How one batch's requests stand, without what they sent or were answered.

    A page of items in submission order (optionally of one ``status``), each
    with its attempts, the last attempt's error (code, status and message),
    when it is tried next, which worker runs it and until when its lease
    holds, its tokens and cost. The first page (no ``after``) also carries a
    ``breakdown``: the items by status and error code, and every attempt by
    outcome and error code, which counts the retries of requests that
    succeeded in the end. Available whether or not the request log keeps
    prompts, since no content is returned.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    batch = await batch_store.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found")
    page, more = await batch_store.item_diagnostics(
        batch_id, status=status, after=after, limit=limit
    )
    for item in page:
        for key in ("next_attempt_at", "lease_expires_at", "started_at", "completed_at"):
            item[key] = epoch(item[key])
    breakdown = await batch_store.item_breakdown(batch_id) if after == 0 else None
    return {
        "generated_at": int(time.time()),
        "object": "list",
        "data": page,
        "has_more": more,
        "last_id": page[-1]["id"] if page else None,
        "breakdown": breakdown,
    }


#: The most stored JSON (requests, responses and errors) one page of
#: :func:`admin_batch_requests` holds; a page always holds one item at least.
#: A request and a response may each be megabytes, so ``limit`` alone could
#: make one answer hundreds of megabytes. A page cut short still says
#: ``has_more``.
CONTENTS_PAGE_BYTES = 8 * 1024 * 1024


@router.get("/batch/jobs/{batch_id}/requests")
async def admin_batch_requests(
    batch_id: str,
    after: int = Query(0, ge=0, description="The last item id of the previous page"),
    limit: int = Query(25, ge=1, le=100),
    _admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
    log_store=Depends(get_log_store),
) -> dict[str, Any]:
    """A page of one batch's requests with their prompts and answers, for administrators.

    Offered only where the gateway stores prompts and responses in its request
    log (``db_store_full_content``), the setting that already decides whether
    administrators can read request content: where a deployment keeps that
    off, a batch's stored requests stay unreadable here too, although the
    batch needs them to run. A page holds up to ``limit`` items and no more
    than :data:`CONTENTS_PAGE_BYTES` of their stored JSON (one at least).
    Every page that returns stored content is
    audited as ``batch.requests.read`` against the batch's owner, with the
    item ids it returned, before it is returned: a page whose audit row cannot
    be written is not answered. A page with nothing on it returns no content
    and is not audited.
    """
    if batch_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    require_prompts_readable(log_store)
    batch = await batch_store.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found")
    page, more = await batch_store.item_contents(
        batch_id, after=after, limit=limit, max_bytes=CONTENTS_PAGE_BYTES
    )
    if page:
        # Each read that returns content is its own audit row, naming exactly
        # the items it returned (ids are ascending within the batch, so the
        # range and count identify them): a later page is never covered by
        # the audit of an earlier one.
        await log_admin_action(
            op_store,
            action="batch.requests.read",
            actor=actor,
            target=AuditTarget.user(batch["user_id"]),
            details={
                "batch_id": batch_id,
                "after": after,
                "first_item_id": page[0]["id"],
                "last_item_id": page[-1]["id"],
                "items": len(page),
            },
        )
    for item in page:
        item["completed_at"] = epoch(item.get("completed_at"))
    return {
        "object": "list",
        "data": page,
        "has_more": more,
        "last_id": page[-1]["id"] if page else None,
    }


@router.post("/batch/jobs/{batch_id}/cancel")
async def admin_cancel_batch(
    batch_id: str,
    _admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    batch_store=Depends(get_batch_store),
) -> dict[str, Any]:
    """Cancel any user's batch (audited as ``batch.jobs.cancel``).

    The row is written before the cancel, which cannot be taken back, as
    ``files.audited_change`` does: a cancel whose row cannot be written is not
    made.
    """
    if batch_store is None or op_store is None:
        raise HTTPException(status_code=500, detail="Database not configured")
    from serving.servers.routers.batch_console import batch_view

    not_found = HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found")
    batch = await batch_store.get_batch(batch_id)
    if batch is None:
        raise not_found
    # The batch's owner is the affected user, so the row is about them (and
    # their erasure takes it); which batch is in the details.
    target = AuditTarget.user(batch["user_id"])
    await log_admin_action(
        op_store,
        action="batch.jobs.cancel",
        actor=actor,
        target=target,
        details={"batch_id": batch_id},
    )
    row = await batch_store.cancel_batch(batch_id)
    if row is None:
        # Deleted meanwhile.
        await log_admin_action(
            op_store,
            action="batch.jobs.cancel",
            actor=actor,
            target=target,
            details={"batch_id": batch_id, "error": "not made (HTTP 404)"},
            success=False,
        )
        raise not_found
    return batch_view(row)
