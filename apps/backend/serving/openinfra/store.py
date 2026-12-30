"""OpenInfra's SQL: what a snapshot writes, what the routes read, and the rollups.

Every time is milliseconds since the Unix epoch. The schema is revision
``0026_openinfra``'s; its docstring describes the tables.

**Samples.** Each host, GPU and engine keeps at most one sample per second
(:data:`SAMPLE_MS`): the bucket is part of the primary key and a second
sample in it is dropped, so two flushes racing each other cannot both land.
A sample is stored at the time the reporter took it (the snapshot's ``ts``)
while the reporter's clock is within :data:`MAX_CLOCK_SKEW_MS` of the
gateway's, so network delay cannot move two consecutive snapshots into the
same second; otherwise at the gateway's time. A history point longer than a
second is the mean of the samples in it, and the served totals integrate the
samples' rates over their spacing.

**Status.** A snapshot stores ``online`` or ``degraded`` (a GPU at 85 °C or
with ECC errors; an engine with more than 2000 queued requests or its SMs at
95 %), or ``idle`` for an engine the proxy that starts it on demand has
stopped, which the reporter says (``server.state``): such an engine keeps no
figures and no sample. Whatever is silent for :data:`STALE_MS` is read as
``offline``, at the moment it is read; nothing has to mark it.

**Rollups.** :func:`refresh_rollups` recomputes, for each grain, the buckets
from the newest one that has a row (and always the one before it, for a late
flush) up to the current one: a 20-minute bucket from its samples, an hour
from its three 20-minute rollups. A grain with no rollups yet, or that has
fallen behind, starts from its backfill horizon instead, and an hour older
than the 20-minute horizon is computed from its samples. A rollup keeps the
means of its bucket's samples, the number of samples, and for engines the
sums of the request, cached-prefill, uncached-prefill and decode rates and
``ttft_n``, how many requests began answering in its samples. A sample's
``ttft_avg_s`` is the mean over the requests its own ``ttft_n`` counts, so a
bucket's mean weighs each sample by them (one for a sample sent without a
count), an hour weighs its 20-minute rollups by theirs, and the page weighs
history points the same way. A bucket whose samples have been deleted
(:func:`serving.openinfra.archive.prune`) is never recomputed, so its rollup
stays as it was. A history window longer than :data:`HISTORY_SAMPLE_HOURS` is
read from the rollups, and from no more than that many hours of samples while
they hold nothing for it (:func:`load_history`); only an export reads more.

**Request events.** Each engine keeps only its newest :data:`REQUESTS_KEPT`
request events: a snapshot that brings some deletes those of its engines past
that, in the same transaction (:func:`trim_request_events`), and the
scheduled maintenance trims every engine, for events written before the cap.
They are the page's recent requests, not a history.

**Retired engines** (:func:`serving.openinfra.config.retired_engines`) stay
out of every read: live rows, served totals, history and request events.
Their rows, samples and rollups are kept.
"""

from __future__ import annotations

import asyncio
import json
import math
from typing import TYPE_CHECKING, Any

from serving.openinfra.fields import (
    CPU_FIELDS,
    CPU_HISTORY,
    ENGINE_HISTORY,
    ENGINE_METRICS,
    ENGINE_SUMS,
    GPU_NUMBERS,
    GPU_ROLLUP_FIELDS,
    GPU_SAMPLE_FIELDS,
    REQUEST_FIELDS,
)
from serving.openinfra.prometheus import engine_metrics
from serving.openinfra.wire import MAX_REQUESTS, IngestError

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from serving.openinfra.wire import EngineIngest, ServerIngest, Snapshot

#: One sample per host, GPU and engine per bucket of this many milliseconds.
SAMPLE_MS = 1_000
#: A snapshot's own time is used for its samples while it is this close to
#: the gateway's clock; otherwise the gateway's time is.
MAX_CLOCK_SKEW_MS = 60_000
#: A request event older than this against its snapshot's time, both by the
#: reporter's clock, is dropped: it is not recent, and its week may already be
#: archived. One newer than :data:`MAX_CLOCK_SKEW_MS` past it is dropped too.
MAX_REQUEST_AGE_MS = 15 * 60_000
GRAIN_1M = 60_000
GRAIN_20M = 20 * 60_000
GRAIN_1H = 60 * 60_000
#: Silence after which a host, GPU or engine reads as offline.
STALE_MS = 90_000
#: How far back a grain with no rollups, or one that fell behind, is computed.
ROLLUP_20M_BACKFILL_HOURS = 36
ROLLUP_1H_BACKFILL_HOURS = 30 * 24
#: Request events the dashboard lists per engine.
REQUESTS_PER_ENGINE = 40
#: Request events kept per engine; older ones are deleted. The page lists them
#: all on request (``GET /public-openinfra/requests``).
REQUESTS_KEPT = 200
#: Request events one trim statement deletes.
TRIM_BATCH = 20_000
#: How far back the request-shape summary reads. An hour is enough events to
#: place a percentile on a busy engine and few enough to sort on every build of
#: the dashboard document. Only :data:`REQUESTS_KEPT` events an engine are
#: kept, so a busy engine's summary covers its newest of them, a shorter span.
REQUEST_SHAPE_MS = 3_600_000
#: The token counts of a request event the shape summary describes: the whole
#: input, the part of it read from cache, and the output.
REQUEST_SHAPE_FIELDS: tuple[str, ...] = ("input_len", "cache_len", "output_len")

#: A GPU this hot is degraded.
_HOT_C = 85
#: An engine with this many queued requests, or its SMs this busy, is degraded.
_DEGRADED_QUEUE = 2000
_DEGRADED_SM_PCT = 95


def bucket_start(ts: int, grain: int) -> int:
    """The start of the *grain*-millisecond bucket holding *ts*."""
    return ts // grain * grain


def _json(value: Any) -> str | None:
    """A snapshot's free-form value as JSON text; ``None`` when the key was absent (``...``)."""
    return None if value is ... else json.dumps(value)


def _uncached_prefill(alias: str) -> str:
    """A sample's uncached prompt rate.

    ``prefill_tps`` arrives as the uncached rate, so it is taken as it is. Only
    a sample with no ``prefill_tps`` at all has it estimated from its cached
    rate and hit rate; a 0 is a measured zero.
    """
    p = f"{alias}."
    return (
        f"CASE WHEN COALESCE({p}prefill_tps, 0) > 0 THEN {p}prefill_tps "
        f"WHEN {p}prefill_tps IS NULL AND {p}cache_hit_rate > 0 AND {p}cache_hit_rate < 1 "
        f"AND COALESCE({p}cached_prefill_tps, 0) > 0 "
        f"THEN {p}cached_prefill_tps * (1.0 - {p}cache_hit_rate) / {p}cache_hit_rate "
        "ELSE 0 END"
    )


def _placeholders(count: int, start: int = 1) -> str:
    return ", ".join(f"${i}" for i in range(start, start + count))


def _columns(names: Iterable[str]) -> str:
    return ", ".join(names)


def _excluded(names: Iterable[str]) -> str:
    return ", ".join(f"{name} = EXCLUDED.{name}" for name in names)


# --- writes ------------------------------------------------------------------

_NODE_COLUMNS = (
    "id",
    "hostname",
    "region",
    "cluster",
    "status",
    "last_seen_at",
    "created_at",
    "metadata",
    *CPU_FIELDS,
)
_UPSERT_NODE = (
    f"INSERT INTO openinfra_nodes ({_columns(_NODE_COLUMNS)}) "
    f"VALUES ($1, $2, $3, $4, 'online', $5, $5, $6::jsonb, {_placeholders(len(CPU_FIELDS), 7)}) "
    "ON CONFLICT (id) DO UPDATE SET "
    "hostname = EXCLUDED.hostname, "
    "region = COALESCE(EXCLUDED.region, openinfra_nodes.region), "
    "cluster = COALESCE(EXCLUDED.cluster, openinfra_nodes.cluster), "
    "status = 'online', "
    "last_seen_at = EXCLUDED.last_seen_at, "
    "metadata = COALESCE(EXCLUDED.metadata, openinfra_nodes.metadata), "
    + ", ".join(
        f"{name} = COALESCE(EXCLUDED.{name}, openinfra_nodes.{name})" for name in CPU_FIELDS
    )
)
_INSERT_CPU_SAMPLE = (
    f"INSERT INTO openinfra_cpu_samples (node_id, bucket, ts, {_columns(CPU_FIELDS)}) "
    f"VALUES ($1, $2, $3, {_placeholders(len(CPU_FIELDS), 4)}) "
    "ON CONFLICT (node_id, bucket) DO NOTHING"
)

#: GPU fields a snapshot only fills in, keeping the stored value when it sends none.
_GPU_KEPT = frozenset({"memory_total_mb", "power_limit_w"})
_GPU_COLUMNS = (
    "id",
    "node_id",
    "gpu_index",
    "uuid",
    "name",
    "driver",
    "pstate",
    "processes",
    "status",
    "last_seen_at",
    *GPU_NUMBERS,
)
_UPSERT_GPU = (
    f"INSERT INTO openinfra_gpus ({_columns(_GPU_COLUMNS)}) "
    f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, "
    f"{_placeholders(len(GPU_NUMBERS), 11)}) "
    "ON CONFLICT (id) DO UPDATE SET "
    "uuid = COALESCE(EXCLUDED.uuid, openinfra_gpus.uuid), "
    "name = COALESCE(EXCLUDED.name, openinfra_gpus.name), "
    "driver = COALESCE(EXCLUDED.driver, openinfra_gpus.driver), "
    "pstate = EXCLUDED.pstate, "
    "processes = COALESCE(EXCLUDED.processes, openinfra_gpus.processes), "
    "status = EXCLUDED.status, "
    "last_seen_at = EXCLUDED.last_seen_at, "
    + ", ".join(
        f"{name} = COALESCE(EXCLUDED.{name}, openinfra_gpus.{name})"
        if name in _GPU_KEPT
        else f"{name} = EXCLUDED.{name}"
        for name in GPU_NUMBERS
    )
)
_INSERT_GPU_SAMPLE = (
    f"INSERT INTO openinfra_gpu_samples (gpu_id, bucket, ts, {_columns(GPU_SAMPLE_FIELDS)}) "
    f"VALUES ($1, $2, $3, {_placeholders(len(GPU_SAMPLE_FIELDS), 4)}) "
    "ON CONFLICT (gpu_id, bucket) DO NOTHING"
)

_ENGINE_IDENTITY = (
    "node_id",
    "name",
    "model_name",
    "endpoint",
    "engine",
    "gpu_indexes",
    "server_id",
)
_ENGINE_COLUMNS = (
    "id",
    *_ENGINE_IDENTITY,
    "status",
    *ENGINE_METRICS,
    "last_seen_at",
    "created_at",
)
_UPSERT_ENGINE = (
    f"INSERT INTO openinfra_engines ({_columns(_ENGINE_COLUMNS)}) "
    f"VALUES ({_placeholders(len(_ENGINE_COLUMNS) - 1)}, "
    f"${len(_ENGINE_COLUMNS) - 1}) "
    "ON CONFLICT (id) DO UPDATE SET "
    + ", ".join(
        f"{name} = COALESCE(EXCLUDED.{name}, openinfra_engines.{name})" for name in _ENGINE_IDENTITY
    )
    + ", status = EXCLUDED.status, "
    + _excluded(ENGINE_METRICS)
    + ", last_seen_at = EXCLUDED.last_seen_at"
)
_INSERT_ENGINE_SAMPLE = (
    f"INSERT INTO openinfra_engine_samples (engine_id, bucket, ts, {_columns(ENGINE_METRICS)}) "
    f"VALUES ($1, $2, $3, {_placeholders(len(ENGINE_METRICS), 4)}) "
    "ON CONFLICT (engine_id, bucket) DO NOTHING"
)
#: A request event a reporter sends again (a retry after a lost answer, or
#: overlapping log windows) meets the table's unique identity and is skipped.
_INSERT_REQUEST = (
    f"INSERT INTO openinfra_request_events (engine_id, ts, {_columns(REQUEST_FIELDS)}) "
    f"VALUES ($1, $2, {_placeholders(len(REQUEST_FIELDS), 3)}) "
    "ON CONFLICT DO NOTHING"
)


def gpu_id(node_id: str, index: int) -> str:
    """A GPU's id: its host's id and its index, so host ids must be unique."""
    return f"{node_id}:{index}"


def _gpu_status(numbers: dict[str, float | None]) -> str:
    hot = (numbers.get("temperature_c") or 0) >= _HOT_C
    ecc = (numbers.get("ecc_errors") or 0) > 0
    return "degraded" if hot or ecc else "online"


def _engine_status(metrics: dict[str, Any]) -> str:
    queue = metrics.get("num_queue_reqs") or 0
    sm = metrics.get("sm_util_pct") or 0
    return "degraded" if queue > _DEGRADED_QUEUE or sm >= _DEGRADED_SM_PCT else "online"


def _engine_rows(engine: EngineIngest) -> list[tuple[ServerIngest, str, dict[str, Any]]]:
    """Each engine row a snapshot's engine yields: (identity, id, metrics).

    Raw Prometheus text can expose several models, and parsed ``metrics`` add
    one more entry. Entries of the same model merge, a parsed value winning
    over one read from the text. A server that reports more than one model
    gets a row per model, ``<server id>:<model>``; otherwise its row is the
    server id. An idle engine yields its server id's row, with no figures.

    Raises:
        IngestError: The engine sent neither metrics nor Prometheus text, nor
            said it is idle, or its text names too many models.
    """
    if engine.server.state == "idle":
        # Its server id's row: an idle engine is one model's, as the reporter's
        # on-demand targets are. Rows split per model come only from raw
        # Prometheus text naming several models, which no idle engine sends; a
        # server reported that way would gain a bare row while idle.
        return [
            (
                engine.server,
                engine.server.id,
                {**dict.fromkeys(ENGINE_METRICS), "model_name": engine.server.model_name},
            )
        ]
    listed: list[dict[str, Any]] = []
    if engine.prometheus:
        listed.extend(engine_metrics(engine.prometheus))
    if engine.metrics:
        listed.append(engine.metrics)
    if not listed:
        raise IngestError("sglang requires metrics or prometheus text")
    by_model: dict[str | None, dict[str, Any]] = {}
    for metrics in listed:
        model = metrics.get("model_name") or engine.server.model_name
        seen = by_model.get(model)
        if seen is None:
            by_model[model] = dict(metrics)
        else:
            seen.update({key: value for key, value in metrics.items() if value is not None})
    split = len(by_model) > 1
    rows = []
    for model, metrics in by_model.items():
        row_id = f"{engine.server.id}:{model}" if split and model else engine.server.id
        rows.append((engine.server, row_id, {**metrics, "model_name": model}))
    return rows


def sample_time(sent: int | None, now: int) -> int:
    """When a snapshot's samples are stored: when it was taken, unless the reporter's clock is off.

    *sent* is the snapshot's ``ts``, by the reporter's clock, and *now* the
    gateway's; both in milliseconds.
    """
    if sent is not None and abs(sent - now) <= MAX_CLOCK_SKEW_MS:
        return sent
    return now


def _request_time(ts: int | None, taken: int, shift: int) -> int | None:
    """Where a request event is stored, or ``None`` when it is out of bounds.

    *taken* is when its snapshot was taken and *ts* the event's own time, both
    by the reporter's clock, which is what bounds it; an event without a time
    takes the snapshot's. *shift* moves the result onto the time the
    snapshot's samples are stored at: 0 unless the reporter's clock is off.
    """
    if ts is None:
        return taken + shift
    if ts < taken - MAX_REQUEST_AGE_MS or ts > taken + MAX_CLOCK_SKEW_MS:
        return None
    return ts + shift


class SnapshotWrite:
    """A parsed snapshot as the statements that store it, built before anything is written.

    Building it is where a malformed engine is refused, so a refused body
    writes nothing.
    """

    def __init__(self, snapshot: Snapshot, now: int) -> None:
        """Lay out *snapshot*'s rows as of *now* (milliseconds, the gateway's clock).

        Live rows are seen at *now*; samples are stored at
        :func:`sample_time`. Request events are bounded by the reporter's
        clock, which they share with the snapshot's ``ts``, and moved with
        the samples when that clock is off; :attr:`requests_dropped` counts
        those out of bounds.

        Raises:
            IngestError: An engine sent neither metrics nor Prometheus text, or
                text naming too many models.
        """
        at = sample_time(snapshot.ts, now)
        bucket = at // SAMPLE_MS
        taken = snapshot.ts if snapshot.ts is not None else at
        shift = at - taken
        self.node: tuple[Any, ...] | None = None
        self.cpu_sample: tuple[Any, ...] | None = None
        self.gpus: list[tuple[Any, ...]] = []
        self.gpu_samples: list[tuple[Any, ...]] = []
        self.engines: list[tuple[Any, ...]] = []
        self.engine_samples: list[tuple[Any, ...]] = []
        self.requests: list[tuple[Any, ...]] = []
        self.requests_dropped = 0

        node = snapshot.node
        if node is not None:
            cpu = node.cpu or {}
            self.node = (
                node.id,
                node.hostname or node.id,
                node.region,
                node.cluster,
                now,
                _json(node.metadata),
                *(cpu.get(name) for name in CPU_FIELDS),
            )
            if node.cpu is not None:
                self.cpu_sample = (
                    node.id,
                    bucket,
                    at,
                    *(cpu.get(name) for name in CPU_FIELDS),
                )
            for gpu in snapshot.gpus:
                gid = gpu_id(node.id, gpu.index)
                self.gpus.append(
                    (
                        gid,
                        node.id,
                        gpu.index,
                        gpu.uuid,
                        gpu.name,
                        gpu.driver,
                        gpu.pstate,
                        _json(gpu.processes),
                        _gpu_status(gpu.numbers),
                        now,
                        *(gpu.numbers.get(name) for name in GPU_NUMBERS),
                    )
                )
                self.gpu_samples.append(
                    (gid, bucket, at, *(gpu.numbers.get(name) for name in GPU_SAMPLE_FIELDS))
                )

        for engine in snapshot.engines:
            idle = engine.server.state == "idle"
            for server, row_id, metrics in _engine_rows(engine):
                self.engines.append(
                    (
                        row_id,
                        server.node_id,
                        server.name or row_id,
                        metrics["model_name"],
                        server.endpoint,
                        server.engine,
                        server.gpu_indexes,
                        server.id,
                        "idle" if idle else _engine_status(metrics),
                        *(metrics.get(name) for name in ENGINE_METRICS),
                        now,
                    )
                )
                # An idle engine has no figures to keep: its history shows the
                # gap it always has, and the served totals count nothing for it.
                if not idle:
                    self.engine_samples.append(
                        (row_id, bucket, at, *(metrics.get(name) for name in ENGINE_METRICS))
                    )
            model = engine.server.model_name or (engine.metrics or {}).get("model_name")
            for event in engine.requests:
                ts = _request_time(event["ts"], taken, shift)
                if ts is None:
                    self.requests_dropped += 1
                    continue
                self.requests.append(
                    (
                        engine.server.id,
                        ts,
                        model,
                        *(event.get(name) for name in REQUEST_FIELDS if name != "model"),
                    )
                )

    async def apply(self, conn: Any) -> None:
        """Run the statements on *conn*, in one transaction."""
        async with conn.transaction():
            if self.node is not None:
                await conn.execute(_UPSERT_NODE, *self.node)
            if self.cpu_sample is not None:
                await conn.execute(_INSERT_CPU_SAMPLE, *self.cpu_sample)
            if self.gpus:
                await conn.executemany(_UPSERT_GPU, self.gpus)
                # A GPU listed twice keeps its first sample.
                await conn.executemany(_INSERT_GPU_SAMPLE, self.gpu_samples)
            if self.engines:
                await conn.executemany(_UPSERT_ENGINE, self.engines)
            if self.engine_samples:
                await conn.executemany(_INSERT_ENGINE_SAMPLE, self.engine_samples)
            if self.requests:
                await conn.executemany(_INSERT_REQUEST, self.requests)
                # A snapshot brings at most MAX_REQUESTS an engine, so one batch
                # as large deletes all it pushed past the cap.
                await trim_request_events(
                    conn,
                    {row[0] for row in self.requests},
                    batch=max(REQUESTS_KEPT, MAX_REQUESTS),
                    once=True,
                )


# --- reads -------------------------------------------------------------------


def _live(rows: Iterable[Any], now: int) -> list[dict[str, Any]]:
    """Rows as dicts, with whatever has been silent for :data:`STALE_MS` read as offline."""
    out = []
    for row in rows:
        item = dict(row)
        if item["last_seen_at"] < now - STALE_MS:
            item["status"] = "offline"
        out.append(item)
    return out


async def load_snapshot(
    conn: Any, *, retired: Sequence[str] = (), now: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Every host, GPU and engine (retired ones left out), as of *now*."""
    nodes = await conn.fetch("SELECT * FROM openinfra_nodes ORDER BY cluster NULLS FIRST, hostname")
    gpus = await conn.fetch("SELECT * FROM openinfra_gpus ORDER BY node_id, gpu_index")
    engines = await conn.fetch(
        "SELECT * FROM openinfra_engines WHERE NOT (id = ANY($1::text[])) "
        "ORDER BY name NULLS FIRST, id",
        list(retired),
    )
    return _live(nodes, now), _live(gpus, now), _live(engines, now)


#: An engine's request events past its newest :data:`REQUESTS_KEPT`, a batch at a
#: time. Newest by time, then by insertion, so ties are broken the same way
#: every time; the identity index serves the per-engine order.
_TRIM_REQUESTS = (
    "DELETE FROM openinfra_request_events WHERE id IN ("
    "SELECT id FROM openinfra_request_events WHERE engine_id = $1 "
    "ORDER BY ts DESC, id DESC OFFSET $2 LIMIT $3)"
)


async def trim_request_events(
    conn: Any,
    engine_ids: Iterable[str] | None = None,
    *,
    batch: int = TRIM_BATCH,
    once: bool = False,
) -> int:
    """Delete request events past each engine's newest :data:`REQUESTS_KEPT`; the rows deleted.

    Only *engine_ids*' events, or every engine's when it is ``None``, *batch*
    rows a statement until none is left, or one statement an engine with
    *once*: a snapshot trims what it brought, never a backlog, which the
    scheduled maintenance works through.
    """
    if engine_ids is None:
        rows = await conn.fetch(
            "SELECT engine_id FROM openinfra_request_events GROUP BY engine_id "
            "HAVING COUNT(*) > $1",
            REQUESTS_KEPT,
        )
        engine_ids = [row["engine_id"] for row in rows]
    deleted = 0
    for engine_id in sorted(engine_ids):
        while True:
            status = await conn.execute(_TRIM_REQUESTS, engine_id, REQUESTS_KEPT, batch)
            count = int(status.split()[-1])
            deleted += count
            if once or count < batch:
                break
    return deleted


async def load_recent_requests(
    conn: Any, engines: Sequence[tuple[str, str]], limit: int = REQUESTS_PER_ENGINE
) -> list[dict[str, Any]]:
    """Each engine's newest *limit* request events, engine by engine.

    *engines* are (row id, server id) pairs. An event carries no model, so a
    server split into a row per model has its events, stored under the server
    id, listed under each of its rows; ``server_id`` in the result is the row.
    """
    if not engines:
        return []
    rows = await conn.fetch(
        f"SELECT ids.row_id AS server_id, r.ts, {_columns(f'r.{n}' for n in REQUEST_FIELDS)} "
        "FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS ids(row_id, base_id, position) "
        "CROSS JOIN LATERAL ("
        "SELECT * FROM openinfra_request_events e "
        "WHERE e.engine_id = ids.row_id OR e.engine_id = ids.base_id "
        "ORDER BY e.ts DESC LIMIT $3"
        ") r ORDER BY ids.position, r.ts DESC",
        [row_id for row_id, _ in engines],
        [base_id for _, base_id in engines],
        limit,
    )
    return [dict(row) for row in rows]


def _shape(row: Any, name: str) -> dict[str, float | int | None]:
    """One token count's summary from a shape row: how many events gave it, and where they fall."""
    p10, p50, p90 = (*(row[f"{name}_pcts"] or ()), None, None, None)[:3]

    def tidy(value: Any) -> float | None:
        return None if value is None else round(float(value), 1)

    return {
        "count": int(row[f"{name}_count"] or 0),
        "mean": tidy(row[f"{name}_mean"]),
        "p10": tidy(p10),
        "p50": tidy(p50),
        "p90": tidy(p90),
    }


async def load_request_shapes(
    conn: Any, engines: Sequence[tuple[str, str]], since: int
) -> list[dict[str, Any]]:
    """Each engine's request shape since *since*: its input, cached and output tokens per request.

    One row per engine that logged a request event in the window, in the order
    of *engines*, with the mean, 10th, 50th and 90th percentile of each of
    :data:`REQUEST_SHAPE_FIELDS`. An event that lacks a count (an engine whose
    log has no cache figure, say) is left out of that count's summary, whose
    ``count`` says how many events it rests on; ``requests`` counts them all.

    *engines* are (row id, server id) pairs, read as
    :func:`load_recent_requests` reads them. The events are the sample the
    reporter sends, at most 20 a flush, not every request the engine served.
    """
    if not engines:
        return []
    summaries = ", ".join(
        f"COUNT(r.{name}) AS {name}_count, AVG(r.{name})::float8 AS {name}_mean, "
        f"percentile_cont(ARRAY[0.1, 0.5, 0.9]::float8[]) "
        f"WITHIN GROUP (ORDER BY r.{name}) AS {name}_pcts"
        for name in REQUEST_SHAPE_FIELDS
    )
    rows = await conn.fetch(
        f"SELECT ids.row_id AS server_id, COUNT(*) AS requests, {summaries} "
        "FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS ids(row_id, base_id, position) "
        "JOIN openinfra_request_events r "
        "ON (r.engine_id = ids.row_id OR r.engine_id = ids.base_id) AND r.ts >= $3 "
        "GROUP BY ids.row_id, ids.position ORDER BY ids.position",
        [row_id for row_id, _ in engines],
        [base_id for _, base_id in engines],
        since,
    )
    return [
        {
            "server_id": row["server_id"],
            "requests": int(row["requests"]),
            **{name: _shape(row, name) for name in REQUEST_SHAPE_FIELDS},
        }
        for row in rows
    ]


def _round_half_up(value: float) -> int:
    return math.floor(value + 0.5)


def _served(reqs: Any, cache: Any, prefill: Any, decode: Any) -> dict[str, float | int]:
    def num(value: Any) -> float:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return 0.0
        return result if math.isfinite(result) else 0.0

    return {
        "reqs": _round_half_up(num(reqs) * 10) / 10,
        "cache_tokens": _round_half_up(num(cache)),
        "prefill_tokens": _round_half_up(num(prefill)),
        "decode_tokens": _round_half_up(num(decode)),
    }


_ZERO_SERVED = {"reqs": 0, "cache_tokens": 0, "prefill_tokens": 0, "decode_tokens": 0}


#: The ids a samples query reads, as an array for ``= ANY``: the sample
#: tables' primary key then serves each one as an index range, and a long
#: retention does not turn a window of minutes into a scan of the table. $3 is
#: a host id or ``''`` for all, $4 the retired engine ids.
_GPU_IDS = "ARRAY(SELECT id FROM openinfra_gpus WHERE $3 = '' OR node_id = $3)"
_ENGINE_IDS = (
    "ARRAY(SELECT id FROM openinfra_engines "
    "WHERE ($3 = '' OR node_id = $3) AND NOT (id = ANY($4::text[])))"
)
_NODE_IDS = "ARRAY(SELECT id FROM openinfra_nodes WHERE $3 = '' OR id = $3)"


#: The history rows converted before the event loop gets a turn: a fine history
#: has hundreds of thousands.
ROWS_PER_TURN = 2_000


async def _points(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """History rows as dicts, without the ``id`` a join added."""
    points: list[dict[str, Any]] = []
    for i, row in enumerate(rows, 1):
        point = dict(row)
        point.pop("id", None)
        points.append(point)
        if i % ROWS_PER_TURN == 0:
            await asyncio.sleep(0)
    return points


async def _served_from_samples(
    conn: Any, since: int, retired: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Requests and tokens per engine since *since*: each sample's rates times the time it covers.

    A sample covers the time to the engine's next one, but no more than three
    of its median spacings: a longer gap is an engine that was stopped, not one
    that kept serving. The median follows the reporter, whatever its flush
    interval, and three spacings leave room for a late or lost sample. The last
    sample covers one spacing, or one bucket when it is the only one.

    The names are joined to the totals, not to the samples: every report updates
    its engine's row, and while a long snapshot (a dump) keeps the old versions,
    each lookup reads all of them.
    """
    rows = await conn.fetch(
        "WITH spaced AS ("
        "SELECT s.engine_id, COALESCE(s.req_per_min, 0) AS reqs, "
        "COALESCE(s.cached_prefill_tps, 0) AS cached_tps, "
        f"{_uncached_prefill('s')} AS prefill_tps, "
        "COALESCE(s.gen_throughput, 0) AS decode_tps, "
        "LEAD(s.ts) OVER (PARTITION BY s.engine_id ORDER BY s.ts) - s.ts AS gap "
        "FROM openinfra_engine_samples s "
        f"WHERE s.engine_id = ANY({_ENGINE_IDS}) AND s.bucket >= $1 AND s.ts >= $2"
        "), usual AS ("
        "SELECT engine_id, COALESCE("
        "percentile_disc(0.5) WITHIN GROUP (ORDER BY gap), $5::bigint) AS spacing "
        "FROM spaced GROUP BY engine_id"
        "), covered AS ("
        "SELECT p.*, LEAST(COALESCE(p.gap, u.spacing), 3 * u.spacing) AS ms "
        "FROM spaced p JOIN usual u USING (engine_id)"
        "), totals AS ("
        "SELECT c.engine_id, "
        "SUM(c.reqs * c.ms) AS reqs, SUM(c.cached_tps * c.ms) AS cached_tps, "
        "SUM(c.prefill_tps * c.ms) AS prefill_tps, SUM(c.decode_tps * c.ms) AS decode_tps "
        "FROM covered c GROUP BY c.engine_id"
        ") "
        "SELECT sv.id AS server_id, sv.name, "
        "t.reqs, t.cached_tps, t.prefill_tps, t.decode_tps "
        "FROM totals t JOIN openinfra_engines sv ON sv.id = t.engine_id",
        since // SAMPLE_MS,
        since,
        "",
        list(retired),
        SAMPLE_MS,
    )
    return _served_by_engine(rows)


async def _served_from_rollups(
    conn: Any, grain: int, since: int, now: int, retired: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Requests and tokens per engine from rollups between *since* and *now*.

    Each bucket's mean rates times the time its samples cover inside the
    window: from its first sample (or *since*) to a sample spacing past its
    last (or the bucket's end), and up to *now* for the bucket still filling.
    A reporter that started or stopped inside a bucket is counted for the time
    it reported, and no bucket is extrapolated past *now*. One that stopped and
    came back inside a bucket is counted for the gap too, at the bucket's mean
    rates: a rollup does not record where its samples were. A rollup without a
    recorded span (the history imported from the old dashboard has none)
    covers its whole bucket.
    """
    rows = await conn.fetch(
        "SELECT r.engine_id AS server_id, sv.name, "
        "SUM(COALESCE(r.reqs_sum, 0) / NULLIF(r.samples, 0) * w.ms) AS reqs, "
        "SUM(COALESCE(r.cached_tps_sum, 0) / NULLIF(r.samples, 0) * w.ms) AS cached_tps, "
        "SUM(COALESCE(r.prefill_tps_sum, 0) / NULLIF(r.samples, 0) * w.ms) AS prefill_tps, "
        "SUM(COALESCE(r.decode_tps_sum, 0) / NULLIF(r.samples, 0) * w.ms) AS decode_tps "
        "FROM openinfra_engine_rollups r "
        "CROSS JOIN LATERAL ("
        "SELECT CASE WHEN r.samples > 1 AND r.last_ts > r.first_ts "
        "THEN (r.last_ts - r.first_ts) / (r.samples - 1) ELSE $5 END AS spacing"
        ") g "
        "CROSS JOIN LATERAL ("
        "SELECT GREATEST("
        "CASE WHEN r.bucket_ts + r.grain > $3 THEN $3 "
        "ELSE LEAST(r.bucket_ts + r.grain, COALESCE(r.last_ts + g.spacing, r.bucket_ts + r.grain)) "
        "END - GREATEST(r.bucket_ts, $2, COALESCE(r.first_ts, r.bucket_ts)), 0) AS ms"
        ") w "
        "JOIN openinfra_engines sv ON sv.id = r.engine_id "
        "WHERE r.grain = $1 AND r.bucket_ts > $2 - $1 AND r.bucket_ts < $3 "
        "AND NOT (sv.id = ANY($4::text[])) "
        "GROUP BY r.engine_id, sv.name",
        grain,
        since,
        now,
        list(retired),
        SAMPLE_MS,
    )
    return _served_by_engine(rows)


def _served_by_engine(rows: Iterable[Any]) -> dict[str, dict[str, Any]]:
    """Each row's sums as an engine's totals: rates per minute and per second times milliseconds."""
    return {
        row["server_id"]: {
            "name": row["name"],
            **_served(
                (row["reqs"] or 0) / 60_000,
                (row["cached_tps"] or 0) / 1000,
                (row["prefill_tps"] or 0) / 1000,
                (row["decode_tps"] or 0) / 1000,
            ),
        }
        for row in rows
    }


def _total(rows: Iterable[dict[str, Any]]) -> dict[str, float | int]:
    total = dict(_ZERO_SERVED)
    for row in rows:
        for key in total:
            total[key] += row[key]
    return total


async def load_served(conn: Any, *, retired: Sequence[str] = (), now: int) -> dict[str, Any]:
    """Requests and tokens served in the last hour (from samples) and day (from rollups).

    The day is summed from the 20-minute rollups, or from the samples while
    there are none yet.
    """
    hour = await _served_from_samples(conn, now - 3_600_000, retired)
    day_since = now - 24 * 3_600_000
    day = await _served_from_rollups(conn, GRAIN_20M, day_since, now, retired)
    if not day:
        day = await _served_from_samples(conn, day_since, retired)
    servers = []
    for engine_id in dict.fromkeys([*hour, *day]):
        in_hour, in_day = hour.get(engine_id), day.get(engine_id)
        name = (in_hour or {}).get("name") or (in_day or {}).get("name")
        servers.append(
            {
                "id": engine_id,
                "name": name,
                "hour": {k: in_hour[k] for k in _ZERO_SERVED} if in_hour else dict(_ZERO_SERVED),
                "day": {k: in_day[k] for k in _ZERO_SERVED} if in_day else dict(_ZERO_SERVED),
            }
        )
    return {
        "hour": _total(server["hour"] for server in servers),
        "day": _total(server["day"] for server in servers),
        "servers": servers,
    }


#: A GPU's history values as the means of a bucket's samples (alias ``s``).
_GPU_MEANS = (
    "AVG(s.utilization_pct)",
    "AVG(CASE WHEN s.memory_total_mb > 0 THEN 100.0 * s.memory_used_mb / s.memory_total_mb END)",
    *(f"AVG(s.{name})" for name in GPU_ROLLUP_FIELDS[2:]),
)
#: An engine sample's weight in its bucket's time to first token (alias ``s``):
#: the requests that began answering in it, whose mean its ``ttft_avg_s`` is.
#: A sample sent without that count (by an older reporter, or with a time read
#: from the engine's logs) counts once, as every sample did before.
_TTFT_WEIGHT = "GREATEST(s.ttft_n, 1)"
#: How many requests began answering in a bucket's engine samples: the weight
#: of the bucket's ``ttft_avg_s`` in a mean over buckets, so a quiet bucket of
#: one slow request counts as one request rather than as much as a busy one.
_TTFT_COUNT = f"COALESCE(SUM({_TTFT_WEIGHT}) FILTER (WHERE s.ttft_avg_s IS NOT NULL), 0)::int"
#: A bucket's ``ttft_avg_s``: its samples' means, each weighed by its requests.
_TTFT_MEAN = (
    f"SUM(s.ttft_avg_s * {_TTFT_WEIGHT}) "
    f"/ NULLIF(SUM({_TTFT_WEIGHT}) FILTER (WHERE s.ttft_avg_s IS NOT NULL), 0)"
)
_ENGINE_MEANS = tuple(
    _TTFT_MEAN if source == "ttft_avg_s" else f"AVG(s.{source})" for _, source in ENGINE_HISTORY
)
_CPU_MEANS = tuple(f"AVG(s.{name})" for name in CPU_HISTORY)
#: The engine value a rollup weighs by a count of its own, and that count.
_TTFT_COUNTS = {"ttft_avg_s": "ttft_n"}


def _rollup_means(values: tuple[str, ...], counts: dict[str, str] | None = None) -> tuple[str, ...]:
    """*values* over a group of rollups (no alias): their means, weighted by samples; then *counts*.

    A value's mean counts only the rollups that have it. A value in *counts*
    is weighted instead by the column it names, how many of a rollup's samples
    have that value, and the group keeps their sum there, after the means;
    while one of its rollups has the value without that count (written before
    there was one), the group weighs the value by samples and leaves the count
    NULL.
    """
    counts = counts or {}

    def by_samples(name: str) -> str:
        return f"SUM({name} * samples) / NULLIF(SUM(samples) FILTER (WHERE {name} IS NOT NULL), 0)"

    def all_counted(name: str, count: str) -> str:
        return f"COUNT(*) FILTER (WHERE {name} IS NOT NULL AND {count} IS NULL) = 0"

    means = [
        by_samples(name)
        if name not in counts
        else (
            f"CASE WHEN {all_counted(name, counts[name])} THEN SUM({name} * {counts[name]}) / "
            f"NULLIF(SUM({counts[name]}) FILTER (WHERE {name} IS NOT NULL), 0) "
            f"ELSE {by_samples(name)} END"
        )
        for name in values
    ]
    count_sums = [
        f"CASE WHEN {all_counted(name, count)} THEN SUM(COALESCE({count}, 0))::int END"
        for name, count in counts.items()
    ]
    return (*means, *count_sums)


def _named(expressions: Iterable[str], names: Iterable[str]) -> str:
    return ", ".join(
        f"{expression} AS {name}" for expression, name in zip(expressions, names, strict=True)
    )


#: Sort and hash memory for a history computed from the samples: more than the
#: server's default, so grouping a short window's samples stays in memory
#: rather than spilling to temporary files.
HISTORY_WORK_MEM = "64MB"


async def _history_from_samples(
    conn: Any, since: int, node: str, retired: Sequence[str], bucket_ms: int
) -> dict[str, list[dict[str, Any]]]:
    """One point per GPU, engine and host and *bucket_ms* bucket: the means of its samples.

    A point's ``ts`` is its bucket's start. An engine's point also has
    ``ttft_n``, how many requests began answering in it, which its
    ``ttft_avg_s`` is the mean over. The rest of the caller's transaction may
    sort and hash in :data:`HISTORY_WORK_MEM` (outside a transaction the
    setting does nothing).
    """
    await conn.execute(f"SET LOCAL work_mem = '{HISTORY_WORK_MEM}'")
    lower = since // SAMPLE_MS
    gpu = await conn.fetch(
        "SELECT g.node_id, g.gpu_index, g.id AS gpu_id, h.* FROM ("
        f"SELECT s.gpu_id AS id, s.ts / $4 * $4 AS ts, {_named(_GPU_MEANS, GPU_ROLLUP_FIELDS)} "
        "FROM openinfra_gpu_samples s "
        f"WHERE s.gpu_id = ANY({_GPU_IDS}) AND s.bucket >= $1 AND s.ts >= $2 "
        "GROUP BY s.gpu_id, s.ts / $4"
        ") h JOIN openinfra_gpus g ON g.id = h.id "
        "ORDER BY g.node_id, g.gpu_index, g.id, h.ts",
        lower,
        since,
        node,
        bucket_ms,
    )
    engine = await conn.fetch(
        "SELECT sv.node_id, sv.id AS server_id, sv.name, h.* FROM ("
        "SELECT s.engine_id AS id, s.ts / $5 * $5 AS ts, "
        f"{_named(_ENGINE_MEANS, (name for name, _ in ENGINE_HISTORY))}, "
        f"{_TTFT_COUNT} AS ttft_n "
        "FROM openinfra_engine_samples s "
        f"WHERE s.engine_id = ANY({_ENGINE_IDS}) AND s.bucket >= $1 AND s.ts >= $2 "
        "GROUP BY s.engine_id, s.ts / $5"
        ") h JOIN openinfra_engines sv ON sv.id = h.id "
        "ORDER BY sv.name NULLS FIRST, sv.id, h.ts",
        lower,
        since,
        node,
        list(retired),
        bucket_ms,
    )
    cpu = await conn.fetch(
        "SELECT n.id AS node_id, h.* FROM ("
        f"SELECT s.node_id AS id, s.ts / $4 * $4 AS ts, {_named(_CPU_MEANS, CPU_HISTORY)} "
        "FROM openinfra_cpu_samples s "
        f"WHERE s.node_id = ANY({_NODE_IDS}) AND s.bucket >= $1 AND s.ts >= $2 "
        "GROUP BY s.node_id, s.ts / $4"
        ") h JOIN openinfra_nodes n ON n.id = h.id "
        "ORDER BY n.id, h.ts",
        lower,
        since,
        node,
        bucket_ms,
    )
    return {
        "gpu": await _points(gpu),
        "sglang": await _points(engine),
        "cpu": await _points(cpu),
    }


async def _history_rebucketed(
    conn: Any, grain: int, base: int, since: int, node: str, retired: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """One point per GPU, engine and host and *grain* bucket from *since*, from the *base* rollups.

    *base* divides *grain*. A point weighs its rollups as an hour weighs its
    20-minute ones (:func:`_rollup_means`), and its ``ts`` is its bucket's start.
    """
    engine_values = tuple(name for name, _ in ENGINE_HISTORY)
    gpu_means = _named(_rollup_means(GPU_ROLLUP_FIELDS), GPU_ROLLUP_FIELDS)
    engine_means = _named(
        _rollup_means(engine_values, _TTFT_COUNTS), (*engine_values, *_TTFT_COUNTS.values())
    )
    cpu_means = _named(_rollup_means(CPU_HISTORY), CPU_HISTORY)
    gpu = await conn.fetch(
        "SELECT g.node_id, g.gpu_index, g.id AS gpu_id, h.* FROM ("
        f"SELECT gpu_id AS id, bucket_ts / $4 * $4 AS ts, {gpu_means} "
        "FROM openinfra_gpu_rollups "
        f"WHERE gpu_id = ANY({_GPU_IDS}) AND grain = $1 AND bucket_ts >= $2 "
        "GROUP BY gpu_id, bucket_ts / $4"
        ") h JOIN openinfra_gpus g ON g.id = h.id "
        "ORDER BY g.node_id, g.gpu_index, g.id, h.ts",
        base,
        since,
        node,
        grain,
    )
    engine = await conn.fetch(
        "SELECT sv.node_id, sv.id AS server_id, sv.name, h.* FROM ("
        f"SELECT engine_id AS id, bucket_ts / $5 * $5 AS ts, {engine_means} "
        "FROM openinfra_engine_rollups "
        f"WHERE engine_id = ANY({_ENGINE_IDS}) AND grain = $1 AND bucket_ts >= $2 "
        "GROUP BY engine_id, bucket_ts / $5"
        ") h JOIN openinfra_engines sv ON sv.id = h.id "
        "ORDER BY sv.name NULLS FIRST, sv.id, h.ts",
        base,
        since,
        node,
        list(retired),
        grain,
    )
    cpu = await conn.fetch(
        "SELECT n.id AS node_id, h.* FROM ("
        f"SELECT node_id AS id, bucket_ts / $4 * $4 AS ts, {cpu_means} "
        "FROM openinfra_cpu_rollups "
        f"WHERE node_id = ANY({_NODE_IDS}) AND grain = $1 AND bucket_ts >= $2 "
        "GROUP BY node_id, bucket_ts / $4"
        ") h JOIN openinfra_nodes n ON n.id = h.id "
        "ORDER BY n.id, h.ts",
        base,
        since,
        node,
        grain,
    )
    return {
        "gpu": await _points(gpu),
        "sglang": await _points(engine),
        "cpu": await _points(cpu),
    }


async def _history_from_rollups(
    conn: Any, grain: int, since: int, node: str, retired: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """One point per GPU, engine and host and *grain* bucket, from the rollups.

    At a rollup grain each rollup from *since* on is a point. At a multiple of
    one, the points are the hourly rollups (or, for a grain that is not a
    multiple of an hour, the 20-minute ones) gathered into whole *grain*
    buckets from the one holding *since* (:func:`_history_rebucketed`). An
    engine's ``ttft_n`` is NULL for a rollup written before there was one.
    """
    if grain not in (GRAIN_20M, GRAIN_1H):
        base = GRAIN_1H if grain % GRAIN_1H == 0 else GRAIN_20M
        return await _history_rebucketed(
            conn, grain, base, bucket_start(since, grain), node, retired
        )
    gpu = await conn.fetch(
        "SELECT g.node_id, g.gpu_index, r.gpu_id, r.bucket_ts AS ts, "
        f"{_columns(f'r.{name}' for name in GPU_ROLLUP_FIELDS)} "
        "FROM openinfra_gpu_rollups r JOIN openinfra_gpus g ON g.id = r.gpu_id "
        "WHERE r.grain = $1 AND r.bucket_ts >= $2 AND ($3 = '' OR g.node_id = $3) "
        "ORDER BY g.node_id, g.gpu_index, r.bucket_ts",
        grain,
        since,
        node,
    )
    engine = await conn.fetch(
        "SELECT sv.node_id, r.engine_id AS server_id, sv.name, r.bucket_ts AS ts, "
        f"{_columns(f'r.{name}' for name, _ in ENGINE_HISTORY)}, r.ttft_n "
        "FROM openinfra_engine_rollups r JOIN openinfra_engines sv ON sv.id = r.engine_id "
        "WHERE r.grain = $1 AND r.bucket_ts >= $2 AND ($3 = '' OR sv.node_id = $3) "
        "AND NOT (sv.id = ANY($4::text[])) "
        "ORDER BY sv.name NULLS FIRST, r.bucket_ts",
        grain,
        since,
        node,
        list(retired),
    )
    cpu = await conn.fetch(
        f"SELECT node_id, bucket_ts AS ts, {_columns(CPU_HISTORY)} "
        "FROM openinfra_cpu_rollups "
        "WHERE grain = $1 AND bucket_ts >= $2 AND ($3 = '' OR node_id = $3) "
        "ORDER BY node_id, bucket_ts",
        grain,
        since,
        node,
    )
    return {
        "gpu": await _points(gpu),
        "sglang": await _points(engine),
        "cpu": await _points(cpu),
    }


#: The spacing of a history window's points, by the longest window drawn at
#: it; longer windows are drawn an hour apart. Up to three hours they are
#: computed from the samples, beyond from the rollups.
HISTORY_GRAINS: tuple[tuple[float, int], ...] = (
    (0.25, 5_000),
    (0.5, 10_000),
    (1.0, 20_000),
    (3.0, GRAIN_1M),
    (24.0, GRAIN_20M),
)


def history_grain(hours: float) -> int:
    """The spacing of the points of a window of *hours* (:data:`HISTORY_GRAINS`)."""
    for longest, grain in HISTORY_GRAINS:
        if hours <= longest:
            return grain
    return GRAIN_1H


#: The spacings a reader may ask a history at instead of its window's own,
#: down to the samples' one second.
HISTORY_GRAIN_CHOICES: tuple[int, ...] = (
    SAMPLE_MS,
    5_000,
    10_000,
    20_000,
    GRAIN_1M,
    5 * GRAIN_1M,
    GRAIN_20M,
    GRAIN_1H,
)


def history_points(hours: float, grain: int) -> float:
    """The points one series has over *hours* at one per *grain* milliseconds."""
    return hours * 3_600_000 / grain


#: The longest window, in hours, whose history is computed from the
#: per-second samples. A longer one is read from the rollups alone, so no read
#: groups days of samples: at a spacing finer than theirs, its points are the
#: 20-minute rollups.
HISTORY_SAMPLE_HOURS = 24.0


async def load_history(
    conn: Any,
    hours: float,
    *,
    grain: int | None = None,
    node: str = "",
    retired: Sequence[str] = (),
    now: int,
    sample_hours: float | None = HISTORY_SAMPLE_HOURS,
) -> dict[str, Any]:
    """The time series of the last *hours*, with ``grain_ms``, the spacing of their points.

    Each point is the mean of the samples in it; an engine's ``ttft_n`` says
    how many requests began answering in them, the weight of its
    ``ttft_avg_s`` in a mean over points. The spacing is *grain* when given
    (one of :data:`HISTORY_GRAIN_CHOICES`, or a multiple of 20 minutes), else
    the window's own (:func:`history_grain`). Points a multiple of 20 minutes
    apart come from the rollups, closer ones from the samples, but only in a
    window of up to *sample_hours* (``None``: any): a longer window is drawn
    20 minutes apart instead, from the rollups, and ``grain_ms`` says so.
    While the rollups hold nothing for the window, its points are computed
    from the samples, of its last *sample_hours* at most: a minute apart for
    the window's own spacing, at *grain* when one was asked for.
    """
    since = now - int(hours * 3_600_000)
    asked = grain is not None
    grain = history_grain(hours) if grain is None else grain
    long_window = sample_hours is not None and hours > sample_hours
    if grain % GRAIN_20M == 0 or long_window:
        served = grain if grain % GRAIN_20M == 0 else GRAIN_20M
        rows = await _history_from_rollups(conn, served, since, node, retired)
        if any(rows.values()):
            return {"grain_ms": served, **rows}
        grain = grain if asked else GRAIN_1M
        if long_window:
            since = now - int(sample_hours * 3_600_000)
    rows = await _history_from_samples(conn, bucket_start(since, grain), node, retired, grain)
    return {"grain_ms": grain, **rows}


# --- rollups -----------------------------------------------------------------

_ENGINE_ROLLUP_COLUMNS = (*(name for name, _ in ENGINE_HISTORY), *ENGINE_SUMS)
#: The four rate sums a rollup keeps for the served totals, in ENGINE_SUMS order.
_ENGINE_ROLLUP_SUMS = (
    "SUM(COALESCE(s.req_per_min, 0))",
    "SUM(COALESCE(s.cached_prefill_tps, 0))",
    f"SUM({_uncached_prefill('s')})",
    "SUM(COALESCE(s.gen_throughput, 0))",
)

#: A grain's buckets in [$2, $3) (sample buckets), from their samples: the
#: means of each bucket's samples and their count, for engines also the four
#: rate sums, the count of samples with a time to first token and the span
#: the samples cover.
_FROM_SAMPLES: dict[str, str] = {
    "gpu": (
        "INSERT INTO openinfra_gpu_rollups "
        f"(grain, bucket_ts, gpu_id, samples, {_columns(GPU_ROLLUP_FIELDS)}) "
        f"SELECT $1, s.ts / $1 * $1, s.gpu_id, COUNT(*)::int, {_columns(_GPU_MEANS)} "
        "FROM openinfra_gpu_samples s "
        "WHERE s.gpu_id = ANY(ARRAY(SELECT id FROM openinfra_gpus)) "
        "AND s.bucket >= $2 AND s.bucket < $3 "
        "GROUP BY s.gpu_id, s.ts / $1 "
        "ON CONFLICT (grain, bucket_ts, gpu_id) DO UPDATE SET samples = EXCLUDED.samples, "
        + _excluded(GPU_ROLLUP_FIELDS)
    ),
    "engine": (
        "INSERT INTO openinfra_engine_rollups "
        f"(grain, bucket_ts, engine_id, samples, {_columns(_ENGINE_ROLLUP_COLUMNS)}, "
        "ttft_n, first_ts, last_ts) "
        "SELECT $1, s.ts / $1 * $1, s.engine_id, COUNT(*)::int, "
        f"{_columns((*_ENGINE_MEANS, *_ENGINE_ROLLUP_SUMS))}, {_TTFT_COUNT}, "
        "MIN(s.ts), MAX(s.ts) "
        "FROM openinfra_engine_samples s "
        "WHERE s.engine_id = ANY(ARRAY(SELECT id FROM openinfra_engines)) "
        "AND s.bucket >= $2 AND s.bucket < $3 "
        "GROUP BY s.engine_id, s.ts / $1 "
        "ON CONFLICT (grain, bucket_ts, engine_id) DO UPDATE SET samples = EXCLUDED.samples, "
        + _excluded((*_ENGINE_ROLLUP_COLUMNS, "ttft_n", "first_ts", "last_ts"))
    ),
    "cpu": (
        "INSERT INTO openinfra_cpu_rollups "
        f"(grain, bucket_ts, node_id, samples, {_columns(CPU_HISTORY)}) "
        f"SELECT $1, s.ts / $1 * $1, s.node_id, COUNT(*)::int, {_columns(_CPU_MEANS)} "
        "FROM openinfra_cpu_samples s "
        "WHERE s.node_id = ANY(ARRAY(SELECT id FROM openinfra_nodes)) "
        "AND s.bucket >= $2 AND s.bucket < $3 "
        "GROUP BY s.node_id, s.ts / $1 "
        "ON CONFLICT (grain, bucket_ts, node_id) DO UPDATE SET samples = EXCLUDED.samples, "
        + _excluded(CPU_HISTORY)
    ),
}


def _hourly(
    table: str,
    key: str,
    values: tuple[str, ...],
    sums: tuple[str, ...] = (),
    *,
    counts: dict[str, str] | None = None,
    spans: bool = False,
) -> str:
    """Hours from bucket $3 on, from their 20-minute rollups ($2): their means, weighted by samples.

    The means are :func:`_rollup_means`'s. The samples are the 20-minute
    rollups' sum, as are the rate sums; with *spans*, the hour's span runs from
    its first rollup's first sample to its last rollup's last.
    """
    counts = counts or {}
    aggregated = (*sums, *(("first_ts", "last_ts") if spans else ()))
    aggregate = {"first_ts": "MIN", "last_ts": "MAX"}
    totals = [f"{aggregate.get(name, 'SUM')}({name})" for name in aggregated]
    columns = (*values, *counts.values(), *aggregated)
    return (
        f"INSERT INTO {table} (grain, bucket_ts, {key}, samples, {_columns(columns)}) "
        f"SELECT $1, bucket_ts / $1 * $1, {key}, SUM(samples)::int, "
        f"{_columns((*_rollup_means(values, counts), *totals))} "
        f"FROM {table} WHERE grain = $2 AND bucket_ts >= $3 "
        f"GROUP BY {key}, bucket_ts / $1 "
        f"ON CONFLICT (grain, bucket_ts, {key}) DO UPDATE SET samples = EXCLUDED.samples, "
        + _excluded(columns)
    )


_HOURLY_FROM_20M: dict[str, str] = {
    "gpu": _hourly("openinfra_gpu_rollups", "gpu_id", GPU_ROLLUP_FIELDS),
    "engine": _hourly(
        "openinfra_engine_rollups",
        "engine_id",
        tuple(name for name, _ in ENGINE_HISTORY),
        ENGINE_SUMS,
        counts=_TTFT_COUNTS,
        spans=True,
    ),
    "cpu": _hourly("openinfra_cpu_rollups", "node_id", CPU_HISTORY),
}

_ROLLUP_TABLES = {
    "gpu": "openinfra_gpu_rollups",
    "engine": "openinfra_engine_rollups",
    "cpu": "openinfra_cpu_rollups",
}


def rollup_floor(grain: int, now: int) -> int:
    """The oldest bucket a refresh computes for *grain*: its backfill horizon."""
    hours = ROLLUP_20M_BACKFILL_HOURS if grain == GRAIN_20M else ROLLUP_1H_BACKFILL_HOURS
    return bucket_start(now - hours * 3_600_000, grain)


async def _rollup_since(conn: Any, kind: str, grain: int, now: int) -> int:
    """The first bucket a refresh recomputes.

    Every bucket before the newest one with a row was refreshed after it ended,
    so only that one and those after it can still change. The one before the
    current bucket is always included, for a flush that committed late.
    """
    floor = rollup_floor(grain, now)
    newest = await conn.fetchval(
        f"SELECT MAX(bucket_ts) FROM {_ROLLUP_TABLES[kind]} WHERE grain = $1", grain
    )
    current = bucket_start(now, grain)
    if newest is None:
        return floor
    return max(floor, min(newest, current - grain))


async def refresh_rollups(conn: Any, now: int) -> None:
    """Bring the 20-minute and then the hourly rollups up to *now*."""
    for grain in (GRAIN_20M, GRAIN_1H):
        for kind in ("gpu", "engine", "cpu"):
            since = await _rollup_since(conn, kind, grain, now)
            # Past the 20-minute backfill the 20-minute rollups can have a gap
            # (the job was down longer than that), so those hours come from the
            # samples.
            if grain == GRAIN_1H and since >= rollup_floor(GRAIN_20M, now):
                await conn.execute(_HOURLY_FROM_20M[kind], GRAIN_1H, GRAIN_20M, since)
                continue
            end = bucket_start(now, grain) + grain
            await conn.execute(_FROM_SAMPLES[kind], grain, since // SAMPLE_MS, end // SAMPLE_MS)


#: Every per-second bucket of a time since 2001 is at least this, and every
#: 6-second bucket of a time before 2160 below it.
_PER_SECOND_FLOOR = 1_000_000_000
_SAMPLE_TABLES = (
    ("openinfra_cpu_samples", "node_id", "openinfra_nodes"),
    ("openinfra_gpu_samples", "gpu_id", "openinfra_gpus"),
    ("openinfra_engine_samples", "engine_id", "openinfra_engines"),
)


def _count(status: str) -> int:
    """The row count of a ``DELETE n`` or ``UPDATE n`` status."""
    return int(status.split()[-1])


async def convert_six_second_buckets(conn: Any) -> int:
    """Give samples with a 6-second bucket their second's; how many there were.

    Revision ``0027_openinfra_archives`` converted those stored before it. The
    release before writes more while it still serves during an upgrade;
    left as they are they would read as decades old. They all sit below every
    per-second bucket, so each key costs one index probe while there are none.
    A sample whose second already has one of its own gives way to it.
    """
    found = 0
    for table, key, identities in _SAMPLE_TABLES:
        keys = f"ARRAY(SELECT id FROM {identities})"
        found += _count(
            await conn.execute(
                f"DELETE FROM {table} o WHERE o.{key} = ANY({keys}) AND o.bucket < $1 "
                "AND o.bucket = o.ts / 6000 "
                f"AND EXISTS (SELECT 1 FROM {table} n WHERE n.{key} = o.{key} "
                "AND n.bucket = o.ts / 1000)",
                _PER_SECOND_FLOOR,
            )
        )
        found += _count(
            await conn.execute(
                f"UPDATE {table} SET bucket = ts / 1000 "
                f"WHERE {key} = ANY({keys}) AND bucket < $1 AND bucket = ts / 6000",
                _PER_SECOND_FLOOR,
            )
        )
    return found
