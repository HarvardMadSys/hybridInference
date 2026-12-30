"""Protocol conformance tests for store implementations.

Verifies that PostgresOperationalStore, CachedOperationalStore and
PostgresLogStore implement every abstract method defined by their respective
ABCs. No database connection is needed — these are purely structural checks.
"""

import inspect

import pytest

from serving.storage.base import LogStore, OperationalStore
from serving.storage.cache import CachedOperationalStore
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore

#: Each concrete store, by test id, with the ABC it implements.
STORES = {
    "postgres-operational": (OperationalStore, PostgresOperationalStore),
    "cached-operational": (OperationalStore, CachedOperationalStore),
    "postgres-log": (LogStore, PostgresLogStore),
}


def _get_abstract_methods(abc_class: type) -> set[str]:
    """Return the set of abstract method names on an ABC."""
    return {
        name
        for name, _ in inspect.getmembers(abc_class, predicate=inspect.isfunction)
        if getattr(getattr(abc_class, name), "__isabstractmethod__", False)
    }


@pytest.mark.parametrize(("abc_class", "impl"), list(STORES.values()), ids=list(STORES))
def test_method_signatures_match(abc_class: type, impl: type) -> None:
    """Concrete method signatures must accept the same parameters as the ABC."""
    for name in _get_abstract_methods(abc_class):
        abc_params = set(inspect.signature(getattr(abc_class, name)).parameters)
        impl_signature = inspect.signature(getattr(impl, name)).parameters
        impl_params = set(impl_signature)
        passed_on = {n for n, p in impl_signature.items() if p.kind is p.VAR_KEYWORD} - abc_params
        if passed_on and impl is CachedOperationalStore:
            # The cache hands the keywords it does not read to the store it wraps.
            assert impl_params - passed_on <= abc_params, name
            continue
        assert abc_params == impl_params, (
            f"{name}: signature mismatch — "
            f"ABC has {sorted(abc_params)}, impl has {sorted(impl_params)}"
        )


def _public_methods(cls: type) -> set[str]:
    return {
        name for name, _ in inspect.getmembers(cls, inspect.isroutine) if not name.startswith("_")
    }


def test_only_the_cache_evictions_have_a_default_body() -> None:
    """Every store implements all the rest, so a default there would never run."""
    evictions = {"invalidate_auth_caches", "invalidate_user_auth_caches"}
    assert _public_methods(OperationalStore) - _get_abstract_methods(OperationalStore) == evictions
    assert _public_methods(LogStore) == _get_abstract_methods(LogStore)


def test_postgres_operations_are_declared_on_operational_store() -> None:
    """Only connection binding and shared spend hooks live outside the store contract."""
    extra = _public_methods(PostgresOperationalStore) - _public_methods(OperationalStore)
    assert extra == {"on_connection", "shared_spend_backend", "shared_spend_root"}


def test_cached_store_explicitly_handles_every_operational_store_method() -> None:
    """Default implementations on the ABC must also get an explicit caching decision."""
    missing = sorted(_public_methods(OperationalStore) - vars(CachedOperationalStore).keys())
    assert not missing, f"Override or explicitly forward these operations in the cache: {missing}"
