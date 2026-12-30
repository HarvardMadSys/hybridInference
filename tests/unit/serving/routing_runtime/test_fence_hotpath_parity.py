"""Parity and concurrency tests for lock-free RoutingSecurityGate snapshot reads."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from serving.routing_runtime.fence import (
    RoutingSecurityGate,
    _EndpointPolicyBlockedError,
    _ModelPolicyBlockedError,
    _ModelSecurityPolicy,
)
from serving.routing_runtime.snapshot import SnapshotStamp


@pytest.mark.unit
def test_routing_security_gate_rcu_snapshot_parity_and_thread_safety() -> None:
    """RCU snapshot reflects every mutator immediately and stays consistent under concurrency."""
    gate = RoutingSecurityGate()
    gate.seed_baseline_model(
        "m1",
        aliases=("m1-alias",),
        required_role="free",
        allowed_route_ids=frozenset({"m1:ep1"}),
    )
    adapter = SimpleNamespace(
        config=SimpleNamespace(id="m1", provider="prov-a", route_id="m1:ep1", endpoint_id="m1:ep1"),
        _key_pool=None,
    )
    gate.check_attempt(
        model_id="m1-alias", endpoint_id="m1:ep1", adapter=adapter, caller_role="free"
    )
    assert gate.alias_owner("m1-alias") == "m1"
    assert gate.disabled_providers == frozenset()
    assert gate.is_model_retired("m1-alias") is False
    assert gate.is_canonical_model_retired("m1") is False
    assert gate.has_stored_policy("m1") is False

    gate.observe_local_role_tightening("m1-alias", "pro")
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_attempt(
            model_id="m1-alias", endpoint_id="m1:ep1", adapter=adapter, caller_role="free"
        )
    gate.check_attempt(
        model_id="m1-alias", endpoint_id="m1:ep1", adapter=adapter, caller_role="pro"
    )

    gate.observe_disabled_providers(frozenset({"prov-a"}))
    with pytest.raises(_EndpointPolicyBlockedError):
        gate.check_attempt(
            model_id="m1", endpoint_id="m1:ep1", adapter=adapter, caller_role="admin"
        )
    gate.commit_disabled_providers(frozenset())

    gate.observe_local_zero_weight_endpoint("m1", "m1:ep1")
    with pytest.raises(_EndpointPolicyBlockedError):
        gate.check_attempt(
            model_id="m1", endpoint_id="m1:ep1", adapter=adapter, caller_role="admin"
        )

    # Transient retirement via observe_snapshot must block cross-model adapter reuse.
    retired_snap = SimpleNamespace(
        model_id="m2",
        stamp=SnapshotStamp(epoch="e1", model_revision=1, provider_revision=0),
        candidates=(),
        route_states={},
        weight_overrides={},
        visibility_override=None,
        settings={},
        disabled_providers=frozenset(),
    )
    gate.observe_snapshot(retired_snap)  # type: ignore[arg-type]
    adapter_m2 = SimpleNamespace(
        config=SimpleNamespace(id="m2", provider="prov-a", route_id="m2:ep1"),
        _key_pool=None,
    )
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_attempt(
            model_id="m1", endpoint_id="m1:ep1", adapter=adapter_m2, caller_role="admin"
        )

    # Require every reader to observe each publication. Once an epoch is
    # installed, an unversioned commit is intentionally ignored by the gate.
    states = (frozenset({"prov-b"}), frozenset()) * 50
    sync = threading.Barrier(4, timeout=10)
    errors: list[Exception] = []

    def reader() -> None:
        try:
            for expected in states:
                sync.wait()
                assert gate.disabled_providers == expected
                assert gate.policy_for("m1-alias") == gate.policy_for("m1")
                assert gate.is_canonical_model_retired("m1") is False
                assert gate.is_model_retired("m1-alias") is False
                assert gate.transition_block_for("m1") is None
                sync.wait()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
            sync.abort()

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
        thread.start()
    try:
        for revision, providers in enumerate(states, 1):
            gate.commit_disabled_providers(
                providers,
                epoch="e1",
                provider_revision=revision,
                read_fence_mark=gate.provider_fence_mark(),
            )
            sync.wait()
            sync.wait()
    except threading.BrokenBarrierError:
        if errors:
            raise errors[0] from None
        raise
    finally:
        for thread in threads:
            thread.join()
    assert not errors


@pytest.mark.unit
def test_commit_published_always_publishes_snapshot_even_when_provider_revision_is_stale() -> None:
    """Stale provider_revision must not skip model policy/block snapshot publication."""
    gate = RoutingSecurityGate()
    gate.seed_baseline_model("m1", required_role="free")
    gate.observe_disabled_providers(frozenset({"prov-x"}), epoch="e1", provider_revision=5)

    # Install a transition block via observe_snapshot tightening role to admin.
    tight_snap = SimpleNamespace(
        model_id="m1",
        stamp=SnapshotStamp(epoch="e1", model_revision=2, provider_revision=4),
        candidates=({"route_id": "m1:ep1", "weight": 1.0},),
        route_states={},
        weight_overrides={},
        visibility_override="admin",
        settings={},
        disabled_providers=frozenset(),
    )
    gate.observe_snapshot(tight_snap)  # type: ignore[arg-type]
    assert gate.transition_block_for("m1") is not None
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_model_entry("m1", caller_role="admin")

    # Commit with stale provider_revision=4 (< 5): disabled_providers early-returns,
    # yet the published admin policy MUST appear and the transition block MUST lift.
    admin_policy = _ModelSecurityPolicy(
        model_id="m1",
        epoch="e1",
        model_revision=2,
        required_role="admin",
        allowed_route_ids=frozenset({"m1:ep1"}),
    )
    gate.commit_published(
        admin_policy,
        SnapshotStamp(epoch="e1", model_revision=2, provider_revision=4),
        disabled_providers=frozenset(),
    )
    policy = gate.policy_for("m1")
    assert policy is not None
    assert policy.required_role == "admin"
    assert gate.has_stored_policy("m1") is True
    assert gate.transition_block_for("m1") is None
    assert gate.disabled_providers == frozenset({"prov-x"})
    gate.check_model_entry("m1", caller_role="admin")
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_model_entry("m1", caller_role="pro")


@pytest.mark.unit
def test_startup_fence_and_transition_block_fail_closed_across_stale_commits() -> None:
    """Startup fences and transition blocks remain fail-closed until target revision commits."""
    gate = RoutingSecurityGate()
    gate.seed_baseline_model("m1", required_role="free")
    gate.install_startup_fence(("m1",))

    assert gate.transition_block_for("m1") is not None
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_model_entry("m1", caller_role="admin")

    # Observe a tightening at rev 3; stale commit at rev 2 must not lift the block.
    tight_snap = SimpleNamespace(
        model_id="m1",
        stamp=SnapshotStamp(epoch="e1", model_revision=3, provider_revision=0),
        candidates=({"route_id": "m1:ep1", "weight": 1.0},),
        route_states={},
        weight_overrides={},
        visibility_override="internal",
        settings={},
        disabled_providers=frozenset(),
    )
    gate.observe_snapshot(tight_snap)  # type: ignore[arg-type]
    gate.commit_published(
        _ModelSecurityPolicy(
            model_id="m1",
            epoch="e1",
            model_revision=2,
            required_role="free",
            allowed_route_ids=frozenset({"m1:ep1"}),
        ),
        SnapshotStamp(epoch="e1", model_revision=2, provider_revision=0),
    )
    assert gate.transition_block_for("m1") is not None
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_model_entry("m1", caller_role="admin")

    # Committing target rev 3 lifts the transition block and enforces internal role.
    gate.commit_published(
        _ModelSecurityPolicy(
            model_id="m1",
            epoch="e1",
            model_revision=3,
            required_role="internal",
            allowed_route_ids=frozenset({"m1:ep1"}),
        ),
        SnapshotStamp(epoch="e1", model_revision=3, provider_revision=0),
    )
    assert gate.transition_block_for("m1") is None
    gate.check_model_entry("m1", caller_role="internal")
    with pytest.raises(_ModelPolicyBlockedError):
        gate.check_model_entry("m1", caller_role="pro")


@pytest.mark.unit
def test_active_bundle_not_poisoned_by_retired_model_alias() -> None:
    """Retired alias colliding with an active bundle keeps the live model unretired."""
    from routing.routers import FixedRouter
    from serving.adapters.base import ModelConfig
    from serving.routing_runtime.bundle import LiveRoutingTable, PublishedModelBundle

    gate = RoutingSecurityGate()
    gate.mark_model_retired("m-old", aliases=("m-new",))

    dummy_adapter = SimpleNamespace(
        config=ModelConfig(
            id="m-new",
            name="m-new",
            provider="local",
            base_url="http://127.0.0.1:18000",
            api_key="",
        )
    )
    router = FixedRouter()
    router.register_route("m-new", [(dummy_adapter, 1.0)], required_role="free")
    bundle = PublishedModelBundle(
        model_id="m-new",
        model_type="chat",
        origin="runtime",
        aliases=(),
        required_role="free",
        strategy="fixed",
        stamp=SnapshotStamp(epoch="e1", model_revision=2, provider_revision=0),
        endpoints=(),
        route=router.routes["m-new"],
        route_table=router,
        router=router,
    )
    table = LiveRoutingTable(security_gate=gate)
    table.publish(bundle)

    # Active bundle "m-new" is NOT retired in LiveRoutingTable or canonical check
    # despite "m-old" owning alias "m-new".
    assert table.is_model_retired("m-new") is False
    assert gate.is_canonical_model_retired("m-new") is False
    assert gate.is_model_retired("m-old") is True

    # When "m-new" itself retires, both canonical and table checks flip to retired.
    gate.mark_model_retired("m-new")
    assert gate.is_canonical_model_retired("m-new") is True
    assert table.is_model_retired("m-new") is True
