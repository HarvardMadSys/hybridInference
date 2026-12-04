"""Admin endpoints for the user portraits (:mod:`serving.admin.user_portraits`).

- ``GET/PUT /admin/user-portraits/settings``: turn the sweep on, the daily
  spend that triggers a portrait, how many accounts a day may get one, and an
  optional model for the portraits alone.
- ``GET /admin/user-portraits/runs``: the recent days' sweeps.
- ``GET /admin/user-portraits?day=``: every portrait written for one day,
  riskiest and biggest spenders first.
- ``GET /admin/user-portraits/users/{user_id}``: one account's recent days.
- ``GET /admin/user-portraits/users/{user_id}/days``: every day the account
  has a portrait, in brief: risk, topics, requests and spend.
- ``GET /admin/user-portraits/users/{user_id}/month``: the account's past 30
  days: its numbers and its stored model-written summary
  (:mod:`serving.admin.user_portrait_summaries`).
- ``POST /admin/user-portraits/users/{user_id}/month``: write that summary
  now, from the period's daily portraits; the administrator waits for it.
- ``GET /admin/user-portraits/labels?user_ids=``: the current labels (those of
  the latest portrait) of up to 200 accounts, for the Users list. Labels are
  the model's and separate from user tags.
- ``POST /admin/user-portraits/run``: sweep a day now, in the background.

These are the only routes that read portraits, and every one requires an
administrator: an account never sees its own portrait. Settings changes,
manual runs and written month summaries are recorded in the audit log.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from serving.admin import user_portrait_summaries as summaries, user_portraits as portraits
from serving.audit import AuditActor  # noqa: TC001 (FastAPI reads the annotation)
from serving.schemas_admin import (
    UserLabels,
    UserLabelsResponse,
    UserPortrait,
    UserPortraitDay,
    UserPortraitDaySummary,
    UserPortraitMonth,
    UserPortraitRun,
    UserPortraitRunRequest,
    UserPortraitRunStarted,
    UserPortraitSettings,
    UserPortraitSettingsUpdate,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_db_logger,
    get_operational_store,
    verify_admin_access,
)
from serving.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

#: How far back a manual run may go; ``api_logs`` rarely keeps more.
MAX_RUN_AGE_DAYS = 31
#: A run that started this recently and has not finished is taken as running.
RUNNING_FOR = timedelta(hours=3)

#: Manual runs in flight in this process, kept so they are not collected.
_RUN_TASKS: set[asyncio.Task[Any]] = set()

_RISK_ORDER = "CASE p.risk WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END"

_PORTRAIT_COLUMNS = (
    "p.user_id, u.email, u.user_name, p.day, p.status, p.stats, p.portrait, p.summary, "
    "p.topics, p.labels, p.risk, p.concerns, p.model, p.sampled_requests, p.error, "
    "p.generated_at"
)


def _pool(db_logger):
    if not db_logger or not db_logger.pool:
        raise HTTPException(500, "Database not configured")
    return db_logger.pool


def _portrait(row: Any) -> UserPortrait:
    data = dict(row)
    stats = data.get("stats")
    if isinstance(stats, str):
        try:
            stats = json.loads(stats)
        except json.JSONDecodeError:
            stats = {}
    data["stats"] = stats if isinstance(stats, dict) else {}
    data["topics"] = list(data.get("topics") or [])
    data["labels"] = list(data.get("labels") or [])
    return UserPortrait.model_validate(data)


async def _settings(conn) -> UserPortraitSettings:
    config = await portraits.load_config(conn)
    api_key, model = await portraits._analysis_provider(conn, config)
    return UserPortraitSettings(
        enabled=config.enabled,
        min_daily_cost=config.min_daily_cost,
        max_users=config.max_users,
        model_override=config.model_override,
        effective_model=model,
        api_key_configured=bool(api_key),
    )


@router.get("/user-portraits/settings", response_model=UserPortraitSettings)
async def get_user_portrait_settings(
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> UserPortraitSettings:
    """Return the scan's settings and the model it would use."""
    async with _pool(db_logger).acquire() as conn:
        return await _settings(conn)


@router.put("/user-portraits/settings", response_model=UserPortraitSettings)
async def update_user_portrait_settings(
    payload: UserPortraitSettingsUpdate,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    db_logger=Depends(get_db_logger),
    op_store=Depends(get_operational_store),
) -> UserPortraitSettings:
    """Change the scan's settings; an omitted field is kept."""
    if not op_store:
        raise HTTPException(500, "Database not configured")
    rows: list[tuple[str, str, str]] = []
    if payload.enabled is not None:
        rows.append((portraits.SETTING_ENABLED, "true" if payload.enabled else "false", "bool"))
    if payload.min_daily_cost is not None:
        rows.append((portraits.SETTING_MIN_COST, str(payload.min_daily_cost), "float"))
    if payload.max_users is not None:
        rows.append((portraits.SETTING_MAX_USERS, str(payload.max_users), "int"))
    clear_model = payload.model_override is not None and not payload.model_override.strip()
    if payload.model_override is not None and not clear_model:
        rows.append((portraits.SETTING_MODEL, payload.model_override.strip(), "str"))
    if rows:
        await op_store.set_settings(rows, admin_id)
    if clear_model:
        await op_store.delete_setting(portraits.SETTING_MODEL)

    await log_admin_action(
        op_store,
        action="user_portraits_settings_update",
        details=payload.model_dump(exclude_none=True),
        actor=actor,
    )
    async with _pool(db_logger).acquire() as conn:
        return await _settings(conn)


@router.get("/user-portraits/runs", response_model=list[UserPortraitRun])
async def list_user_portrait_runs(
    limit: int = Query(30, ge=1, le=120),
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> list[UserPortraitRun]:
    """The most recent days' sweeps, newest first."""
    async with _pool(db_logger).acquire() as conn:
        rows = await conn.fetch(
            "SELECT day, started_at, finished_at, users_total, users_done, users_failed, "
            "triggered_by, error FROM user_portrait_runs ORDER BY day DESC LIMIT $1",
            limit,
        )
    return [UserPortraitRun.model_validate(dict(row)) for row in rows]


@router.get("/user-portraits", response_model=UserPortraitDay)
async def list_user_portraits(
    day: date | None = Query(None, description="UTC day; defaults to the latest scanned day"),
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> UserPortraitDay:
    """Every portrait of one day: riskiest first, then the biggest spenders."""
    async with _pool(db_logger).acquire() as conn:
        if day is None:
            day = await conn.fetchval(
                "SELECT GREATEST((SELECT max(day) FROM user_portraits), "
                "(SELECT max(day) FROM user_portrait_runs))"
            )
        if day is None:
            day = datetime.now(UTC).date()
        run = await conn.fetchrow(
            "SELECT day, started_at, finished_at, users_total, users_done, users_failed, "
            "triggered_by, error FROM user_portrait_runs WHERE day = $1",
            day,
        )
        rows = await conn.fetch(
            f"SELECT {_PORTRAIT_COLUMNS} FROM user_portraits p "
            "JOIN users u ON u.id = p.user_id WHERE p.day = $1 "
            f"ORDER BY {_RISK_ORDER}, COALESCE((p.stats->>'cost_usd')::float8, 0) DESC, p.user_id",
            day,
        )
    return UserPortraitDay(
        day=day,
        run=UserPortraitRun.model_validate(dict(run)) if run else None,
        portraits=[_portrait(row) for row in rows],
    )


@router.get("/user-portraits/users/{user_id}", response_model=list[UserPortrait])
async def list_user_portrait_history(
    user_id: str,
    limit: int = Query(14, ge=1, le=90),
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> list[UserPortrait]:
    """One account's portraits, newest day first."""
    async with _pool(db_logger).acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_PORTRAIT_COLUMNS} FROM user_portraits p "
            "JOIN users u ON u.id = p.user_id WHERE p.user_id = $1 "
            "ORDER BY p.day DESC LIMIT $2",
            user_id,
            limit,
        )
    return [_portrait(row) for row in rows]


#: The most days the brief day list returns: years of daily portraits.
MAX_SUMMARY_DAYS = 1000


@router.get("/user-portraits/users/{user_id}/days", response_model=list[UserPortraitDaySummary])
async def list_user_portrait_days(
    user_id: str,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> list[UserPortraitDaySummary]:
    """Every day the account has a portrait, newest first, without the texts."""
    async with _pool(db_logger).acquire() as conn:
        rows = await conn.fetch(
            "SELECT day, status, risk, topics, "
            "COALESCE((stats->>'requests')::bigint, 0) AS requests, "
            "COALESCE((stats->>'cost_usd')::float8, 0) AS cost_usd "
            "FROM user_portraits WHERE user_id = $1 ORDER BY day DESC LIMIT $2",
            user_id,
            MAX_SUMMARY_DAYS,
        )
    return [
        UserPortraitDaySummary.model_validate({**dict(row), "topics": list(row["topics"] or [])})
        for row in rows
    ]


@router.get("/user-portraits/users/{user_id}/month", response_model=UserPortraitMonth)
async def get_user_portrait_month(
    user_id: str,
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> UserPortraitMonth:
    """The account's past 30 UTC days: its numbers, and its summary if one was written."""
    async with _pool(db_logger).acquire() as conn:
        view = await summaries.month_view(conn, user_id, datetime.now(UTC).date())
    return UserPortraitMonth.model_validate(view)


@router.post("/user-portraits/users/{user_id}/month", response_model=UserPortraitMonth)
async def write_user_portrait_month(
    user_id: str,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    db_logger=Depends(get_db_logger),
) -> UserPortraitMonth:
    """Write the account's month summary now, from the period's daily portraits.

    Works whether or not the sweep is on. The analysis model reads the daily
    portraits (not the account's requests); its answer replaces the earlier
    summary. A failed call keeps the earlier one.
    """
    pool = _pool(db_logger)
    today = datetime.now(UTC).date()
    async with pool.acquire() as conn:
        try:
            request = await summaries.prepare_summary(conn, user_id, today)
        except portraits.PortraitsUnavailable as exc:
            raise HTTPException(
                400,
                "No analysis API key configured. Portraits are written through this gateway, "
                "so add one of its own API keys in Admin → Settings → Usage Insights.",
            ) from exc
        except summaries.NothingToSummarize as exc:
            raise HTTPException(400, str(exc)) from exc

    # Recorded before the call: the portraits go to the model whatever it answers.
    await log_admin_action(
        db_logger,
        action="user_portraits_month_summary",
        target_user_id=user_id,
        details={
            "period_start": request.period_start.isoformat(),
            "period_end": request.period_end.isoformat(),
            "days": request.days,
            "model": request.model,
        },
        actor=actor,
    )
    try:
        await summaries.write_summary(pool, request, generated_by=admin_id)
    except ValueError as exc:
        raise HTTPException(502, f"The summary could not be written: {exc}.") from exc
    async with pool.acquire() as conn:
        view = await summaries.month_view(conn, user_id, today)
    return UserPortraitMonth.model_validate(view)


#: Accounts one labels request may ask for, as the other bulk Users endpoints.
MAX_LABEL_USERS = 200


@router.get("/user-portraits/labels", response_model=UserLabelsResponse)
async def list_user_labels(
    user_ids: list[str] = Query(..., description="Account ids, at most 200"),
    _admin_id: str = Depends(verify_admin_access),
    db_logger=Depends(get_db_logger),
) -> UserLabelsResponse:
    """The current labels of each account asked for: those of its latest portrait."""
    ids = list(dict.fromkeys(user_ids))
    if len(ids) > MAX_LABEL_USERS:
        raise HTTPException(400, f"At most {MAX_LABEL_USERS} user_ids per request.")
    async with _pool(db_logger).acquire() as conn:
        rows = await conn.fetch(
            "SELECT DISTINCT ON (user_id) user_id, labels, day FROM user_portraits "
            "WHERE user_id = ANY($1::text[]) AND status = 'ok' "
            "ORDER BY user_id, day DESC",
            ids,
        )
    return UserLabelsResponse(
        labels={
            row["user_id"]: UserLabels(labels=list(row["labels"] or []), day=row["day"])
            for row in rows
        }
    )


async def _run_in_background(pool, day: date, triggered_by: str, force: bool) -> None:
    try:
        result = await portraits.run_day(pool, day, triggered_by=triggered_by, force=force)
        if result is None:
            logger.info("user_portraits: manual run of %s skipped, another run holds the lock", day)
    except portraits.PortraitsUnavailable as exc:
        logger.warning("user_portraits: manual run of %s: %s", day, exc)
    except Exception:
        logger.exception("user_portraits: manual run of %s failed", day)


@router.post("/user-portraits/run", response_model=UserPortraitRunStarted, status_code=202)
async def run_user_portraits(
    payload: UserPortraitRunRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    db_logger=Depends(get_db_logger),
) -> UserPortraitRunStarted:
    """Sweep one day now. Runs in the background; poll the day for progress.

    Works whether or not the sweep is on. The accounts over the spend line
    that day without a portrait, or whose attempts failed, are portrayed;
    ``force`` writes the portrayed ones again too.
    """
    pool = _pool(db_logger)
    today = datetime.now(UTC).date()
    day = payload.day or today
    if day > today:
        raise HTTPException(400, "That day has not started yet.")
    if day < today - timedelta(days=MAX_RUN_AGE_DAYS):
        raise HTTPException(400, f"Only the last {MAX_RUN_AGE_DAYS} days can be scanned.")

    async with pool.acquire() as conn:
        config = await portraits.load_config(conn)
        api_key, _model = await portraits._analysis_provider(conn, config)
        if not api_key:
            raise HTTPException(
                400,
                "No analysis API key configured. Portraits are written through this gateway, "
                "so add one of its own API keys in Admin → Settings → Usage Insights.",
            )
        running = await conn.fetchval(
            "SELECT day FROM user_portrait_runs WHERE finished_at IS NULL "
            "AND started_at > NOW() - $1::interval ORDER BY started_at DESC LIMIT 1",
            RUNNING_FOR,
        )
    if running is not None:
        raise HTTPException(409, f"A sweep of {running.isoformat()} is still running.")

    await log_admin_action(
        db_logger,
        action="user_portraits_run",
        details={"day": day.isoformat(), "force": payload.force},
        actor=actor,
    )
    task = asyncio.create_task(_run_in_background(pool, day, admin_id, payload.force))
    _RUN_TASKS.add(task)
    task.add_done_callback(_RUN_TASKS.discard)
    return UserPortraitRunStarted(day=day, started=True)
