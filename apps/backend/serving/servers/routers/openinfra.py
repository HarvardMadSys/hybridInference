"""OpenInfra's HTTP surface: the reporters' ingest and the public page's three reads.

- ``POST /internal/openinfra/ingest``: one host's snapshot from its reporter
  (:mod:`serving.openinfra.wire`), with ``Authorization: Bearer <token>`` (or
  ``x-ingest-token``) carrying ``OPENINFRA_INGEST_TOKEN``. 404 while the token
  is unset: a deployment that does not collect has no ingest endpoint. The
  answer is 200 once the snapshot is committed; a reporter that gets anything
  else sends its next snapshot as usual.
- ``GET /public-openinfra``: the dashboard document
  (:func:`serving.openinfra.dashboard.build_dashboard`).
- ``GET /public-openinfra/history?hours=2&grain=&node=``: the time series of
  the last ``hours``, rounded up to one of :data:`HISTORY_WINDOWS`, for every
  host or one that has reported (any other ``node`` answers 404). ``grain`` is
  the spacing of the points in seconds, one of
  :data:`serving.openinfra.store.HISTORY_GRAIN_CHOICES`; without it (or with
  ``auto``) the window has its own. One-second points
  (:data:`ADMIN_HISTORY_GRAINS`) are an administrator's only: here they
  answer 403, and ``GET /admin/openinfra/history`` serves them.
- ``GET /public-openinfra/requests?engine=``: every request event kept for
  one engine (:func:`serving.openinfra.dashboard.build_requests`), of which
  the dashboard lists only the newest; 404 for an engine that has not
  reported, or a retired one. ``engine`` is the id the dashboard gives it:
  for an engine named by an address, its alias, never the address
  (:func:`serving.openinfra.dashboard.public_engine_ids`).

The reads are unauthenticated and serve only what the page shows, but answer
404 unless the distribution publishes OpenInfra (``features.openinfra``). None
of them names an engine by an address: one whose id, name or model looks like
one is named by its alias (:class:`serving.openinfra.dashboard.PublicNames`).
Each document is computed at most once per :data:`DASHBOARD_TTL_SEC`, or for a
history window the spacing of its points up to :data:`HISTORY_TTL_SEC`
(:func:`history_ttl`), per distinct request, whoever asks and however often,
and callers arriving meanwhile share the read; browsers and the edge may reuse
it as long. The distinct requests are few by construction: a fixed set of
windows and spacings times the hosts that exist, and the engines that exist for
the request lists, so no caller can make every request miss.

Computing a history takes a turn, an administrator's included
(:func:`serving.storage.pools.openinfra_history_turn`), so that however many are
asked for at once the rest of the gateway keeps its database connections. One
that gets no turn in time is answered 503 with ``Retry-After``.

**Fine histories.** A window and spacing of more than
:data:`FREE_HISTORY_POINTS` points a series (five-second points over more
than ten hours, ten-second ones over more than twenty) is served only to a
reader who presents ``OPENINFRA_HISTORY_PASSWORD`` in ``X-OpenInfra-Password``: 401
without it or with another, 403 while the deployment has set none. A wrong one
counts against the reader's source as a wrong API key does, and a blocked
source is answered 429 before the password is compared
(:mod:`serving.utils.shared_secrets`). It is reused for
:data:`HISTORY_TTL_SEC` and marked ``private``, so no shared cache hands it to a
reader without the password. More than :data:`MAX_HISTORY_POINTS` points a
series are never served (400).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status

from serving.openinfra import config, dashboard
from serving.openinfra.store import (
    HISTORY_GRAIN_CHOICES,
    SnapshotWrite,
    history_grain,
    history_points,
)
from serving.openinfra.wire import IngestError, parse_snapshot
from serving.servers.deps import get_db_pool
from serving.servers.request_body import read_bounded_body
from serving.servers.routers.internal_auth import error, refuse_blocked_source
from serving.storage.pools import DatabaseBusyError, openinfra_history_turn
from serving.utils import shared_secrets
from serving.utils.bearer import bearer_token
from serving.utils.logging import get_logger
from serving.utils.single_flight import SingleFlightCache

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)

router = APIRouter()

#: Largest snapshot accepted. A flush is a few tens of kilobytes; raw
#: Prometheus text from a large engine is the bulk of anything bigger.
MAX_BODY_BYTES = 2 * 1024 * 1024
#: Budget for receiving a snapshot.
BODY_READ_TIMEOUT_SEC = 10.0
#: How long the dashboard document is reused. Reporters flush every second.
DASHBOARD_TTL_SEC = 5.0
#: The longest a history document is reused; one whose points are closer
#: together is reused for the spacing of its points.
HISTORY_TTL_SEC = 30.0
#: The longest ``node`` a history request may name, and ``engine`` a requests one.
MAX_NODE_ID_LENGTH = 200
#: How long an engine's request list is reused: as long as the dashboard,
#: which lists the newest of the same events.
REQUESTS_TTL_SEC = DASHBOARD_TTL_SEC
#: The windows history is served at, in hours. A request for any other gets
#: the next longer one, so the page's 2 h, 24 h and 7 d are served as asked.
HISTORY_WINDOWS: tuple[float, ...] = (0.25, 0.5, 1.0, 2.0, 3.0, 6.0, 12.0, 24.0, 48.0, 72.0, 168.0)


#: The points a series may have in a history anyone may read: five-second
#: points over ten hours. A finer history needs the password.
FREE_HISTORY_POINTS = 7_200
#: The spacings (ms) the public history never serves, whatever the window or
#: password: one-second points are an administrator's, through
#: ``GET /admin/openinfra/history``.
ADMIN_HISTORY_GRAINS: frozenset[int] = frozenset({1_000})
#: The points a series may have at all: one-second points over a day.
MAX_HISTORY_POINTS = 86_400
#: The header a reader presents ``OPENINFRA_HISTORY_PASSWORD`` in.
PASSWORD_HEADER = "X-OpenInfra-Password"
#: Fine histories kept in memory per window and spacing: each is large.
_FINE_HISTORY_ENTRIES = 2


def needs_password(window: float, grain: int | None) -> bool:
    """Whether the history of a *window* (hours) at *grain* ms is a fine one."""
    return grain is not None and history_points(window, grain) > FREE_HISTORY_POINTS


def history_ttl(window: float, grain: int | None = None) -> float:
    """How long the history of a *window* (hours) is reused: its points' spacing, up to 30 s.

    The spacing is *grain* (ms) when one was asked for, else the window's own.
    A fine history is reused for the whole 30 s: it is the costly one.
    """
    if needs_password(window, grain):
        return HISTORY_TTL_SEC
    return min(HISTORY_TTL_SEC, (grain or history_grain(window)) / 1000)


_DASHBOARDS: SingleFlightCache[bytes] = SingleFlightCache(DASHBOARD_TTL_SEC, max_entries=4)
#: One cache per window and spacing (``None``: the window's own), as each is
#: reused for its own time.
_HISTORIES: dict[tuple[float, int | None], SingleFlightCache[bytes]] = {
    (window, grain): SingleFlightCache(
        history_ttl(window, grain),
        max_entries=_FINE_HISTORY_ENTRIES if needs_password(window, grain) else 64,
    )
    for window in HISTORY_WINDOWS
    for grain in (None, *HISTORY_GRAIN_CHOICES)
    if grain is None or history_points(window, grain) <= MAX_HISTORY_POINTS
}
#: One engine's request list, by its stored id. Only engines that reported get
#: here (:data:`_KNOWN_ENGINES`), so no caller can make every request miss.
_REQUESTS: SingleFlightCache[bytes | None] = SingleFlightCache(REQUESTS_TTL_SEC, max_entries=64)
#: The stored ids of the engines that have reported, by the id the page knows
#: each by, for resolving a requests ``engine``.
_KNOWN_ENGINES: SingleFlightCache[Mapping[str, str]] = SingleFlightCache(
    REQUESTS_TTL_SEC, max_entries=4
)
#: The ids of the hosts that have reported, for checking a history ``node``.
_KNOWN_NODES: SingleFlightCache[frozenset[str]] = SingleFlightCache(HISTORY_TTL_SEC, max_entries=4)

_UNAVAILABLE = "OpenInfra is temporarily unavailable."


def clear_caches() -> None:
    """Forget every document computed so far."""
    _DASHBOARDS.clear()
    for cache in _HISTORIES.values():
        cache.clear()
    _KNOWN_NODES.clear()
    _REQUESTS.clear()
    _KNOWN_ENGINES.clear()


def _require_published(pool: Any) -> None:
    """Check that the distribution publishes OpenInfra and its database is ready.

    Raises:
        HTTPException: 404 unless the distribution publishes OpenInfra, 503
            without a database.
    """
    if not config.published():
        raise HTTPException(status_code=404, detail="Not Found")
    if pool is None:
        raise HTTPException(status_code=503, detail=_UNAVAILABLE)


#: The encoder of ``JSONResponse``, so a document reads the same either way.
_encode = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode
#: The items of a list encoded in one step, a few milliseconds of points.
_RENDER_SLICE = 500


async def render_document(document: dict[str, Any]) -> bytes:
    """The body ``JSONResponse(document)`` has, encoded in steps the event loop runs between.

    A fine history is a hundred megabytes, which takes seconds to encode. A
    thread would not free the loop: the encoder holds the GIL throughout.

    Raises:
        ValueError: The document holds a NaN or an infinity.
    """
    parts: list[bytes] = []
    await _render_into(parts, document)
    # Joining bytes, unlike encoding, releases the GIL.
    return await asyncio.to_thread(b"".join, parts)


async def _render_into(parts: list[bytes], value: Any) -> None:
    if isinstance(value, dict):
        parts.append(b"{")
        for i, (key, item) in enumerate(value.items()):
            parts.append(f"{',' if i else ''}{_encode(key)}:".encode())
            await _render_into(parts, item)
        parts.append(b"}")
    elif isinstance(value, list):
        parts.append(b"[")
        for start in range(0, len(value), _RENDER_SLICE):
            items = _encode(value[start : start + _RENDER_SLICE])[1:-1]
            parts.append(f"{',' if start else ''}{items}".encode())
            await asyncio.sleep(0)
        parts.append(b"]")
    else:
        parts.append(_encode(value).encode())


def _json_response(body: bytes, ttl: float, *, shared: bool = True) -> Response:
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": f"{'public' if shared else 'private'}, max-age={int(ttl)}"},
    )


async def _read(pool: Any, build: Any) -> bytes | None:
    """Build a document in one read-only snapshot of the tables, rendered once.

    Rendered with the connection back in the pool: a large history takes
    seconds. ``None`` when *build* finds nothing.
    """
    async with (
        pool.acquire() as conn,
        conn.transaction(isolation="repeatable_read", readonly=True),
    ):
        document = await build(conn)
    return None if document is None else await render_document(document)


@router.get("/public-openinfra")
async def get_dashboard(pool=Depends(get_db_pool)) -> Response:
    """The current state of the fleet, its served totals and recent requests."""
    _require_published(pool)
    retired, order = config.retired_engines(), config.engine_order()

    async def compute() -> bytes:
        return await _read(
            pool, lambda c: dashboard.build_dashboard(c, retired=retired, order=order)
        )

    try:
        body = await _DASHBOARDS.get((pool, retired, order), compute)
    except Exception:
        logger.warning("openinfra dashboard read failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE) from None
    return _json_response(body, DASHBOARD_TTL_SEC)


def history_hours(raw: str | None) -> float:
    """The window a ``hours`` parameter is served: the shortest of :data:`HISTORY_WINDOWS` it fits.

    Anything unreadable is the default two hours, as the original Worker had it.
    """
    try:
        hours = float(raw) if raw is not None else dashboard.DEFAULT_HISTORY_HOURS
    except ValueError:
        hours = dashboard.DEFAULT_HISTORY_HOURS
    if not math.isfinite(hours):
        hours = dashboard.DEFAULT_HISTORY_HOURS
    hours = dashboard.clamp_hours(hours)
    return next(window for window in HISTORY_WINDOWS if window >= hours)


def history_grain_ms(raw: str | None) -> int | None:
    """The spacing a ``grain`` parameter (seconds) asks for, in ms; ``None`` for the window's own.

    Raises:
        HTTPException: 400 for anything but ``auto`` or one of
            :data:`serving.openinfra.store.HISTORY_GRAIN_CHOICES`.
    """
    if raw is None or raw.strip().lower() in ("", "auto"):
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    grain = int(seconds * 1000) if math.isfinite(seconds) else 0
    if grain not in HISTORY_GRAIN_CHOICES or grain != seconds * 1000:
        offered = ", ".join(str(choice // 1000) for choice in HISTORY_GRAIN_CHOICES)
        raise HTTPException(status_code=400, detail=f"grain is auto or one of {offered} (seconds).")
    return grain


def require_servable(window: float, grain: int | None) -> None:
    """Refuse a history of more than :data:`MAX_HISTORY_POINTS` points a series, to anyone.

    Raises:
        HTTPException: 400 past :data:`MAX_HISTORY_POINTS`.
    """
    if grain is not None and history_points(window, grain) > MAX_HISTORY_POINTS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"At most {MAX_HISTORY_POINTS} points a series are served; "
                "ask for a shorter window or a coarser grain."
            ),
        )


async def require_history_access(
    request: Request, window: float, grain: int | None, presented: str | None
) -> None:
    """Admit a public history of *window* hours at *grain* ms, by the password when it is a fine one.

    The password is a shared secret (:mod:`serving.utils.shared_secrets`): a
    wrong one counts against the caller's source, as a wrong API key does, and
    a source blocked for too many is refused before it is compared. A missing
    one is not counted: the page asks once without it when a shared link opens
    a fine history, and that request guessed nothing.

    Raises:
        HTTPException: 400 past :data:`MAX_HISTORY_POINTS`; 403 for a spacing
            only an administrator reads (:data:`ADMIN_HISTORY_GRAINS`); for a
            fine history, 403 while no password is configured, 429 while the
            source is blocked, and 401 when the one presented is absent or
            wrong.
    """
    if grain is None:
        return
    require_servable(window, grain)
    if grain in ADMIN_HISTORY_GRAINS:
        raise error(
            status.HTTP_403_FORBIDDEN,
            "openinfra_admin_only",
            "One-second points are served to administrators only.",
        )
    if not needs_password(window, grain):
        return
    expected = config.history_password()
    if not expected:
        raise error(
            status.HTTP_403_FORBIDDEN,
            "openinfra_fine_history_off",
            "This deployment does not serve a history this fine.",
        )
    await refuse_blocked_source(request)
    # As bytes: compare_digest refuses two str with non-ASCII characters.
    if not presented or not hmac.compare_digest(presented.encode(), expected.encode()):
        if presented:
            await shared_secrets.record_wrong_secret(request, config.HISTORY_PASSWORD)
        raise error(
            status.HTTP_401_UNAUTHORIZED,
            "openinfra_password_required",
            "A history this fine needs the OpenInfra password.",
        )


async def _load_known_nodes(pool: Any) -> frozenset[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM openinfra_nodes")
    return frozenset(row["id"] for row in rows)


@router.get("/public-openinfra/history")
async def get_history(
    request: Request,
    hours: str | None = Query(None),
    grain: str | None = Query(None),
    node: str = Query(""),
    password: str | None = Header(None, alias=PASSWORD_HEADER),
    pool=Depends(get_db_pool),
) -> Response:
    """Time series for every host, GPU and engine (or one host's) over the last *hours*.

    One point per *grain* seconds, or at the window's own spacing without it.
    """
    _require_published(pool)
    if len(node) > MAX_NODE_ID_LENGTH:
        raise HTTPException(status_code=400, detail="node is too long")
    window = history_hours(hours)
    grain_ms = history_grain_ms(grain)
    await require_history_access(request, window, grain_ms, password)
    body = await history_document(pool, window, grain_ms, node)
    return _json_response(
        body, history_ttl(window, grain_ms), shared=not needs_password(window, grain_ms)
    )


async def history_document(pool: Any, window: float, grain_ms: int | None, node: str) -> bytes:
    """The rendered history of *window* hours at *grain_ms* for *node* ('' for every host).

    Shared by the public read and the administrator's, once each has admitted
    the caller: both are served from the same caches.

    Raises:
        DatabaseBusyError: It got no turn in time (503 with ``Retry-After``).
        HTTPException: 404 for a *node* that never reported, 503 when the
            database cannot be read.
    """
    if node:
        try:
            known = await _KNOWN_NODES.get(pool, lambda: _load_known_nodes(pool))
        except Exception:
            logger.warning("openinfra host list read failed", exc_info=True)
            raise HTTPException(status_code=503, detail=_UNAVAILABLE) from None
        if node not in known:
            raise HTTPException(status_code=404, detail="No such node has reported.")
    retired = config.retired_engines()

    async def compute() -> bytes:
        # The turn covers the encoding too, which takes seconds for a large history.
        async with openinfra_history_turn():
            return await _read(
                pool,
                lambda c: dashboard.build_history(
                    c, window, grain=grain_ms, node=node, retired=retired
                ),
            )

    try:
        return await _HISTORIES[window, grain_ms].get((pool, node, retired), compute)
    except DatabaseBusyError:
        raise
    except Exception:
        logger.warning("openinfra history read failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE) from None


async def _load_known_engines(pool: Any) -> Mapping[str, str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id FROM openinfra_engines")
    return dashboard.public_engine_ids(row["id"] for row in rows)


@router.get("/public-openinfra/requests")
async def get_requests(engine: str = Query(...), pool=Depends(get_db_pool)) -> Response:
    """Every request event kept for one *engine*, newest first: shape and latency, no content.

    *engine* is the id the dashboard lists the engine under: its alias, when
    its stored id looks like an address, which is resolved here and never
    accepted in its place.
    """
    _require_published(pool)
    if len(engine) > MAX_NODE_ID_LENGTH:
        raise HTTPException(status_code=400, detail="engine is too long")
    retired = config.retired_engines()
    try:
        known = await _KNOWN_ENGINES.get(pool, lambda: _load_known_engines(pool))
    except Exception:
        logger.warning("openinfra engine list read failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE) from None
    engine_id = known.get(engine)
    if engine_id is None or engine_id in retired:
        raise HTTPException(status_code=404, detail="No such engine has reported.")

    async def compute() -> bytes | None:
        return await _read(pool, lambda c: dashboard.build_requests(c, engine_id, retired=retired))

    try:
        body = await _REQUESTS.get((pool, engine_id, retired), compute)
    except Exception:
        logger.warning("openinfra requests read failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_UNAVAILABLE) from None
    if body is None:
        raise HTTPException(status_code=404, detail="No such engine has reported.")
    return _json_response(body, REQUESTS_TTL_SEC)


async def require_ingest_token(
    request: Request,
    authorization: str | None = Header(None),
    x_ingest_token: str | None = Header(None),
) -> None:
    """Admit a reporter by the shared ingest token, compared in constant time.

    A missing or wrong token counts against the caller's source, as a wrong
    API key does, and a source blocked for too many is refused first.

    Raises:
        HTTPException: 404 while no token is configured, 429 while the source
            is blocked, 401 when the token is absent or wrong.
    """
    expected = config.ingest_token()
    if not expected:
        raise error(
            status.HTTP_404_NOT_FOUND,
            "openinfra_ingest_not_configured",
            "This deployment does not collect OpenInfra metrics.",
        )
    await refuse_blocked_source(request)
    token = bearer_token(authorization)
    presented = token if token is not None else x_ingest_token or ""
    # As bytes: compare_digest refuses two str with non-ASCII characters.
    if not presented or not hmac.compare_digest(presented.encode(), expected.encode()):
        await shared_secrets.record_wrong_secret(request, config.INGEST_TOKEN)
        raise error(status.HTTP_401_UNAUTHORIZED, "unauthorized", "Invalid ingest token.")


@router.post("/internal/openinfra/ingest", dependencies=[Depends(require_ingest_token)])
async def ingest(request: Request, pool=Depends(get_db_pool)) -> dict[str, Any]:
    """Store one host's snapshot; the counts of GPU and engine rows it wrote."""
    if pool is None:
        raise error(status.HTTP_503_SERVICE_UNAVAILABLE, "unavailable", _UNAVAILABLE)
    try:
        body = await asyncio.wait_for(
            read_bounded_body(request, MAX_BODY_BYTES), timeout=BODY_READ_TIMEOUT_SEC
        )
    except TimeoutError:
        raise error(
            status.HTTP_408_REQUEST_TIMEOUT, "request_timeout", "The body was not received in time."
        ) from None
    if body is None:
        raise error(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "payload_too_large",
            f"Snapshots are limited to {MAX_BODY_BYTES} bytes.",
        )
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # Never logged with the input: a body is whatever the sender chose.
        raise error(
            status.HTTP_400_BAD_REQUEST, "invalid_request", "The body is not valid JSON."
        ) from None
    try:
        write = SnapshotWrite(parse_snapshot(payload), dashboard.now_ms())
    except IngestError as exc:
        raise error(status.HTTP_400_BAD_REQUEST, "invalid_request", str(exc)) from None
    try:
        async with pool.acquire() as conn:
            await write.apply(conn)
    except Exception:
        logger.warning("openinfra ingest failed", exc_info=True)
        raise error(status.HTTP_503_SERVICE_UNAVAILABLE, "unavailable", _UNAVAILABLE) from None
    answer: dict[str, Any] = {"ok": True, "gpus": len(write.gpus), "sglang": len(write.engines)}
    if write.requests_dropped:
        # Request events go once a minute, so this is at most a line a minute a host.
        logger.warning(
            "openinfra ingest from %s: dropped %d request events more than 15 minutes older, "
            "or a minute newer, than their snapshot",
            write.node[0] if write.node else "an engine",
            write.requests_dropped,
        )
        answer["requests_dropped"] = write.requests_dropped
    return answer
