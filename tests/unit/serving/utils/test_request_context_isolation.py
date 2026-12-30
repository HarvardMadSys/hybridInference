"""A synchronous test shares its worker's ContextVar context with later tests."""

import pytest

from serving.utils import context as req_ctx


@pytest.fixture(scope="module", autouse=True)
def _worker_context():
    # Bracket conftest's per-test reset without depending on test order or worker assignment.
    with req_ctx.push(affinity_key="previous"):
        yield
        assert req_ctx.get()["affinity_key"] == "previous"


def test_sync_test_neither_inherits_nor_leaks_a_routing_pin():
    assert req_ctx.get() == {}
    req_ctx.set({"request_id": "here", "affinity_key": "current"})
    assert req_ctx.get()["affinity_key"] == "current"
