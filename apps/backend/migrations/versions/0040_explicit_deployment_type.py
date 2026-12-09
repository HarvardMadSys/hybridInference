"""Replace persisted ``deployment_type = 'auto'`` values with explicit classifications.

Expand only. Earlier releases already accept ``'self_hosted'`` and
``'provider_api'`` everywhere routes are read or written, and ignore the new
``deployment_type_inferred`` boolean column, so backfilling existing ``'auto'``
rows and ``MODEL_CATALOG`` entries keeps the previous release working on the
migrated database.

- ``provider_route_configs``: adds ``deployment_type_inferred BOOLEAN NOT NULL
  DEFAULT FALSE``. Rows with ``deployment_type = 'auto'`` are classified from
  their ``base_url`` hostname (``localhost``, ``127.0.0.1``, ``0.0.0.0``,
  ``host.docker.internal`` -> ``'self_hosted'``, otherwise ``'provider_api'``)
  and marked ``deployment_type_inferred = TRUE`` so remote-media SSRF checks
  do not treat migrated LAN/engine routes as explicit proxy opt-outs. ``NULL``
  rows stay ``NULL`` (follow the catalog route).
- ``provider_route_candidates``: adds ``deployment_type_inferred BOOLEAN NOT
  NULL DEFAULT FALSE``. Rows with ``deployment_type = 'auto'`` or ``NULL`` are
  classified the same way with ``deployment_type_inferred = TRUE``, and the
  ``deployment_type`` column default changes from ``'auto'`` to
  ``'provider_api'``.
- ``app_config`` (``MODEL_CATALOG``), when present: routes declaring
  ``"deployment_type": "auto"`` are updated to explicit ``"self_hosted"``
  (concrete local host) or ``"provider_api"`` (concrete public non-engine URL);
  when ``base_url`` contains a ``${...}`` placeholder, names a non-public or
  internal host, or uses a ``vllm``/``sglang`` engine label on a remote host,
  the stale ``"auto"`` key is removed so boot resolves it with
  ``deployment_type_inferred = True``.

Revision ID: 0040_explicit_deployment_type
Revises: 0039_experiments
Create Date: 2026-12-08
"""

from __future__ import annotations

import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision = "0040_explicit_deployment_type"
down_revision = "0039_experiments"
branch_labels = None
depends_on = None
compatibility = "expand"

_LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"))
_ENGINE_PROVIDERS = frozenset(("vllm", "sglang"))
_INTERNAL_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home", ".cluster.local")


def _parsed_host(base_url: str | None) -> str:
    if not base_url:
        return ""
    try:
        return (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return ""


def _is_non_public_or_internal_host(host: str) -> bool:
    if not host or host in _LOCAL_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(_INTERNAL_HOST_SUFFIXES)
    return not ip.is_global or ip.is_multicast


def _infer_deployment_type(base_url: str | None) -> str:
    """Classify a concrete route URL the way ``deployment_type = 'auto'`` did."""
    host = _parsed_host(base_url)
    return "self_hosted" if host in _LOCAL_HOSTS else "provider_api"


def _normalize_catalog_document(raw_value: str) -> str | None:
    """Replace explicit ``"deployment_type": "auto"`` entries in a JSON catalog.

    Returns the rewritten JSON text when at least one route changed, or ``None``
    when the document is already clean or not valid JSON.
    """
    try:
        doc = json.loads(raw_value)
    except (TypeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    models = doc.get("models")
    if not isinstance(models, list):
        return None

    changed = False
    for model in models:
        if not isinstance(model, dict):
            continue
        routes = model.get("route")
        if not isinstance(routes, list):
            continue
        model_base_url = model.get("base_url")
        model_provider = model.get("provider")
        for route in routes:
            if not isinstance(route, dict) or route.get("deployment_type") != "auto":
                continue
            raw_url = route.get("base_url") or model_base_url
            raw_kind = route.get("kind") or route.get("provider") or model_provider
            host = _parsed_host(raw_url) if isinstance(raw_url, str) else ""
            if host in _LOCAL_HOSTS:
                route["deployment_type"] = "self_hosted"
            elif (
                isinstance(raw_url, str)
                and raw_url.strip()
                and "${" not in raw_url
                and not (
                    isinstance(raw_kind, str) and raw_kind.strip().lower() in _ENGINE_PROVIDERS
                )
                and not _is_non_public_or_internal_host(host)
            ):
                route["deployment_type"] = "provider_api"
            else:
                # Omit so boot infers after ${VAR} expansion and keeps
                # conservative remote-media SSRF checks for LAN/engine hosts.
                route.pop("deployment_type", None)
            changed = True

    if not changed:
        return None
    return json.dumps(doc, indent=2)


def _table_exists(conn: Any, table_name: str) -> bool:
    return (
        conn.execute(sa.text("SELECT to_regclass(:name)"), {"name": table_name}).scalar()
        is not None
    )


def upgrade() -> None:
    """Backfill persisted ``'auto'`` route deployment types to explicit values."""
    conn = op.get_bind()

    if _table_exists(conn, "provider_route_configs"):
        op.execute(
            "ALTER TABLE provider_route_configs "
            "ADD COLUMN IF NOT EXISTS deployment_type_inferred BOOLEAN NOT NULL DEFAULT FALSE"
        )
        rows = conn.execute(
            sa.text(
                "SELECT model_id, route_id, base_url "
                "FROM provider_route_configs "
                "WHERE deployment_type = 'auto'"
            )
        ).fetchall()
        for model_id, route_id, base_url in rows:
            conn.execute(
                sa.text(
                    "UPDATE provider_route_configs "
                    "SET deployment_type = :deployment_type, "
                    "deployment_type_inferred = TRUE "
                    "WHERE model_id = :model_id AND route_id = :route_id"
                ),
                {
                    "deployment_type": _infer_deployment_type(base_url),
                    "model_id": model_id,
                    "route_id": route_id,
                },
            )

    if _table_exists(conn, "provider_route_candidates"):
        op.execute(
            "ALTER TABLE provider_route_candidates "
            "ADD COLUMN IF NOT EXISTS deployment_type_inferred BOOLEAN NOT NULL DEFAULT FALSE"
        )
        rows = conn.execute(
            sa.text(
                "SELECT model_id, route_id, base_url "
                "FROM provider_route_candidates "
                "WHERE deployment_type IS NULL OR deployment_type = 'auto'"
            )
        ).fetchall()
        for model_id, route_id, base_url in rows:
            conn.execute(
                sa.text(
                    "UPDATE provider_route_candidates "
                    "SET deployment_type = :deployment_type, "
                    "deployment_type_inferred = TRUE "
                    "WHERE model_id = :model_id AND route_id = :route_id"
                ),
                {
                    "deployment_type": _infer_deployment_type(base_url),
                    "model_id": model_id,
                    "route_id": route_id,
                },
            )
        op.execute(
            "ALTER TABLE provider_route_candidates "
            "ALTER COLUMN deployment_type SET DEFAULT 'provider_api'"
        )

    if _table_exists(conn, "app_config"):
        row = conn.execute(
            sa.text("SELECT value FROM app_config WHERE key = 'MODEL_CATALOG'")
        ).fetchone()
        if row is not None:
            rewritten = _normalize_catalog_document(row[0])
            if rewritten is not None:
                conn.execute(
                    sa.text("UPDATE app_config SET value = :value WHERE key = 'MODEL_CATALOG'"),
                    {"value": rewritten},
                )


def downgrade() -> None:
    """Keep explicit deployment classifications and additive columns for expand compatibility."""
    conn = op.get_bind()
    if _table_exists(conn, "provider_route_candidates"):
        op.execute(
            "ALTER TABLE provider_route_candidates ALTER COLUMN deployment_type SET DEFAULT 'auto'"
        )
