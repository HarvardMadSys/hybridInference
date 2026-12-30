"""Unit tests for the loopback benchmark routing probe epoch isolation and telemetry."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from benchmark.routing.probe import install_routing_probe, uninstall_routing_probe
from routing.routewise.router import RouteWiseRouter

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolate_routing_probe_wrappers() -> Iterator[None]:
    """Restore wrapped router methods after every test."""
    try:
        yield
    finally:
        uninstall_routing_probe()


@pytest.mark.unit
def test_probe_cross_reset_reservation_epoch_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Releasing a pre-reset reservation must not corrupt post-reset counters or mask active leaks."""
    app = FastAPI()
    app.state.services = SimpleNamespace(live_routing_table=None)
    install_routing_probe(app, worker_id="w0", generation=1)

    ended_claims: list[Any] = []
    router = object.__new__(RouteWiseRouter)
    router._health_registry = SimpleNamespace(  # type: ignore[assignment]
        begin_dispatch=lambda ep: f"claim:{ep}:{len(ended_claims)}",
        end_dispatch=lambda claim: ended_claims.append(claim),
    )

    def _commit(ep: str = "m:0") -> Any:
        res = router._commit_candidate(
            SimpleNamespace(endpoint_id=ep, provider_type="on_demand")  # type: ignore[arg-type]
        )
        assert res is not None
        return res

    with TestClient(app) as client:
        snap_init = client.get("/__bench__/routing").json()
        assert snap_init["reset_epoch"] == 0
        assert snap_init["routewise_stale_epoch_releases"] == 0
        assert snap_init["counters"]["routewise"]["stale_epoch_releases"] == 0

        old = _commit("m:old")
        handed_old_release = _commit("m:handed").hand_off()
        assert client.post("/__bench__/routing/reset").status_code == 200

        current = _commit("m:current")
        snap_new = client.get("/__bench__/routing").json()
        rw_new = snap_new["counters"]["routewise"]
        assert snap_new["reset_epoch"] == 1
        assert current.released is False
        assert rw_new["commits"] == 1
        assert rw_new["active_reservations"] == 1
        assert rw_new["terminal_releases"] == 0
        assert rw_new["unmatched_releases"] == 0
        assert rw_new["stale_epoch_releases"] == 0

        # Release pre-reset reservation: must run orig_cb, increment stale_epoch_releases only.
        old.release()
        assert len(ended_claims) == 1
        old.release()  # idempotent: must not double-count or double-call orig_cb
        assert len(ended_claims) == 1

        snap_after_old = client.get("/__bench__/routing").json()
        rw_after_old = snap_after_old["counters"]["routewise"]
        assert current.released is False
        assert snap_after_old["reset_epoch"] == 1
        assert snap_after_old["routewise_stale_epoch_releases"] == 1
        assert rw_after_old["commits"] == 1
        assert rw_after_old["active_reservations"] == 1
        assert rw_after_old["terminal_releases"] == 0
        assert rw_after_old["unmatched_releases"] == 0
        assert rw_after_old["stale_epoch_releases"] == 1

        # Releasing a pre-reset handed-off reservation also stays isolated to stale_epoch_releases.
        handed_old_release()
        assert len(ended_claims) == 2
        snap_after_handed = client.get("/__bench__/routing").json()
        rw_after_handed = snap_after_handed["counters"]["routewise"]
        assert rw_after_handed["active_reservations"] == 1
        assert rw_after_handed["terminal_releases"] == 0
        assert rw_after_handed["unmatched_releases"] == 0
        assert rw_after_handed["stale_epoch_releases"] == 2
        assert snap_after_handed["routewise_stale_epoch_releases"] == 2

        # Release current-epoch reservation: must cleanly decrement active and increment terminal.
        current.release()
        assert len(ended_claims) == 3
        assert current.released is True
        snap_after_cur = client.get("/__bench__/routing").json()
        rw_after_cur = snap_after_cur["counters"]["routewise"]
        assert rw_after_cur["commits"] == 1
        assert rw_after_cur["active_reservations"] == 0
        assert rw_after_cur["terminal_releases"] == 1
        assert rw_after_cur["unmatched_releases"] == 0
        assert rw_after_cur["stale_epoch_releases"] == 2

        # Subsequent reset increments reset_epoch and zeroes per-window stale_epoch_releases.
        assert client.post("/__bench__/routing/reset").status_code == 200
        snap_epoch2 = client.get("/__bench__/routing").json()
        assert snap_epoch2["reset_epoch"] == 2
        assert snap_epoch2["routewise_stale_epoch_releases"] == 0
        assert snap_epoch2["counters"]["routewise"]["stale_epoch_releases"] == 0

        # Missing reset_epoch key in probe state must not silently skip release accounting.
        from benchmark.routing import probe as probe_mod

        orphan = _commit("m:missing-epoch")
        probe_mod._ACTIVE_STATE.pop("reset_epoch", None)
        orphan.release()
        assert len(ended_claims) == 4
        assert probe_mod._ACTIVE_STATE["routewise_stale_epoch_releases"] == 1
        assert client.post("/__bench__/routing/reset").status_code == 200

        # Guarded msgspec_json_enabled reports None when absent (even if parent package
        # previously bound a json_codec attribute) and bool when available.
        import serving.protocols as protocols_pkg
        from benchmark.common.gateway_runner import resolve_stream_codec_runtime

        monkeypatch.setitem(sys.modules, "serving.protocols.stream_codec", None)

        fake_json_codec = types.ModuleType("serving.protocols.json_codec")
        fake_json_codec.is_stream_msgspec_enabled = lambda: True  # type: ignore[attr-defined]
        monkeypatch.setattr(protocols_pkg, "json_codec", fake_json_codec, raising=False)
        monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", None)
        snap_absent = client.get("/__bench__/routing").json()
        assert snap_absent["msgspec_json_enabled"] is None
        assert snap_absent["batch_codec_enabled"] is False
        assert snap_absent["active_stream_codec_backend"] == "stdlib"
        assert resolve_stream_codec_runtime() == {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "stdlib",
            "msgspec_json_enabled": None,
        }

        monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", fake_json_codec)
        snap_msgspec = client.get("/__bench__/routing").json()
        assert snap_msgspec["msgspec_json_enabled"] is True
        assert snap_msgspec["batch_codec_enabled"] is False
        assert snap_msgspec["active_stream_codec_backend"] == "msgspec"
        assert resolve_stream_codec_runtime() == {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "msgspec",
            "msgspec_json_enabled": True,
        }

        fake_json_codec.is_stream_msgspec_enabled = lambda: False  # type: ignore[attr-defined]
        snap_stdlib = client.get("/__bench__/routing").json()
        assert snap_stdlib["msgspec_json_enabled"] is False
        assert snap_stdlib["batch_codec_enabled"] is False
        assert snap_stdlib["active_stream_codec_backend"] == "stdlib"
        assert resolve_stream_codec_runtime() == {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "stdlib",
            "msgspec_json_enabled": False,
        }

        # Buttonless json_codec (exposing loads_json without is_stream_msgspec_enabled) resolves True.
        buttonless_jc = types.ModuleType("serving.protocols.json_codec")
        buttonless_jc.loads_json = lambda raw: raw  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "serving.protocols.json_codec", buttonless_jc)
        assert resolve_stream_codec_runtime() == {
            "batch_codec_enabled": False,
            "active_stream_codec_backend": "msgspec",
            "msgspec_json_enabled": True,
        }
