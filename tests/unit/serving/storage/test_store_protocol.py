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


@pytest.mark.parametrize("impl", [impl for _, impl in STORES.values()], ids=list(STORES))
def test_no_abstractmethod_flag_remains(impl: type) -> None:
    """The concrete class should have zero unresolved abstract methods."""
    remaining = getattr(impl, "__abstractmethods__", set())
    assert not remaining, f"Unresolved abstract methods: {sorted(remaining)}"


@pytest.mark.parametrize(("abc_class", "impl"), list(STORES.values()), ids=list(STORES))
def test_method_signatures_match(abc_class: type, impl: type) -> None:
    """Concrete method signatures must accept the same parameters as the ABC."""
    for name in _get_abstract_methods(abc_class):
        abc_params = set(inspect.signature(getattr(abc_class, name)).parameters)
        impl_params = set(inspect.signature(getattr(impl, name)).parameters)
        assert abc_params == impl_params, (
            f"{name}: signature mismatch — "
            f"ABC has {sorted(abc_params)}, impl has {sorted(impl_params)}"
        )


def _public_methods(cls: type) -> set[str]:
    return {
        name for name, _ in inspect.getmembers(cls, inspect.isroutine) if not name.startswith("_")
    }


def test_postgres_operations_are_declared_on_operational_store() -> None:
    """Only connection binding and shared spend hooks live outside the store contract."""
    extra = _public_methods(PostgresOperationalStore) - _public_methods(OperationalStore)
    assert extra == {"on_connection", "shared_spend_backend", "shared_spend_root"}


def test_cached_store_explicitly_handles_every_operational_store_method() -> None:
    """Default implementations on the ABC must also get an explicit caching decision."""
    missing = sorted(_public_methods(OperationalStore) - vars(CachedOperationalStore).keys())
    assert not missing, f"Override or explicitly forward these operations in the cache: {missing}"
