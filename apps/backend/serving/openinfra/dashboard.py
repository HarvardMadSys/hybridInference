"""The documents the OpenInfra routes serve, built from :mod:`serving.openinfra.store`.

The shapes are those of the dashboard's original Worker, whose page the
console's ``/openinfra`` page replaces, so a reader of either knows the other:

- the dashboard (:func:`build_dashboard`): the fleet's state (``healthy``,
  ``busy``, ``degraded`` or ``offline``), fleet-wide figures in ``kpis``, every
  host, GPU and engine (``sglang``, which holds vLLM engines too), the requests
  and tokens served in the last hour and day, and recent requests;
- the history (:func:`build_history`): time series for GPUs, engines and
  hosts, one point per ``grain_ms``, the window's own spacing or the one
  asked for;
- an engine's requests (:func:`build_requests`): every request event the
  database keeps for one engine, newest first, of which the dashboard lists
  only the newest;
- the export (:func:`build_export`): identities, served totals and the
  history of the last days, for an administrator to download.

Engines come in the deployment's tab order (``OPENINFRA_ENGINE_ORDER``, by
name), the unlisted ones after, the busiest first: by the tokens their tab
served in the last day, then by name. Retired engines are left out everywhere.

Anyone may read the dashboard, so it lists of each host, GPU and engine only
the fields named here (:data:`_NODE_OUT`, :data:`_GPU_OUT`,
:data:`_ENGINE_OUT`), never a whole row: what a reporter sends that the page
does not show, such as a host's ``metadata``, a GPU's ``uuid`` and
``processes`` or the ``endpoint`` an engine is scraped at, stays in the
database, and so does a column a later revision adds.

**Engine aliases.** An engine without a configured id is named after the URL
it is scraped at, or ``<node_id>:<host>:<port>``, and its name defaults to its
id: an address on the host's network, which may even carry credentials. The
dashboard, the history and an engine's requests (:class:`PublicNames`) never
carry an engine id, name or model that looks like an address
(:func:`looks_like_address`): each such value is replaced by its alias,
``engine-`` and a hash of it keyed by ``API_KEY_SECRET``
(:func:`engine_alias`), the same in every process and after a restart, and
which no guess at the address can be checked against. The tables keep the
stored ids, so an engine's history continues, and
``GET /public-openinfra/requests`` takes the alias (:func:`public_engine_ids`).
The export, an administrator's download, lists the stored ids.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import re
import time
from typing import TYPE_CHECKING, Any

from serving.config.settings import get_settings
from serving.openinfra import config, fields, store

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

#: The widest history window, in hours (7 days).
MAX_HISTORY_HOURS = 24 * 7
#: The narrowest history window, in hours.
MIN_HISTORY_HOURS = 0.25
#: The history window when none is asked for.
DEFAULT_HISTORY_HOURS = 2.0
#: The longest export, in days.
MAX_EXPORT_DAYS = 30

#: Queued requests past which the fleet is degraded, and busy.
_DEGRADED_QUEUE = 1500
_BUSY_QUEUE = 200
#: Mean GPU utilization past which the fleet is busy.
_BUSY_UTIL_PCT = 80


def now_ms() -> int:
    """The current time in milliseconds since the epoch."""
    return int(time.time() * 1000)


#: What marks an engine's id, name or model as an address: a URL's scheme, user
#: information, an IPv6 address written with ``::``, a port after a host (or
#: the index ``--sglang-url`` puts there for a URL without one), and an IPv4
#: address. A model such as ``qwen2.5:7b`` has none of them.
_ADDRESS_MARK = re.compile(
    r"://"
    r"|@"
    r"|::"
    r"|:\d{1,5}(?![\w.-])"
    r"|(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])"
)
#: What an alias's key is derived from, beside ``API_KEY_SECRET``.
_ALIAS_CONTEXT = b"hybridinference:openinfra-engine-alias:v1\x00"
#: What every alias starts with.
ALIAS_PREFIX = "engine-"
#: The hex digits of the keyed hash an alias keeps: 48 bits, plenty to tell a
#: fleet's engines apart.
_ALIAS_DIGITS = 12


def looks_like_address(value: str) -> bool:
    """Whether *value*, an engine's id, name or model, looks like a URL or a host's address."""
    return _ADDRESS_MARK.search(value) is not None


def alias_key() -> bytes:
    """The key aliases are hashed with, derived from ``API_KEY_SECRET``.

    Every process of a deployment derives the same one, and so after a
    restart: the secret cannot change once set. Without one, no alias can be
    made, and the documents that would need one are not served.

    Raises:
        ValueError: ``API_KEY_SECRET`` is not set.
    """
    secret = get_settings().api_key_secret
    if not secret.strip():
        raise ValueError("API_KEY_SECRET must be set to name OpenInfra engines in public")
    return hashlib.sha256(_ALIAS_CONTEXT + secret.encode()).digest()


def engine_alias(value: str, key: bytes | None = None) -> str:
    """The public alias of *value*: ``engine-`` and its keyed hash, with *key* or :func:`alias_key`.

    Keyed, so that no one who guesses an address can check the guess against
    the alias.
    """
    digest = hmac.new(
        key if key is not None else alias_key(),
        value.encode("utf-8", "surrogatepass"),
        hashlib.sha256,
    ).hexdigest()
    return f"{ALIAS_PREFIX}{digest[:_ALIAS_DIGITS]}"


class PublicNames:
    """Engine ids, names and models as the public documents carry them.

    A value that looks like an address (:func:`looks_like_address`) becomes its
    alias (:func:`engine_alias`); any other, and anything not a string, is kept.
    The same value always gets the same alias, so a name shared by several
    engines still names one tab. Each value is worked out once per document, as
    a history repeats an engine's id on every point.
    """

    def __init__(self) -> None:
        """Start with no value worked out, and no key derived until one is needed."""
        self._key: bytes | None = None
        self._seen: dict[str, str] = {}

    def __call__(self, value: Any) -> Any:
        """*value* as the public documents carry it."""
        if not isinstance(value, str):
            return value
        public = self._seen.get(value)
        if public is None:
            public = value
            if looks_like_address(value):
                if self._key is None:
                    self._key = alias_key()
                public = engine_alias(value, self._key)
            self._seen[value] = public
        return public


def public_engine_ids(engine_ids: Iterable[str]) -> dict[str, str]:
    """The stored id of each engine of *engine_ids*, by the id the public documents give it.

    An engine named by an address is found by its alias only: a public read
    that takes an engine never confirms a guess at the address.
    """
    public = PublicNames()
    return {public(engine_id): engine_id for engine_id in engine_ids}


def _finite(values: Iterable[Any]) -> list[float]:
    return [
        float(v)
        for v in values
        if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
    ]


def _avg(values: Iterable[Any]) -> float | None:
    numbers = _finite(values)
    return sum(numbers) / len(numbers) if numbers else None


def _sum(values: Iterable[Any]) -> float:
    return sum(_finite(values))


#: The served totals that count as tokens, as the page adds them up: prompt
#: tokens read from the cache and computed, and generated tokens.
_TOKEN_KEYS = ("cache_tokens", "prefill_tokens", "decode_tokens")


def served_tokens(served: dict[str, Any], window: str = "day") -> dict[str, float]:
    """Tokens each engine served in *window* (``hour`` or ``day``), by engine id."""
    return {
        server["id"]: float(sum(server[window].get(key) or 0 for key in _TOKEN_KEYS))
        for server in served.get("servers", ())
    }


def order_engines(
    engines: Sequence[dict[str, Any]],
    order: Sequence[str] = (),
    tokens: Mapping[str, float] | None = None,
) -> list[dict[str, Any]]:
    """*engines* in tab order.

    Those *order* names first, as listed; then the rest busiest first, by the
    *tokens* (by engine id) of every engine sharing their tab, a name; then by
    name, so a deployment without traffic keeps a stable place.
    """
    position = {name: i for i, name in enumerate(order)}
    tokens = tokens or {}
    by_tab: dict[str, float] = {}
    for engine in engines:
        label = engine.get("name") or engine["id"]
        by_tab[label] = by_tab.get(label, 0.0) + tokens.get(engine["id"], 0.0)

    def key(engine: dict[str, Any]) -> tuple[int, float, str, str]:
        label = engine.get("name") or engine["id"]
        rank = position.get(label, position.get(engine["id"], len(position)))
        busy = 0.0 if rank < len(position) else -by_tab[label]
        return rank, busy, str(label).casefold(), engine["id"]

    return sorted(engines, key=key)


#: What the dashboard lists of a host. Not its ``metadata``, which is the
#: reporter's own description of itself, nor when it was first seen.
_NODE_OUT = ("id", "hostname", "region", "cluster", "status", "last_seen_at", *fields.CPU_FIELDS)

#: What the dashboard lists of a GPU, after its host's ``hostname``, ``region``
#: and ``cluster``. Not its ``uuid``, a serial number that identifies the
#: card, nor its ``processes``, the programs running on it.
_GPU_OUT = (
    "id",
    "node_id",
    "hostname",
    "region",
    "cluster",
    "gpu_index",
    "name",
    "driver",
    "memory_total_mb",
    "utilization_pct",
    "memory_util_pct",
    "memory_used_mb",
    "temperature_c",
    "power_w",
    "power_limit_w",
    "fan_speed_pct",
    "clocks_sm_mhz",
    "clocks_mem_mhz",
    "ecc_errors",
    "pstate",
    "status",
    "last_seen_at",
    "tensor_active",
    "dram_active",
    "pcie_tx_bps",
    "pcie_rx_bps",
    "nvlink_tx_bps",
    "nvlink_rx_bps",
    "sm_occupancy",
)


def _gpu(gpu: dict[str, Any], node: dict[str, Any] | None) -> dict[str, Any]:
    located = {
        **gpu,
        "hostname": node["hostname"] if node else gpu["node_id"],
        "region": node["region"] if node else None,
        "cluster": node["cluster"] if node else None,
    }
    return {key: located.get(key) for key in _GPU_OUT}


#: What the dashboard lists of an engine, after its host's ``hostname`` and
#: ``region``. Not its ``endpoint``, the address it is scraped at.
_ENGINE_OUT = (
    "id",
    "node_id",
    "hostname",
    "region",
    "name",
    "model_name",
    "engine",
    "status",
    "num_running_reqs",
    "num_queue_reqs",
    "num_used_tokens",
    "token_usage",
    "gen_throughput",
    "cache_hit_rate",
    "prompt_tokens_total",
    "generation_tokens_total",
    "ttft_avg_s",
    "queue_avg_s",
    "prefill_avg_s",
    "e2e_latency_avg_s",
    "tpot_avg_s",
    "gpu_indexes",
    "sm_util_pct",
    "max_total_num_tokens",
    "num_active_tokens",
    "num_waiting_uncached_tokens",
    "prefill_tps",
    "spec_accept_length",
    "sglang_util_pct",
    "max_running_requests",
    "weight_gb",
    "kv_cache_gb",
    "spec_accept_rate",
    "req_per_min",
    "cached_prefill_tps",
    "chunked_prefill_avg_s",
    "hicache_host_used",
    "hicache_host_total",
    "device_cached_tps",
    "host_cached_tps",
    "loadback_tps",
    "evict_tps",
    "backup_tps",
    "prompt_tokens_avg",
    "uncached_prompt_tokens_avg",
    "generation_tokens_avg",
    "http_error_per_min",
    "retracts",
    "last_seen_at",
)


#: What names an engine in :data:`_ENGINE_OUT`, given as :class:`PublicNames` has it.
_ENGINE_NAMES = ("id", "name", "model_name")


def _engine(
    engine: dict[str, Any], node: dict[str, Any] | None, public: PublicNames
) -> dict[str, Any]:
    located = {
        **engine,
        "hostname": node["hostname"] if node else engine["node_id"],
        "region": node["region"] if node else None,
    }
    listed = {key: located.get(key) for key in _ENGINE_OUT}
    for key in _ENGINE_NAMES:
        listed[key] = public(listed[key])
    return listed


def _served(served: dict[str, Any], public: PublicNames) -> dict[str, Any]:
    return {
        **served,
        "servers": [
            {**server, "id": public(server["id"]), "name": public(server.get("name"))}
            for server in served.get("servers", ())
        ],
    }


def _requests(requests: Iterable[dict[str, Any]], public: PublicNames) -> list[dict[str, Any]]:
    return [
        {**event, "server_id": public(event["server_id"]), "model": public(event.get("model"))}
        for event in requests
    ]


def fleet_state(gpus: Sequence[dict[str, Any]], queued: float, mean_util: float | None) -> str:
    """``offline`` with no GPU reporting, else ``degraded``, ``busy`` or ``healthy``."""
    if not any(gpu["status"] != "offline" for gpu in gpus):
        return "offline"
    if any(gpu["status"] == "degraded" for gpu in gpus) or queued > _DEGRADED_QUEUE:
        return "degraded"
    if queued > _BUSY_QUEUE or (mean_util or 0) > _BUSY_UTIL_PCT:
        return "busy"
    return "healthy"


def _node(node: dict[str, Any], gpus: Sequence[dict[str, Any]]) -> dict[str, Any]:
    own = [gpu for gpu in gpus if gpu["node_id"] == node["id"]]
    return {
        **{key: node.get(key) for key in _NODE_OUT},
        "gpu_count": len(own),
        "avg_utilization_pct": _avg(gpu["utilization_pct"] for gpu in own),
    }


async def build_dashboard(
    conn: Any,
    *,
    retired: Sequence[str] = (),
    order: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, Any]:
    """The current state of every host, GPU and engine, with served totals and recent requests.

    ``request_shape`` summarizes those requests per engine over the last
    :data:`~serving.openinfra.store.REQUEST_SHAPE_MS`: how many tokens one reads,
    reuses from cache and writes.
    """
    now = now_ms() if now is None else now
    nodes, gpus, engines = await store.load_snapshot(conn, retired=retired, now=now)
    served = await store.load_served(conn, retired=retired, now=now)
    engines = order_engines(engines, order, served_tokens(served))
    engine_ids = [(engine["id"], engine.get("server_id") or engine["id"]) for engine in engines]
    requests = await store.load_recent_requests(conn, engine_ids)
    shapes = await store.load_request_shapes(conn, engine_ids, now - store.REQUEST_SHAPE_MS)
    node_by_id = {node["id"]: node for node in nodes}

    online_gpus = [gpu for gpu in gpus if gpu["status"] != "offline"]
    online_engines = [engine for engine in engines if engine["status"] != "offline"]
    # An offline engine keeps the last figures it reported; none of them is live.
    queued = _sum(engine["num_queue_reqs"] for engine in online_engines)
    mean_util = _avg(gpu["utilization_pct"] for gpu in online_gpus)
    public = PublicNames()
    return {
        "generated_at": now,
        "fleet": fleet_state(gpus, queued, mean_util),
        "kpis": {
            "nodes": len(nodes),
            "nodes_online": sum(1 for node in nodes if node["status"] == "online"),
            "gpus": len(gpus),
            "gpus_online": len(online_gpus),
            "avg_utilization_pct": mean_util,
            "tensor_active": _avg(gpu["tensor_active"] for gpu in online_gpus),
            "dram_active": _avg(gpu["dram_active"] for gpu in online_gpus),
            "nvlink_gbps": _sum(
                (gpu["nvlink_tx_bps"] or 0) + (gpu["nvlink_rx_bps"] or 0) for gpu in online_gpus
            )
            / 1e9,
            "memory_used_mb": _sum(gpu["memory_used_mb"] for gpu in gpus),
            "memory_total_mb": _sum(gpu["memory_total_mb"] for gpu in gpus),
            "avg_temperature_c": _avg(gpu["temperature_c"] for gpu in online_gpus),
            "power_w": _sum(gpu["power_w"] for gpu in online_gpus),
            "sglang_servers": len(engines),
            "sglang_online": len(online_engines),
            "running_reqs": _sum(engine["num_running_reqs"] for engine in online_engines),
            "queue_reqs": queued,
            "gen_throughput": _sum(engine["gen_throughput"] for engine in online_engines),
            "token_usage": _avg(engine["token_usage"] for engine in online_engines),
            "cache_hit_rate": _avg(engine["cache_hit_rate"] for engine in online_engines),
            "used_tokens": _sum(engine["num_used_tokens"] for engine in online_engines),
            "max_tokens": _sum(engine["max_total_num_tokens"] for engine in online_engines),
            "active_tokens": _sum(engine["num_active_tokens"] for engine in online_engines),
            "waiting_tokens": _sum(
                engine["num_waiting_uncached_tokens"] for engine in online_engines
            ),
            "prefill_tps": _sum(engine["prefill_tps"] for engine in online_engines),
            "cpu_util_pct": _avg(node["cpu_util_pct"] for node in nodes),
            "load1": _avg(node["load1"] for node in nodes),
            "ram_used_mb": _sum(node["mem_used_mb"] for node in nodes),
            "ram_total_mb": _sum(node["mem_total_mb"] for node in nodes),
        },
        "nodes": [_node(node, gpus) for node in nodes],
        "gpus": [_gpu(gpu, node_by_id.get(gpu["node_id"])) for gpu in gpus],
        "sglang": [
            _engine(engine, node_by_id.get(engine["node_id"]), public) for engine in engines
        ],
        "served": _served(served, public),
        "requests": _requests(requests, public),
        "request_shape": {
            "window_ms": store.REQUEST_SHAPE_MS,
            "servers": [{**shape, "server_id": public(shape["server_id"])} for shape in shapes],
        },
    }


async def build_requests(
    conn: Any,
    engine_id: str,
    *,
    retired: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, Any] | None:
    """Every request event kept for *engine_id*, newest first; ``None`` for no such engine.

    *engine_id* is the stored id. A retired engine is no such engine. Its
    events are those the dashboard lists under it, up to
    :data:`~serving.openinfra.store.REQUESTS_KEPT`, and the engine is named as
    the dashboard names it (:class:`PublicNames`).
    """
    now = now_ms() if now is None else now
    if engine_id in retired:
        return None
    row = await conn.fetchrow(
        "SELECT id, server_id FROM openinfra_engines WHERE id = $1", engine_id
    )
    if row is None:
        return None
    requests = await store.load_recent_requests(
        conn, [(row["id"], row["server_id"] or row["id"])], limit=store.REQUESTS_KEPT
    )
    public = PublicNames()
    return {
        "generated_at": now,
        "engine": public(row["id"]),
        "kept": store.REQUESTS_KEPT,
        "requests": _requests(requests, public),
    }


def clamp_hours(hours: float) -> float:
    """A history window within [:data:`MIN_HISTORY_HOURS`, :data:`MAX_HISTORY_HOURS`]."""
    if not math.isfinite(hours):
        return DEFAULT_HISTORY_HOURS
    return min(MAX_HISTORY_HOURS, max(MIN_HISTORY_HOURS, hours))


async def build_history(
    conn: Any,
    hours: float,
    *,
    grain: int | None = None,
    node: str = "",
    retired: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, Any]:
    """The time series of the last *hours* (clamped), for every host or only *node*.

    One point per *grain* milliseconds when given, else at the window's own
    spacing, except that a window longer than a day is drawn 20 minutes apart
    at the finest (:func:`~serving.openinfra.store.load_history`); ``grain_ms``
    says which. An engine's points name it as the dashboard does
    (:class:`PublicNames`).
    """
    now = now_ms() if now is None else now
    history = await store.load_history(
        conn, clamp_hours(hours), grain=grain, node=node, retired=retired, now=now
    )
    public = PublicNames()
    # In place: the points were made for this document.
    for i, point in enumerate(history["sglang"], 1):
        point["server_id"] = public(point["server_id"])
        point["name"] = public(point.get("name"))
        if i % store.ROWS_PER_TURN == 0:
            await asyncio.sleep(0)
    return {"generated_at": now, **history}


def export_days(days: float) -> int:
    """The whole days an export of *days* covers: rounded, within 1 to :data:`MAX_EXPORT_DAYS`."""
    if not math.isfinite(days):
        return MAX_EXPORT_DAYS
    return min(MAX_EXPORT_DAYS, max(1, math.floor(days + 0.5)))


async def build_export(
    conn: Any,
    days: float,
    *,
    grain: int | None = None,
    retired: Sequence[str] = (),
    order: Sequence[str] = (),
    now: int | None = None,
) -> dict[str, Any]:
    """Identities, served totals and the history of the last *days* (1 to 30).

    The history has one point per *grain* milliseconds when given (one of
    :data:`~serving.openinfra.store.HISTORY_GRAIN_CHOICES`), else the window's
    own spacing, as :func:`build_history` has it. An administrator's download:
    engines keep their stored ids and names, aliases or not, and points closer
    than 20 minutes come from the samples over any number of days, where the
    page's history reads them for a day at most
    (:data:`~serving.openinfra.store.HISTORY_SAMPLE_HOURS`).
    """
    now = now_ms() if now is None else now
    whole_days = export_days(days)
    hours = whole_days * 24
    nodes, gpus, engines = await store.load_snapshot(conn, retired=retired, now=now)
    served = await store.load_served(conn, retired=retired, now=now)
    engines = order_engines(engines, order, served_tokens(served))
    history = await store.load_history(
        conn, hours, grain=grain, retired=retired, now=now, sample_hours=None
    )
    return {
        "exported_at": now,
        "days": whole_days,
        "hours": hours,
        "grain_ms": history["grain_ms"],
        # None: kept indefinitely, as the rollups always are.
        "retention": {
            "samples_hours": config.samples_kept_hours(),
            "rollup_20m_hours": None,
            "rollup_1h_hours": None,
        },
        "nodes": [
            {
                key: node[key]
                for key in ("id", "hostname", "region", "cluster", "status", "last_seen_at")
            }
            for node in nodes
        ],
        "gpus": [
            {key: gpu[key] for key in ("id", "node_id", "gpu_index", "name", "status")}
            for gpu in gpus
        ],
        "servers": [
            {
                key: engine[key]
                for key in (
                    "id",
                    "node_id",
                    "name",
                    "model_name",
                    "engine",
                    "gpu_indexes",
                    "status",
                )
            }
            for engine in engines
        ],
        "served": served,
        "history": history,
    }
