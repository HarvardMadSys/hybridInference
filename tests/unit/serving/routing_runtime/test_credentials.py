"""Unit tests for the provider-key reads of a routing compile."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from serving.adapters import dynamic_keys
from serving.config import app_config
from serving.routing_runtime.credentials import resolve_route_credentials
from serving.routing_runtime.errors import RoutingUnavailableError
from tests.fixtures.routing_runtime import MODEL_ID, make_default_world, seed_cloud_candidate

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

_KEY_READS = (
    "list_provider_env_key_min_roles",
    "list_provider_key_min_roles",
    "list_disabled_provider_env_key_hashes",
    "list_provider_keys_full",
)


@pytest.fixture(autouse=True)
def _clean_keys(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(app_config, "attached_store", lambda: None)
    dynamic_keys.reset()
    yield
    dynamic_keys.reset()


def _count_key_reads(monkeypatch: pytest.MonkeyPatch, store: Any) -> Counter[str]:
    reads: Counter[str] = Counter()

    def counted(name: str) -> Any:
        original = getattr(store, name)

        async def read(*args: Any, **kwargs: Any) -> Any:
            reads[name] += 1
            return await original(*args, **kwargs)

        return read

    for name in _KEY_READS:
        monkeypatch.setattr(store, name, counted(name))
    return reads


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [False, True], ids=["shared-keys", "one-pinned-key"])
async def test_a_compile_reads_each_providers_keys_once(
    pinned: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _services, db, store, rec = make_default_world()
    db.keys["k-pinned"] = ("chutes", "sk-pinned", "active", "free")
    shared = {db.keys["k-cloud"][1]} | (set() if pinned else {"sk-pinned"})
    for index in range(20):
        api_key_id = "k-pinned" if pinned and index == 0 else None
        seed_cloud_candidate(db, route_id=f"r{index}", port=9300 + index, api_key_id=api_key_id)
    db.bump(MODEL_ID)
    reads = _count_key_reads(monkeypatch, store)

    bundle = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)

    # The provider's keys are read a second time only to leave out the pinned ones.
    assert reads == {**dict.fromkeys(_KEY_READS, 1), "list_provider_keys_full": 1 + pinned}
    keys = {ep.spec.route_id: set(ep.adapter.config.api_keys) for ep in bundle.endpoints}
    assert keys == {f"r{i}": {"sk-pinned"} if pinned and i == 0 else shared for i in range(20)}

    # The next compile reads the keys again.
    db.keys["k-new"] = ("chutes", "sk-new", "active", "free")
    db.bump(MODEL_ID)
    reads.clear()
    bundle = await rec.reconcile_model(MODEL_ID, op_store=store, start_managed=False)
    assert reads["list_provider_keys_full"] == 1 + pinned
    assert "sk-new" in bundle.endpoints[-1].adapter.config.api_keys


@pytest.mark.asyncio
async def test_a_failed_key_read_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    _services, _db, store, _rec = make_default_world()
    key_rows: dict[str, Any] = {}

    async def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "list_provider_keys_full", failing)
        with pytest.raises(RoutingUnavailableError, match="Failed to load provider keys"):
            await resolve_route_credentials(
                store, key_provider="chutes", api_key_id=None, key_rows=key_rows
            )
    assert key_rows == {}
    creds = await resolve_route_credentials(
        store, key_provider="chutes", api_key_id="k-cloud", key_rows=key_rows
    )
    assert creds.api_keys
