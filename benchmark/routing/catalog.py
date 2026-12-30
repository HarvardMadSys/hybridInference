"""MODEL_CATALOG builder and isolated PostgreSQL seeder for routing benchmarks."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from benchmark.common import harness
from benchmark.common.protocols import expected_log_surface
from benchmark.common.reconcile import UsageContract

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from benchmark.routing.specs import RoutingCaseSpec


@dataclass(frozen=True)
class SeededRoutingCatalog:
    """Resolved endpoint mapping and per-endpoint pricing contracts for one routing case."""

    model_id: str
    catalog_doc: dict[str, Any]
    policy_doc: dict[str, Any]
    endpoint_id_to_alias: dict[str, str]
    alias_to_endpoint_id: dict[str, str]
    alias_to_deployment_type: dict[str, str]
    alias_to_price: dict[str, str]
    alias_to_url: dict[str, str]

    def build_endpoint_contracts(
        self,
        *,
        frames: int,
        store_full_content: bool,
        prompt_bytes: int,
        frame_interval_ms: float,
        padding_style: str,
        protocol: str = "chat",
    ) -> dict[str, UsageContract]:
        """Build per-endpoint ``UsageContract`` map keyed by canonical gateway ``endpoint_id``."""
        contracts: dict[str, UsageContract] = {}
        for ep_id, alias in self.endpoint_id_to_alias.items():
            price = self.alias_to_price[alias]
            contracts[ep_id] = UsageContract.standard_synthetic(
                frames=frames,
                price_per_million=price,
                protocol=protocol,
                expected_surface=expected_log_surface(protocol),
                store_full_content=store_full_content,
                prompt_bytes=prompt_bytes,
                frame_interval_ms=frame_interval_ms,
                padding_style="streaming" if padding_style == "streaming" else "throughput",
            )
        return contracts


def build_routing_catalog(
    case: RoutingCaseSpec,
    *,
    endpoint_urls: Mapping[str, str],
    model_id: str = harness.BENCH_MODEL_ID,
    nimbus_socket_path: Path | None = None,
) -> SeededRoutingCatalog:
    """Compile a ``RoutingCaseSpec`` and bound loopback URLs into ``MODEL_CATALOG``."""
    from serving.servers.registry import _make_provider_id

    routes: list[dict[str, Any]] = []
    endpoint_id_to_alias: dict[str, str] = {}
    alias_to_endpoint_id: dict[str, str] = {}
    alias_to_deployment_type: dict[str, str] = {}
    alias_to_price: dict[str, str] = {}
    alias_to_url: dict[str, str] = {}

    for ep in case.endpoints:
        if ep.alias not in endpoint_urls:
            raise ValueError(
                f"missing bound URL for endpoint alias {ep.alias!r} in case {case.case_id!r}"
            )
        base_url = endpoint_urls[ep.alias]
        route_entry: dict[str, Any] = {
            "kind": ep.kind,
            "provider": ep.provider_label or ep.alias,
            "weight": float(ep.weight),
            "base_url": base_url,
            "api_key": "${BENCH_UPSTREAM_API_KEY}",
            "provider_model_id": harness.BENCH_UPSTREAM_MODEL,
            "deployment_type": ep.deployment_type,
            "provider_type": ep.provider_type,
            "include_usage_in_stream": True,
            "pricing": {
                "prompt": ep.price_per_million,
                "completion": ep.price_per_million,
                "image": "0",
                "request": "0",
            },
        }
        if ep.admission == "nimbus":
            if nimbus_socket_path is None:
                raise ValueError(
                    f"Nimbus endpoint {ep.alias!r} requires nimbus_socket_path in case {case.case_id!r}"
                )
            route_entry["admission"] = "nimbus"
            route_entry["admission_lease_socket"] = str(nimbus_socket_path)
        routes.append(route_entry)

        ep_id = _make_provider_id(model_id, ep.kind, base_url)
        endpoint_id_to_alias[ep_id] = ep.alias
        alias_to_endpoint_id[ep.alias] = ep_id
        alias_to_deployment_type[ep.alias] = ep.deployment_type
        alias_to_price[ep.alias] = ep.price_per_million
        alias_to_url[ep.alias] = base_url

    base_price = case.endpoints[0].price_per_million if case.endpoints else "1"
    model_entry: dict[str, Any] = {
        "id": model_id,
        "name": f"Benchmark Routing ({case.case_id})",
        "provider": "openai_compat",
        "required_role": "free",
        "context_length": 131072,
        "max_output_length": 16384,
        "supports_tools": True,
        "supports_structured_output": True,
        "supported_params": [
            "temperature",
            "top_p",
            "max_tokens",
            "stop",
            "stream_options",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "response_format",
        ],
        "input_modalities": ["text"],
        "output_modalities": ["text"],
        "pricing": {
            "prompt": base_price,
            "completion": base_price,
            "image": "0",
            "request": "0",
        },
        "router": case.catalog_router,
        "route": routes,
    }
    rparams = case.router_params_dict()
    if rparams:
        model_entry["router_params"] = rparams

    catalog_doc = {"models": [model_entry]}
    policy_doc = {
        "default_router": "fixed",
        "timeout": 120,
        "health_check": 300,
        "local_deployment": [],
        "remote_deployment": [],
    }
    return SeededRoutingCatalog(
        model_id=model_id,
        catalog_doc=catalog_doc,
        policy_doc=policy_doc,
        endpoint_id_to_alias=endpoint_id_to_alias,
        alias_to_endpoint_id=alias_to_endpoint_id,
        alias_to_deployment_type=alias_to_deployment_type,
        alias_to_price=alias_to_price,
        alias_to_url=alias_to_url,
    )


async def seed_routing_database(
    *,
    db_name: str,
    seeded_catalog: SeededRoutingCatalog,
    num_accounts: int,
    api_key_secret: str,
    jwt_secret: str,
    keys_path: Path,
    single_project: bool = False,
    accounting_mode: str = "shared",
    db_host: str | None = None,
    db_port: int | None = None,
    db_user: str | None = None,
    db_password: str | None = None,
) -> None:
    """Seed an isolated benchmark PostgreSQL DB with a routing catalog and synthetic accounts."""
    import asyncpg

    from serving.config.app_config_store import AppConfigStore, ConfigRow
    from serving.config.settings import get_settings
    from serving.servers.auth import encrypt_api_key, generate_api_key, hash_api_key
    from serving.storage.postgres_operational import PostgresOperationalStore
    from serving.utils.jwt import generate_ulid
    from tests.fixtures.postgres import FENCE_SECRET

    os.environ.update(
        {
            "API_KEY_SECRET": api_key_secret,
            "JWT_SECRET_KEY": jwt_secret,
            "ERASURE_FENCE_SECRET": FENCE_SECRET,
        }
    )
    get_settings.cache_clear()
    _ = get_settings()

    pool = await asyncpg.create_pool(
        host=db_host or harness.BENCH_DB_HOST,
        port=harness.BENCH_DB_PORT if db_port is None else db_port,
        user=db_user or harness.BENCH_DB_USER,
        password=harness.BENCH_DB_PASSWORD if db_password is None else db_password,
        database=db_name,
        min_size=1,
        max_size=4,
    )
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE TABLE api_logs, user_daily_cost, api_keys, users RESTART IDENTITY CASCADE"
            )
            await conn.execute("UPDATE spend_accounting SET mode=$1 WHERE id", accounting_mode)

        await AppConfigStore(pool).write(
            [
                ConfigRow(
                    key="MODEL_CATALOG",
                    value=json.dumps(seeded_catalog.catalog_doc),
                    source="admin",
                ),
                ConfigRow(
                    key="ROUTING_POLICY",
                    value=json.dumps(seeded_catalog.policy_doc),
                    source="admin",
                ),
                ConfigRow(
                    key="BENCH_UPSTREAM_API_KEY",
                    value=harness.BENCH_UPSTREAM_KEY,
                    secret=True,
                    source="admin",
                ),
                ConfigRow(key="API_KEY_SECRET", value=api_key_secret, secret=True, source="admin"),
                ConfigRow(key="JWT_SECRET_KEY", value=jwt_secret, secret=True, source="admin"),
            ]
        )

        op_store = PostgresOperationalStore(pool, fence_secret=FENCE_SECRET)
        dummy_pw = "$2b$04$benchmarkplaceholderhashvalue000000000000000000000000"
        keys: list[str] = []
        uid = ""
        for idx in range(num_accounts):
            if not single_project or idx == 0:
                uid = generate_ulid()
                await op_store.create_user(
                    user_id=uid,
                    email=f"bench-routing-{idx:04d}@bench.local",
                    password_hash=dummy_pw,
                    user_name=f"bench-rt-{idx:04d}",
                    email_verified=True,
                    status="active",
                )
            raw_key = generate_api_key()
            await op_store.create_key(
                key_hash=hash_api_key(raw_key),
                key_prefix=raw_key[:12],
                user_id=uid,
                user_name=f"bench-rt-{idx:04d}",
                quota_daily_cost_usd=100_000.0,
                api_key_encrypted=encrypt_api_key(raw_key),
                name=f"bench-rt-key-{idx:04d}",
            )
            keys.append(raw_key)
        with os.fdopen(
            os.open(str(keys_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        ) as fh:
            fh.write("\n".join(keys) + "\n")
    finally:
        await pool.close()
