"""OpenInfra's tables, and the snapshot documents its store takes in: a node's ``body`` and
an ``engine`` in it.

They lived in ``tests/integration/serving/openinfra/test_openinfra_store_postgres.py``,
which other test modules imported. Imported from a test module, the helpers loaded a
second copy of it; from here there is one.
"""

from __future__ import annotations

TABLES = (
    "openinfra_nodes",
    "openinfra_gpus",
    "openinfra_engines",
    "openinfra_cpu_samples",
    "openinfra_gpu_samples",
    "openinfra_engine_samples",
    "openinfra_request_events",
    "openinfra_gpu_rollups",
    "openinfra_engine_rollups",
    "openinfra_cpu_rollups",
    "openinfra_archives",
)


def body(
    *,
    node: str = "node-a",
    gpus: list[dict] | None = None,
    engines: list[dict] | None = None,
    cpu: dict | None = None,
    **node_fields,
) -> dict:
    return {
        "node": {"id": node, "cpu": cpu or {"cpu_util_pct": 10}, **node_fields},
        "gpus": gpus if gpus is not None else [{"index": 0, "utilization_pct": 50}],
        "sglang": engines or [],
    }


def engine(
    engine_id: str = "chat-a",
    *,
    name: str = "chat-model",
    node: str = "node-a",
    requests: list[dict] | None = None,
    **metrics,
) -> dict:
    out = {
        "server": {
            "id": engine_id,
            "node_id": node,
            "name": name,
            "engine": "sglang",
            "gpu_indexes": "0",
        },
        "metrics": {"num_running_reqs": 1, **metrics},
    }
    if requests is not None:
        out["requests"] = requests
    return out
