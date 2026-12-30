"""Observing workers reconcile revocations without leaking credentials between routes."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.adapters.gemini import GeminiAdapter
from serving.adapters.key_pool import KeyPoolExhausted
from tests.fixtures.provider_key_states import ProviderKeyStates


class Store(ProviderKeyStates):
    def __init__(self):
        self.keys = {}
        self.bound_ids = set()
        self.disabled = set()
        self.env_roles = {}
        self.definitions = []
        self.fail_read = False

    async def list_all_provider_route_configs(self):
        return [{"api_key_id": key} for key in self.bound_ids]

    async def list_all_provider_route_candidates(self):
        return []

    async def list_provider_keys_full(self, provider, *, exclude_ids=()):
        if self.fail_read:
            raise RuntimeError("database unavailable")
        return [
            key for row, (key, active) in self.keys.items() if active and row not in exclude_ids
        ]

    async def list_disabled_provider_env_key_hashes(self, provider):
        return self.disabled

    async def list_provider_env_key_min_roles(self, provider):
        return self.env_roles

    async def list_provider_key_min_roles(self, provider):
        return {}

    async def list_provider_definitions(self):
        return self.definitions


@pytest.fixture(autouse=True)
def reset_registries():
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)
    yield
    dynamic_keys.reset()
    for row in provider_registry.list_provider_definitions():
        provider_registry.unregister_provider_definition(row.provider)


def adapter(*keys, binding=None):
    instance = OpenAICompatAdapter(
        ModelConfig(
            id="sync",
            name="Sync",
            provider="sync",
            base_url="http://localhost:9/v1",
            api_keys=list(keys),
        )
    )
    dynamic_keys.register_adapter_for_provider(
        "sync", instance, allow_db_key_injection=binding is None, api_key_id=binding
    )
    return instance


async def test_observer_removes_disabled_and_deleted_keys_and_keeps_duplicate_sources():
    store = Store()
    first = adapter("own-env", "env-duplicate")
    second = adapter("other-env")
    store.keys = {
        "delete": ("to-delete", True),
        "disable": ("to-disable", True),
        "duplicate-a": ("duplicate", True),
        "duplicate-b": ("duplicate", True),
        "env-duplicate": ("env-duplicate", True),
    }
    await dynamic_keys.reconcile_db_keys(store)
    assert "to-delete" in first._key_pool.snapshot_keys()
    assert "own-env" not in second._key_pool.snapshot_keys()
    del store.keys["delete"]
    del store.keys["duplicate-a"]
    del store.keys["env-duplicate"]
    store.keys["disable"] = ("to-disable", False)
    await dynamic_keys.reconcile_db_keys(store)
    assert set(first._key_pool.snapshot_keys()) == {"own-env", "env-duplicate", "duplicate"}
    assert set(second._key_pool.snapshot_keys()) == {"other-env", "duplicate"}
    store.keys["disable"] = ("to-disable", True)
    await dynamic_keys.reconcile_db_keys(store)
    assert "to-disable" in first._key_pool.snapshot_keys()
    assert "to-disable" in second._key_pool.snapshot_keys()


async def test_observer_keeps_pinned_db_credentials_scoped_through_revocation_and_reenable():
    store = Store()
    store.keys = {"pinned-row": ("pinned-secret", True), "shared-row": ("shared-secret", True)}
    store.bound_ids = {"pinned-row"}
    unbound = adapter("own-env")
    pinned = adapter("pinned-secret", binding="pinned-row")
    await dynamic_keys.reconcile_db_keys(store)
    assert set(unbound._key_pool.snapshot_keys()) == {"own-env", "shared-secret"}
    assert pinned._key_pool.snapshot_keys() == ["pinned-secret"]
    store.keys["pinned-row"] = ("pinned-secret", False)
    await dynamic_keys.reconcile_db_keys(store)
    assert pinned._key_pool.snapshot_keys() == []
    store.keys["pinned-row"] = ("pinned-secret", True)
    await dynamic_keys.reconcile_db_keys(store)
    assert pinned._key_pool.snapshot_keys() == ["pinned-secret"]
    del store.keys["pinned-row"]
    await dynamic_keys.reconcile_db_keys(store)
    assert pinned._key_pool.snapshot_keys() == []
    assert "pinned-secret" not in unbound._key_pool.snapshot_keys()


async def test_snapshot_read_failure_never_partially_changes_existing_pools():
    store = Store()
    instance = adapter("env-secret")
    store.keys["one"] = ("db-secret", True)
    await dynamic_keys.reconcile_db_keys(store)
    before = instance._key_pool.snapshot_keys()
    store.keys.clear()
    store.fail_read = True
    with pytest.raises(RuntimeError, match="database unavailable"):
        await dynamic_keys.reconcile_db_keys(store)
    assert instance._key_pool.snapshot_keys() == before


async def test_provider_refresh_removes_hard_deleted_definitions():
    store = Store()
    store.definitions = [
        SimpleNamespace(
            provider="temporary",
            display_name="Temporary",
            adapter_kind="openai_compat",
            default_base_url="http://localhost:9/v1",
            status="active",
        )
    ]
    await provider_registry.apply_provider_definitions_at_boot(store, remove_missing=True)
    assert provider_registry.get_provider_definition("temporary") is not None
    store.definitions.clear()
    await provider_registry.apply_provider_definitions_at_boot(store, remove_missing=True)
    assert provider_registry.get_provider_definition("temporary") is None
    assert "temporary" not in dynamic_keys.get_known_providers()


# --- routes that send no key, to a custom provider recorded as taking none -----------

GPU_BOX = "gpu-box"
GPU_SERVER_URL = "http://10.20.30.40:8000/v1"
LATER_KEY = "sk-gpu-box-later-1234567890"


def definition(*, serves_without_key=True, status="active", provider=GPU_BOX):
    return SimpleNamespace(provider=provider, status=status, serves_without_key=serves_without_key)


class KeylessStore(Store):
    """``gpu-box``'s definition and key rows; key rows of any other provider are their own."""

    def __init__(self):
        super().__init__()
        self.definitions = [definition()]
        self.owners = {}
        self.definition_reads = 0
        self.fail_definitions = False

    async def list_provider_keys_full(self, provider, *, exclude_ids=()):
        return [
            key
            for row, (key, active) in self.keys.items()
            if active and row not in exclude_ids and self.owners.get(row, GPU_BOX) == provider
        ]

    async def list_disabled_provider_env_key_hashes(self, provider):
        return self.disabled if provider == GPU_BOX else set()

    async def list_provider_definitions(self):
        self.definition_reads += 1
        if self.fail_definitions:
            raise RuntimeError("definitions unavailable")
        return self.definitions


def keyless_route(*, serves_without_key=True, provider=GPU_BOX):
    """A route to *provider*'s server holding no key, registered as a route install does."""
    instance = OpenAICompatAdapter(
        ModelConfig(id="qwen3-8b", name="Qwen3 8B", provider=provider, base_url=GPU_SERVER_URL)
    )
    assert instance._key_pool is None
    dynamic_keys.register_adapter_for_provider(
        provider, instance, serves_without_key=serves_without_key
    )
    return instance


def sends_no_key(instance) -> bool:
    return instance._key_pool is None and "Authorization" not in instance._build_headers()


async def refuses_before_any_io(instance) -> bool:
    try:
        await instance._post_with_pool("http://127.0.0.1:9/never", {})
    except KeyPoolExhausted:
        return True
    return False


async def test_a_keyless_route_sends_no_key_while_its_provider_is_recorded_as_taking_none():
    store = KeylessStore()
    route = keyless_route()

    await dynamic_keys.reconcile_db_keys(store)

    assert sends_no_key(route)
    assert store.definition_reads == 1


@pytest.mark.parametrize("then", ["delete", "disable"])
async def test_a_keyless_route_refuses_once_another_process_added_a_key_and_took_it_away(then):
    """Both between two refreshes here: this process never sees the key, only its record."""
    store = KeylessStore()
    route = keyless_route()
    await dynamic_keys.reconcile_db_keys(store)
    # Another process adds a key; its row clears the record (provider_key_added) ...
    store.keys["k1"] = (LATER_KEY, True)
    store.definitions = [definition(serves_without_key=False)]
    # ... and deletes or disables it before this one refreshes.
    if then == "delete":
        del store.keys["k1"]
    else:
        store.keys["k1"] = (LATER_KEY, False)

    await dynamic_keys.reconcile_db_keys(store)

    assert route._key_pool is not None and route._key_pool.snapshot_keys() == []
    assert await refuses_before_any_io(route)
    # A key added later joins it, as it joins any route of the provider.
    store.keys["k2"] = ("sk-gpu-box-newer-1234567890", True)
    await dynamic_keys.reconcile_db_keys(store)
    assert route._key_pool.snapshot_keys() == ["sk-gpu-box-newer-1234567890"]


async def test_a_keyless_route_refuses_once_a_restore_clears_the_record_and_not_once_it_sets_it():
    """A configuration restore can record either, and restores no key."""
    store = KeylessStore()
    route = keyless_route()
    await dynamic_keys.reconcile_db_keys(store)

    store.definitions = [definition(serves_without_key=False)]
    await dynamic_keys.reconcile_db_keys(store)
    assert await refuses_before_any_io(route)

    store.definitions = [definition()]
    await dynamic_keys.reconcile_db_keys(store)
    assert sends_no_key(route)


@pytest.mark.parametrize(
    "definitions",
    [[], [definition(status="disabled")]],
    ids=["deleted", "disabled"],
)
async def test_a_keyless_route_refuses_once_its_provider_is_gone(definitions):
    store = KeylessStore()
    route = keyless_route()
    store.definitions = definitions

    await dynamic_keys.reconcile_db_keys(store)

    assert await refuses_before_any_io(route)


async def test_a_keyless_route_refuses_while_its_provider_has_a_disabled_environment_key():
    """As the rule for a new route has it: a disabled key is in no pool, only its record."""
    store = KeylessStore()
    route = keyless_route()
    store.disabled = {dynamic_keys.env_key_hash("sk-catalog-static-1234567890")}

    await dynamic_keys.reconcile_db_keys(store)

    assert await refuses_before_any_io(route)


async def test_an_unreadable_record_refuses_keyless_routes_and_fails_the_refresh():
    """The rest of the snapshot is applied; the refresh is retried until the record reads."""
    store = KeylessStore()
    route = keyless_route()
    other = adapter("own-env")
    store.keys["other-row"] = ("other-db-secret", True)
    store.owners["other-row"] = "sync"
    await dynamic_keys.reconcile_db_keys(store)
    assert "other-db-secret" in other._key_pool.snapshot_keys()
    del store.keys["other-row"]
    store.fail_definitions = True

    with pytest.raises(RuntimeError, match="serve without a key") as caught:
        await dynamic_keys.reconcile_db_keys(store)

    assert str(caught.value.__cause__) == "definitions unavailable"
    assert await refuses_before_any_io(route)
    assert other._key_pool.snapshot_keys() == ["own-env"]
    store.fail_definitions = False
    await dynamic_keys.reconcile_db_keys(store)
    assert sends_no_key(route)


async def test_a_route_without_a_key_not_registered_as_keyless_is_left_alone():
    """A catalog route to a local engine, say: the record is not even read."""
    store = KeylessStore()
    store.definitions = [definition(serves_without_key=False)]
    store.fail_definitions = True
    route = keyless_route(serves_without_key=False)

    await dynamic_keys.reconcile_db_keys(store)

    assert sends_no_key(route)
    assert store.definition_reads == 0


async def test_a_keyless_route_registered_again_holding_its_empty_pool_is_still_judged():
    store = KeylessStore()
    route = keyless_route()
    store.definitions = [definition(serves_without_key=False)]
    await dynamic_keys.reconcile_db_keys(store)
    assert route._key_pool is not None
    # An install registers the adapter again: it holds a pool now, so not as key-less.
    dynamic_keys.register_adapter_for_provider(GPU_BOX, route, serves_without_key=False)

    store.definitions = [definition()]
    await dynamic_keys.reconcile_db_keys(store)

    assert sends_no_key(route)


async def test_an_unregistered_keyless_route_is_no_longer_judged():
    store = KeylessStore()
    route = keyless_route()
    dynamic_keys.unregister_adapter_for_provider(GPU_BOX, route)
    store.definitions = [definition(serves_without_key=False)]

    await dynamic_keys.reconcile_db_keys(store)

    assert route._key_pool is None
    assert store.definition_reads == 0


async def test_a_keyless_route_registered_after_the_snapshot_is_judged_by_the_next_refresh():
    """Connect GPU server creates a provider and saves its models while a refresh runs.

    The refresh's snapshot predates the provider. Judged against it, the new
    route would refuse every request until the next refresh.
    """
    store = KeylessStore()
    older = keyless_route()
    mark = dynamic_keys.keyless_registration_mark()
    # The snapshot, read after the mark: gpu-box no longer recorded as taking no
    # key (a key added and deleted elsewhere), and gpu-two not created yet ...
    store.definitions = [definition(serves_without_key=False)]
    # ... whose first route is saved here meanwhile.
    fresh = keyless_route(provider="gpu-two")

    await dynamic_keys.reconcile_db_keys(store, keyless_registered_by=mark)

    assert await refuses_before_any_io(older)
    assert sends_no_key(fresh)
    store.definitions = [definition(serves_without_key=False), definition(provider="gpu-two")]
    await dynamic_keys.reconcile_db_keys(
        store, keyless_registered_by=dynamic_keys.keyless_registration_mark()
    )
    assert sends_no_key(fresh)
    store.definitions = [definition(serves_without_key=False)]
    await dynamic_keys.reconcile_db_keys(
        store, keyless_registered_by=dynamic_keys.keyless_registration_mark()
    )
    assert await refuses_before_any_io(fresh)


async def test_a_route_registered_again_after_it_was_unregistered_counts_from_then():
    """An adapter id can be reused once its adapter is gone: the number is the registration's."""
    store = KeylessStore()
    route = keyless_route()
    mark = dynamic_keys.keyless_registration_mark()
    dynamic_keys.unregister_adapter_for_provider(GPU_BOX, route)
    # Registered after the mark, under the id it had before.
    dynamic_keys.register_adapter_for_provider(GPU_BOX, route, serves_without_key=True)
    store.definitions = []

    await dynamic_keys.reconcile_db_keys(store, keyless_registered_by=mark)

    assert sends_no_key(route)
    assert store.definition_reads == 0


async def test_a_keyless_route_keeps_its_number_when_registered_again():
    store = KeylessStore()
    route = keyless_route()
    mark = dynamic_keys.keyless_registration_mark()
    dynamic_keys.register_adapter_for_provider(GPU_BOX, route, serves_without_key=True)
    store.definitions = [definition(serves_without_key=False)]

    await dynamic_keys.reconcile_db_keys(store, keyless_registered_by=mark)

    assert await refuses_before_any_io(route)


async def test_a_key_added_here_during_a_refresh_leaves_the_route_refusing_until_the_next():
    """Never sending no key: the refresh's older snapshot takes the key out of its pool."""
    store = KeylessStore()
    route = keyless_route()
    await dynamic_keys.reconcile_db_keys(store)
    assert sends_no_key(route)
    # The next refresh has read its snapshot when an administrator adds a key here.
    assert dynamic_keys.add_key_to_provider(GPU_BOX, LATER_KEY) == 1

    await dynamic_keys.reconcile_db_keys(store)

    assert route._key_pool is not None and route._key_pool.snapshot_keys() == []
    assert await refuses_before_any_io(route)
    # The refresh after it reads the key, and the record its row cleared.
    store.keys["k1"] = (LATER_KEY, True)
    store.definitions = [definition(serves_without_key=False)]
    await dynamic_keys.reconcile_db_keys(store)
    assert route._key_pool.snapshot_keys() == [LATER_KEY]


class PoolLessRoute:
    """A route that holds no key and has no way to a key pool."""

    def __init__(self):
        self._key_pool = None
        self.config = SimpleNamespace(api_key=None, api_keys=None)


async def test_a_keyless_route_that_cannot_be_stopped_fails_the_refresh_after_the_rest_applies():
    """Its provider comes first; every other provider's revocations are applied all the same."""
    store = KeylessStore()
    stuck = PoolLessRoute()
    dynamic_keys.register_adapter_for_provider(GPU_BOX, stuck, serves_without_key=True)
    other = adapter("own-env")
    store.keys["other-row"] = ("other-db-secret", True)
    store.owners["other-row"] = "sync"
    await dynamic_keys.reconcile_db_keys(store)
    assert "other-db-secret" in other._key_pool.snapshot_keys()
    del store.keys["other-row"]
    store.definitions = [definition(serves_without_key=False)]
    assert sorted(dynamic_keys.get_known_providers()) == [GPU_BOX, "sync"]

    with pytest.raises(RuntimeError, match="cannot stop sending requests without a key: gpu-box"):
        await dynamic_keys.reconcile_db_keys(store)

    assert stuck._key_pool is None
    assert other._key_pool.snapshot_keys() == ["own-env"]


async def test_a_refresh_older_than_a_local_key_change_leaves_that_provider_for_the_next_one():
    """The snapshot was read first; the other providers it holds are applied all the same."""
    store = Store()
    store.keys = {"row": ("db-secret", True)}
    changed = adapter("env-secret", "other-env")
    other = keyless_route()
    dynamic_keys.register_adapter_for_provider(GPU_BOX, other)
    await dynamic_keys.reconcile_db_keys(store)
    store.keys["new"] = ("new-secret", True)
    snapshot = await dynamic_keys.read_db_keys_snapshot(store, epoch="e", provider_revision=1)
    dynamic_keys.apply_db_keys_tightening(snapshot)

    # An administrator disables both of the provider's kinds of key here.
    dynamic_keys.remove_key_from_pools("sync", "db-secret")
    env_hash = dynamic_keys.env_key_hash("env-secret")
    dynamic_keys.disable_env_key_for_provider("sync", "env-secret", env_hash)

    with pytest.raises(dynamic_keys.ProviderKeysChangedError, match="sync"):
        dynamic_keys.commit_db_keys_snapshot(snapshot)

    assert changed._key_pool.snapshot_keys() == ["other-env"]
    assert set(other._key_pool.snapshot_keys()) == {"db-secret", "new-secret"}


@pytest.mark.parametrize("overtaken", [False, True], ids=["alone", "newer-refresh-applied"])
async def test_a_key_disabled_while_the_keys_are_read_stays_out_of_the_pool(overtaken):
    """``reconcile_db_keys`` reads again, though a newer refresh has already applied the change."""
    store = Store()
    store.keys = {"row": ("db-secret", True)}
    instance = adapter("env-secret")
    await dynamic_keys.reconcile_db_keys(store)
    reads = 0

    async def last_read(provider):
        nonlocal reads
        reads += 1
        if reads == 1:
            store.keys["row"] = ("db-secret", False)
            dynamic_keys.remove_key_from_pools("sync", "db-secret")
            if overtaken:
                newer = await dynamic_keys.read_db_keys_snapshot(
                    store, epoch="e", provider_revision=2
                )
                dynamic_keys.commit_db_keys_snapshot(newer)
        return {}

    store.list_provider_key_min_roles = last_read

    await dynamic_keys.reconcile_db_keys(store)

    assert instance._key_pool.snapshot_keys() == ["env-secret"]


async def test_keys_that_change_during_every_read_are_reported():
    store = Store()
    adapter("env-secret")

    async def last_read(provider):
        dynamic_keys.set_env_key_min_role("sync", "some-hash", "free")
        return {}

    store.list_provider_key_min_roles = last_read

    with pytest.raises(dynamic_keys.ProviderKeysChangedError):
        await dynamic_keys.reconcile_db_keys(store)


@pytest.mark.parametrize("providers", [1, 10])
async def test_the_number_of_store_reads_does_not_grow_with_the_providers(providers):
    reads = []

    class CountingStore(Store):
        def __getattribute__(self, name):
            if name.startswith("list_"):
                reads.append(name)
            return super().__getattribute__(name)

        async def list_provider_key_states(self, providers, *, bound_ids):
            return {}

    for number in range(providers):
        dynamic_keys.register_known_provider(f"p{number}")

    await dynamic_keys.read_db_keys_snapshot(CountingStore())

    assert reads == [
        "list_all_provider_route_configs",
        "list_all_provider_route_candidates",
        "list_provider_key_states",
    ]


async def test_a_key_given_back_before_a_stale_snapshot_tightens_stays_in_the_pool():
    store = Store()
    env_hash = dynamic_keys.env_key_hash("env-secret")
    store.disabled = {env_hash}
    instance = adapter("env-secret", "other-env")
    await dynamic_keys.reconcile_db_keys(store)
    assert instance._key_pool.snapshot_keys() == ["other-env"]
    snapshot = await dynamic_keys.read_db_keys_snapshot(store, epoch="e", provider_revision=1)

    dynamic_keys.add_key_to_provider("sync", "new-secret")
    dynamic_keys.enable_env_key_for_provider("sync", env_hash)
    dynamic_keys.apply_db_keys_tightening(snapshot)
    with pytest.raises(dynamic_keys.ProviderKeysChangedError):
        dynamic_keys.commit_db_keys_snapshot(snapshot)

    assert set(instance._key_pool.snapshot_keys()) == {"env-secret", "other-env", "new-secret"}


@pytest.mark.parametrize(
    ("change", "args"),
    [
        (dynamic_keys.add_key_to_provider, ("secret",)),
        (dynamic_keys.remove_key_from_provider, ("secret",)),
        (dynamic_keys.remove_key_from_pools, ("secret",)),
        (dynamic_keys.disable_env_key_for_provider, ("secret", "hash")),
        (dynamic_keys.enable_env_key_for_provider, ("hash",)),
        (dynamic_keys.set_env_key_min_role, ("hash", "pro")),
        (dynamic_keys.declare_db_key_min_role_no_relax, ("secret", "pro")),
        (dynamic_keys.load_env_key_min_roles, ({"hash": "pro"},)),
        (dynamic_keys.load_db_key_min_roles, ({"secret": "pro"},)),
    ],
    ids=lambda value: getattr(value, "__name__", ""),
)
async def test_every_administrators_change_makes_an_older_snapshot_stale(change, args):
    adapter("env-secret")
    snapshot = await dynamic_keys.read_db_keys_snapshot(Store())

    change("sync", *args)

    with pytest.raises(dynamic_keys.ProviderKeysChangedError):
        dynamic_keys.commit_db_keys_snapshot(snapshot)


# --- an adapter kind that holds its one key itself, without a key pool ---------------


def poolless_adapter(provider="a-gemini"):
    """A route of a provider sorted, and so reconciled, before ``sync``."""
    instance = GeminiAdapter(
        ModelConfig(
            id="g", name="G", provider=provider, base_url="http://localhost:9", api_key="gemini-env"
        )
    )
    dynamic_keys.register_adapter_for_provider(provider, instance)
    return instance


async def test_an_adapter_without_a_pool_does_not_keep_keys_from_other_providers():
    store = Store()
    poolless_adapter()
    other = adapter("own-env")
    store.keys["shared"] = ("db-secret", True)

    await dynamic_keys.reconcile_db_keys(store)

    assert set(other._key_pool.snapshot_keys()) == {"own-env", "db-secret"}


async def test_a_revoked_key_an_adapter_cannot_drop_is_reported_after_the_other_providers():
    store = Store()
    poolless_adapter()
    other = adapter("own-env")
    store.keys["shared"] = ("db-secret", True)
    store.disabled = {dynamic_keys.env_key_hash("gemini-env")}

    with pytest.raises(RuntimeError, match="revoked key: a-gemini"):
        await dynamic_keys.reconcile_db_keys(store)

    assert set(other._key_pool.snapshot_keys()) == {"own-env", "db-secret"}
