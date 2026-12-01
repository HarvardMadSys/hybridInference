"""OpenInfra for administrators: the export, and the history at any spacing.

``GET /admin/openinfra/export``: an administrator's download of the OpenInfra
data. The identities of every host, GPU and engine, the served totals, and the
history of the last ``days`` (1 to 30), as one JSON attachment. ``grain`` is
the spacing of the history's points in seconds, as the page's history takes
it; without it (or with ``auto``) they are the window's own, an hour apart.
More than :data:`~serving.servers.routers.openinfra.MAX_HISTORY_POINTS` points
a series are refused (400); no password is asked, the caller is an
administrator. It answers whether or not the distribution publishes the
``/openinfra`` page, so an administrator can look at what is collected first.

``GET /admin/openinfra/history?hours=&grain=&node=``: the history the public
``GET /public-openinfra/history`` serves, at any spacing it offers, one-second
points included (which the public read refuses), without the password. The same
window, spacing and ``node`` rules apply, and so does the limit of
:data:`~serving.servers.routers.openinfra.MAX_HISTORY_POINTS` points a series
(400). The ``/openinfra`` page reads its chosen spacings here for an
administrator. Sent as ``Cache-Control: private``.
"""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse

from serving.openinfra import config, dashboard
from serving.openinfra.store import history_points
from serving.servers.deps import get_db_logger, verify_admin_access
from serving.servers.routers.openinfra import (
    MAX_HISTORY_POINTS,
    MAX_NODE_ID_LENGTH,
    history_document,
    history_grain_ms,
    history_hours,
    history_ttl,
    require_servable,
)
from serving.utils.logging import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/openinfra", tags=["Admin"])


@router.get("/export")
async def export_openinfra(
    days: float = Query(30, ge=1, le=dashboard.MAX_EXPORT_DAYS),
    grain: str | None = Query(None),
    _admin: str = Depends(verify_admin_access),
    db=Depends(get_db_logger),
) -> Response:
    """The OpenInfra data of the last *days*, one history point per *grain* seconds."""
    grain_ms = history_grain_ms(grain)
    whole_days = dashboard.export_days(days)
    if grain_ms is not None and history_points(whole_days * 24, grain_ms) > MAX_HISTORY_POINTS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"At most {MAX_HISTORY_POINTS} points a series are exported; "
                "ask for fewer days or a coarser grain."
            ),
        )
    if not db or not db.pool:
        raise HTTPException(status_code=503, detail="OpenInfra is temporarily unavailable.")
    try:
        async with (
            db.pool.acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            document = await dashboard.build_export(
                conn,
                whole_days,
                grain=grain_ms,
                retired=config.retired_engines(),
                order=config.engine_order(),
            )
    except Exception:
        logger.warning("openinfra export failed", exc_info=True)
        raise HTTPException(
            status_code=503, detail="OpenInfra is temporarily unavailable."
        ) from None
    stamp = dt.datetime.fromtimestamp(document["exported_at"] / 1000, tz=dt.UTC).date()
    spacing = "" if grain_ms is None else f"-{grain_ms // 1000}s"
    filename = f"openinfra-export-{document['days']}d{spacing}-{stamp.isoformat()}.json"
    return Response(
        content=JSONResponse(document).body,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/history")
async def openinfra_history(
    hours: str | None = Query(None),
    grain: str | None = Query(None),
    node: str = Query(""),
    _admin: str = Depends(verify_admin_access),
    db=Depends(get_db_logger),
) -> Response:
    """The public history, one point per *grain* seconds, for an administrator: no password."""
    if len(node) > MAX_NODE_ID_LENGTH:
        raise HTTPException(status_code=400, detail="node is too long")
    window = history_hours(hours)
    grain_ms = history_grain_ms(grain)
    require_servable(window, grain_ms)
    if not db or not db.pool:
        raise HTTPException(status_code=503, detail="OpenInfra is temporarily unavailable.")
    body = await history_document(db.pool, window, grain_ms, node)
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": f"private, max-age={int(history_ttl(window, grain_ms))}"},
    )
