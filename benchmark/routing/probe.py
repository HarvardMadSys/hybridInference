"""Isolated benchmark-only in-process routing probe for gateway workers.

Installed only inside disposable loopback benchmark workers (``gateway_runner.py
--routing-probe``). Inspects live ``LiveRoutingTable`` published bundles directly to
report actual router classes, scopes, candidate sets, active leases, reservations,
solve/probe/hedge/offload counters, and routing latency without changing production code.
"""

from __future__ import annotations

import importlib
import os
import time
from collections import Counter
from functools import wraps
from time import perf_counter_ns
from typing import Any


def _dist_ms(samples_us: list[int]) -> dict[str, Any]:
    if not samples_us:
        return {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    ordered = sorted(samples_us)
    n = len(ordered)

    def _pct(q: float) -> float:
        idx = max(0, min(n - 1, int((q * n) + 0.999999999) - 1))
        return round(ordered[idx] / 1000.0, 4)

    return {
        "n": n,
        "p50": _pct(0.50),
        "p95": _pct(0.95),
        "p99": _pct(0.99),
        "max": round(ordered[-1] / 1000.0, 4),
    }


def _domain_scope_info(local_b: Any, cloud_b: Any, model_id: str) -> dict[str, Any]:
    local_scope = sorted(local_b.dispatch_scope(model_id)) if local_b is not None else []
    cloud_scope = sorted(cloud_b.dispatch_scope(model_id)) if cloud_b is not None else []
    return {
        "local_backend_class": type(local_b).__name__ if local_b is not None else None,
        "cloud_backend_class": type(cloud_b).__name__ if cloud_b is not None else None,
        "local_scope": local_scope,
        "cloud_scope": cloud_scope,
        "scopes_disjoint": set(local_scope).isdisjoint(set(cloud_scope)),
    }


def _inspect_routewise_router(router: Any, model_id: str) -> dict[str, Any]:
    cfg = getattr(router, "config", None)
    ep_adapters = getattr(router, "_endpoint_adapter", {}) or {}
    profiles = getattr(router, "_latency_profiles", {}) or {}
    active_conc: int | None = 0
    for mgr in (getattr(router, "concurrency_pools", {}) or {}).values():
        raw_active = getattr(mgr, "active", None)
        if not isinstance(raw_active, int) or isinstance(raw_active, bool):
            active_conc = None
            break
        active_conc += raw_active

    now = time.time()
    profile_counts = {
        str(ep_id): (
            int(cnt(now))
            if callable(cnt := getattr(prof, "sample_count", None))
            else (cnt if isinstance(cnt, int) and not isinstance(cnt, bool) else None)
        )
        for ep_id, prof in profiles.items()
    }
    return {
        "candidate_count": len(ep_adapters),
        "candidate_endpoints": sorted(str(k) for k in ep_adapters),
        "budget_alpha": getattr(cfg, "budget_alpha", None),
        "latency_slo_sec": getattr(cfg, "latency_slo_sec", None),
        "latency_hedge_mode": getattr(cfg, "latency_hedge_mode", None),
        "fallback_mode": getattr(cfg, "fallback_mode", None),
        "probe_enabled": getattr(cfg, "routewise_probe_enabled", None),
        "active_concurrency_slots": active_conc,
        "profile_sample_counts": profile_counts,
    }


def _describe_router_instance(model_id: str, bundle: Any) -> dict[str, Any]:
    """Inspect a live ``PublishedModelBundle`` without relying on catalog configuration."""
    router = bundle.router
    router_cls = type(router).__name__

    route_table = getattr(bundle, "route_table", None)
    route_cfg = (
        route_table.routes.get(model_id)
        if route_table is not None and hasattr(route_table, "routes")
        else None
    )
    endpoints: list[dict[str, Any]] = []
    for adapter, weight in getattr(route_cfg, "adapters", ()) or ():
        cfg = getattr(adapter, "config", None)
        if cfg is None:
            continue
        endpoints.append(
            {
                "endpoint_id": getattr(cfg, "endpoint_id", None),
                "provider": getattr(cfg, "provider", None),
                "base_url": getattr(cfg, "base_url", None),
                "deployment_type": getattr(cfg, "deployment_type", None),
                "provider_type": getattr(cfg, "provider_type", None),
                "admission": getattr(cfg, "admission", None),
                "admission_lease_socket": getattr(cfg, "admission_lease_socket", None),
                "weight": float(weight),
                "pricing": dict(getattr(cfg, "pricing", None) or {}),
            }
        )

    raw_leases = getattr(bundle, "active_leases", None)
    if callable(raw_leases):
        active_bundle_leases: int | None = int(raw_leases())
    elif isinstance(raw_leases, (int, float)) and not isinstance(raw_leases, bool):
        active_bundle_leases = int(raw_leases)
    else:
        active_bundle_leases = None

    info: dict[str, Any] = {
        "model_id": model_id,
        "actual_router_class": router_cls,
        "actual_router_module": type(router).__module__,
        "active_bundle_leases": active_bundle_leases,
        "endpoints": endpoints,
        "endpoint_count": len(endpoints),
    }
    if router_cls == "HybridRouter":
        backends = getattr(router, "_backends", {}) or {}
        info["hybrid"] = _domain_scope_info(backends.get("local"), backends.get("cloud"), model_id)
    elif router_cls == "RouteWiseRouter":
        info["routewise"] = _inspect_routewise_router(router, model_id)
    elif router_cls == "NimbusRouter":
        problems_fn = getattr(router, "route_problems", None)
        cloud_rw = getattr(router, "cloud_routewise_router", None)
        info["nimbus"] = {
            **_domain_scope_info(
                getattr(router, "_local", None), getattr(router, "_cloud", None), model_id
            ),
            "uses_cloud_routewise": bool(getattr(router, "uses_cloud_routewise", False)),
            "route_problems": list(problems_fn()) if callable(problems_fn) else [],
            "cloud_routewise": (
                _inspect_routewise_router(cloud_rw, model_id) if cloud_rw is not None else None
            ),
        }
    return info


_ACTIVE_STATE: dict[str, Any] = {}
_ORIGINAL_METHODS: dict[tuple[type[Any], str], Any] = {}

_INT_STATE_KEYS = (
    "fixed_calls",
    "hybrid_decisions",
    "routewise_solves",
    "routewise_re_solves",
    "routewise_reservations",
    "routewise_commits",
    "routewise_terminal_releases",
    "routewise_active_reservations",
    "routewise_unmatched_releases",
    "routewise_stale_epoch_releases",
    "routewise_hand_offs",
    "routewise_hedge_plans",
    "routewise_hedge_dispatches",
    "routewise_hedge_triggered",
    "routewise_hedge_backup_won",
    "routewise_hedge_primary_won",
    "routewise_probe_attempts",
    "routewise_probe_ok",
    "routewise_probe_errors",
    "nimbus_plans",
    "nimbus_unsupported_local",
    "nimbus_cloud_steps",
)
_LIST_STATE_KEYS = (
    "fixed_latency_us",
    "hybrid_latency_us",
    "routewise_solve_latency_us",
    "nimbus_plan_latency_us",
)
_COUNTER_STATE_KEYS = (
    "hybrid_backend_counts",
    "routewise_probe_ok_by_endpoint",
    "nimbus_offload_reasons",
)


def _resolve_msgspec_json_enabled() -> bool | None:
    """Return ``serving.protocols.json_codec.is_stream_msgspec_enabled()`` when available."""
    try:
        json_codec = importlib.import_module("serving.protocols.json_codec")
    except ImportError:
        return None
    fn = getattr(json_codec, "is_stream_msgspec_enabled", None)
    return bool(fn()) if callable(fn) else None


def _patch_method(cls: type[Any], attr: str, wrapper: Any) -> None:
    key = (cls, attr)
    if key not in _ORIGINAL_METHODS:
        _ORIGINAL_METHODS[key] = getattr(cls, attr)
    setattr(cls, attr, wrapper)


def uninstall_routing_probe() -> None:
    """Restore all router class methods wrapped by ``install_routing_probe`` (test isolation)."""
    for (cls, attr), original in list(_ORIGINAL_METHODS.items()):
        setattr(cls, attr, original)
        if hasattr(cls, "_bench_routing_probe_installed"):
            delattr(cls, "_bench_routing_probe_installed")
    _ORIGINAL_METHODS.clear()
    _ACTIVE_STATE.clear()


def install_routing_probe(
    app: Any,
    *,
    worker_id: str = "w0",
    generation: int = 1,
) -> None:
    """Install loopback-only routing introspection & non-invasive counter wrappers."""
    from fastapi.responses import JSONResponse

    from routing.hybrid import HybridRouter
    from routing.nimbus import NimbusRouter
    from routing.routers import FixedRouter
    from routing.routewise.decisions import ProviderReservation
    from routing.routewise.router import RouteWiseRouter

    state = _ACTIVE_STATE

    def _reset_state(*, increment_epoch: bool = False) -> None:
        next_epoch = int(state.get("reset_epoch", 0)) + 1 if increment_epoch else 0
        state.clear()
        state["reset_epoch"] = next_epoch
        for k in _INT_STATE_KEYS:
            state[k] = 0
        for k in _LIST_STATE_KEYS:
            state[k] = []
        for k in _COUNTER_STATE_KEYS:
            state[k] = Counter()

    _reset_state(increment_epoch=False)

    if not getattr(RouteWiseRouter, "_bench_routing_probe_installed", False):
        orig_select = RouteWiseRouter._select_decision

        @wraps(orig_select)
        def _wrapped_select(self: Any, *args: Any, **kwargs: Any) -> Any:
            trace = kwargs.get("trace")
            if trace is None and len(args) >= 3:
                trace = args[2]
            is_resolve = bool(
                trace is not None
                and (
                    getattr(trace, "failed_attempts", None)
                    or getattr(trace, "excluded_endpoint_ids", None)
                )
            )
            t0 = perf_counter_ns()
            decision = orig_select(self, *args, **kwargs)
            state["routewise_solve_latency_us"].append((perf_counter_ns() - t0) // 1000)
            state["routewise_solves"] += 1
            if is_resolve:
                state["routewise_re_solves"] += 1
            if decision is not None:
                if getattr(decision, "reservation", None) is not None:
                    state["routewise_reservations"] += 1
                if (getattr(decision, "metadata", None) or {}).get(
                    "hedge_algorithm"
                ) == "probability_target":
                    state["routewise_hedge_plans"] += 1
            return decision

        orig_commit = RouteWiseRouter._commit_candidate

        @wraps(orig_commit)
        def _wrapped_commit(self: Any, candidate: Any, *args: Any, **kwargs: Any) -> Any:
            reservation = orig_commit(self, candidate, *args, **kwargs)
            if reservation is not None:
                commit_epoch = int(state.get("reset_epoch", 0))
                state["routewise_commits"] += 1
                state["routewise_active_reservations"] += 1
                orig_cb = getattr(reservation, "_release_callback", None)
                released_once = False

                def _tracked_release() -> None:
                    nonlocal released_once
                    if released_once:
                        return
                    released_once = True
                    if "reset_epoch" in state:
                        if int(state["reset_epoch"]) != commit_epoch:
                            state["routewise_stale_epoch_releases"] += 1
                        else:
                            state["routewise_terminal_releases"] += 1
                            if state["routewise_active_reservations"] <= 0:
                                state["routewise_unmatched_releases"] += 1
                            else:
                                state["routewise_active_reservations"] -= 1
                    if orig_cb is not None:
                        orig_cb()

                reservation._release_callback = _tracked_release
            return reservation

        orig_hand_off = ProviderReservation.hand_off

        @wraps(orig_hand_off)
        def _wrapped_hand_off(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not self.released:
                state["routewise_hand_offs"] += 1
            return orig_hand_off(self, *args, **kwargs)

        orig_hedge_dispatch = RouteWiseRouter._record_hedge_dispatch

        @wraps(orig_hedge_dispatch)
        def _wrapped_hedge_dispatch(self: Any, *args: Any, **kwargs: Any) -> Any:
            state["routewise_hedge_dispatches"] += 1
            return orig_hedge_dispatch(self, *args, **kwargs)

        orig_hedge_apply = RouteWiseRouter._apply_hedge_execution_metadata

        @wraps(orig_hedge_apply)
        def _wrapped_hedge_apply(self: Any, decision: Any) -> Any:
            res = orig_hedge_apply(self, decision)
            meta = getattr(decision, "metadata", None) or {}
            if meta.get("hedge_triggered"):
                state["routewise_hedge_triggered"] += 1
                winner = meta.get("hedge_winner")
                if winner in ("backup", "primary"):
                    state[f"routewise_hedge_{winner}_won"] += 1
            return res

        orig_probe_ep = RouteWiseRouter._probe_endpoint

        @wraps(orig_probe_ep)
        async def _wrapped_probe_ep(self: Any, endpoint_id: str, *args: Any, **kwargs: Any) -> Any:
            state["routewise_probe_attempts"] += 1
            result = await orig_probe_ep(self, endpoint_id, *args, **kwargs)
            if result is not None:
                if getattr(result, "ok", False):
                    state["routewise_probe_ok"] += 1
                    state["routewise_probe_ok_by_endpoint"][str(endpoint_id)] += 1
                else:
                    state["routewise_probe_errors"] += 1
            return result

        _patch_method(RouteWiseRouter, "_select_decision", _wrapped_select)
        _patch_method(RouteWiseRouter, "_commit_candidate", _wrapped_commit)
        _patch_method(ProviderReservation, "hand_off", _wrapped_hand_off)
        _patch_method(RouteWiseRouter, "_record_hedge_dispatch", _wrapped_hedge_dispatch)
        _patch_method(RouteWiseRouter, "_apply_hedge_execution_metadata", _wrapped_hedge_apply)
        _patch_method(RouteWiseRouter, "_probe_endpoint", _wrapped_probe_ep)
        RouteWiseRouter._bench_routing_probe_installed = True  # type: ignore[attr-defined]

    def _wrap_timed(
        cls: type[Any],
        attr: str,
        count_key: str,
        latency_key: str,
        on_result: Any = None,
    ) -> None:
        orig = getattr(cls, attr)

        @wraps(orig)
        def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            t0 = perf_counter_ns()
            res = orig(self, *args, **kwargs)
            state[latency_key].append((perf_counter_ns() - t0) // 1000)
            state[count_key] += 1
            if on_result is not None and res is not None:
                on_result(res)
            return res

        _patch_method(cls, attr, _wrapped)

    if not getattr(HybridRouter, "_bench_routing_probe_installed", False):
        _wrap_timed(
            HybridRouter,
            "select_decision",
            "hybrid_decisions",
            "hybrid_latency_us",
            lambda dec: (
                state["hybrid_backend_counts"].__setitem__(
                    str(dec.backend), state["hybrid_backend_counts"][str(dec.backend)] + 1
                )
                if getattr(dec, "backend", None)
                else None
            ),
        )
        HybridRouter._bench_routing_probe_installed = True  # type: ignore[attr-defined]

    if not getattr(FixedRouter, "_bench_routing_probe_installed", False):
        _wrap_timed(FixedRouter, "_select_and_claim_adapter", "fixed_calls", "fixed_latency_us")
        FixedRouter._bench_routing_probe_installed = True  # type: ignore[attr-defined]

    if not getattr(NimbusRouter, "_bench_routing_probe_installed", False):
        _wrap_timed(
            NimbusRouter,
            "surface_plan",
            "nimbus_plans",
            "nimbus_plan_latency_us",
            lambda plan: (
                state.__setitem__("nimbus_unsupported_local", state["nimbus_unsupported_local"] + 1)
                if getattr(plan, "unsupported", None) is not None
                else None
            ),
        )
        orig_nimbus_cloud = NimbusRouter._cloud_step

        @wraps(orig_nimbus_cloud)
        def _wrapped_nimbus_cloud(self: Any, *args: Any, **kwargs: Any) -> Any:
            step = orig_nimbus_cloud(self, *args, **kwargs)
            state["nimbus_cloud_steps"] += 1
            if offload := getattr(step, "offload", None):
                state["nimbus_offload_reasons"][str(offload)] += 1
            return step

        _patch_method(NimbusRouter, "_cloud_step", _wrapped_nimbus_cloud)
        NimbusRouter._bench_routing_probe_installed = True  # type: ignore[attr-defined]

    def _snapshot() -> dict[str, Any]:
        from benchmark.common.gateway_runner import resolve_stream_codec_runtime

        services = getattr(app.state, "services", None)
        live_table = getattr(services, "live_routing_table", None) if services is not None else None
        models: dict[str, Any] = {}
        inflight_leases: list[dict[str, Any]] = []
        if live_table is not None:
            for mid, bundle in sorted(live_table.all_bundles().items()):
                models[str(mid)] = _describe_router_instance(str(mid), bundle)
            if hasattr(live_table, "inflight_bundle_leases"):
                inflight_leases = [
                    {"model_id": str(mid), "generation": str(gen), "active": int(count)}
                    for mid, gen, count in live_table.inflight_bundle_leases()
                ]
        codec_rt = resolve_stream_codec_runtime()
        return {
            "worker_id": worker_id,
            "pid": os.getpid(),
            "generation": int(generation),
            "reset_epoch": int(state.get("reset_epoch", 0)),
            "routewise_stale_epoch_releases": int(state["routewise_stale_epoch_releases"]),
            "batch_codec_enabled": codec_rt["batch_codec_enabled"],
            "active_stream_codec_backend": codec_rt["active_stream_codec_backend"],
            "msgspec_json_enabled": _resolve_msgspec_json_enabled(),
            "live_routing_table_present": live_table is not None,
            "models": models,
            "inflight_bundle_leases": inflight_leases,
            "counters": {
                "fixed": {
                    "selection_calls": state["fixed_calls"],
                    "selection_ms": _dist_ms(state["fixed_latency_us"]),
                },
                "hybrid": {
                    "decisions": state["hybrid_decisions"],
                    "backend_counts": dict(state["hybrid_backend_counts"]),
                    "decision_ms": _dist_ms(state["hybrid_latency_us"]),
                },
                "routewise": {
                    **{
                        k.removeprefix("routewise_"): state[k]
                        for k in _INT_STATE_KEYS
                        if k.startswith("routewise_")
                    },
                    "solve_ms": _dist_ms(state["routewise_solve_latency_us"]),
                    "probe_ok_by_endpoint": dict(state["routewise_probe_ok_by_endpoint"]),
                },
                "nimbus": {
                    "plans": state["nimbus_plans"],
                    "plan_ms": _dist_ms(state["nimbus_plan_latency_us"]),
                    "unsupported_local": state["nimbus_unsupported_local"],
                    "cloud_steps": state["nimbus_cloud_steps"],
                    "offload_reasons": dict(state["nimbus_offload_reasons"]),
                },
            },
        }

    profiler = None
    cpu_start = 0.0

    @app.get("/__bench__/routing")
    async def bench_routing() -> JSONResponse:
        nonlocal profiler
        if profiler is None:
            return JSONResponse(_snapshot())
        profiler.disable()
        cpu_ms = (time.thread_time() - cpu_start) * 1000
        # cProfile's default timer includes waits. Keep event-loop CPU independent
        # and report self time as elapsed time, never as a percentage of CPU.
        from pstats import Stats

        entries = Stats(profiler).stats
        profiler = None
        snapshot = _snapshot()
        snapshot["cpu_profile"] = {
            "thread_cpu_ms": round(cpu_ms, 3),
            "top_self_time": [
                {
                    "file": os.path.basename(file),
                    "line": line,
                    "function": func,
                    "calls": stats[1],
                    "self_elapsed_ms": round(stats[2] * 1000, 3),
                }
                for (file, line, func), stats in sorted(
                    entries.items(), key=lambda item: item[1][2], reverse=True
                )[:20]
            ],
        }
        return JSONResponse(snapshot)

    @app.post("/__bench__/routing/reset")
    async def bench_routing_reset(profile_cpu: bool = False) -> JSONResponse:
        nonlocal profiler, cpu_start
        if profiler is not None:
            profiler.disable()
            profiler = None
        _reset_state(increment_epoch=True)
        if profile_cpu:
            import cProfile

            profiler = cProfile.Profile()
            cpu_start = time.thread_time()
            profiler.enable()
        return JSONResponse({"ok": True, "worker_id": worker_id, "pid": os.getpid()})

    @app.post("/__bench__/routing/probe-once")
    async def bench_routing_probe_once(model: str | None = None) -> JSONResponse:
        services = getattr(app.state, "services", None)
        live_table = getattr(services, "live_routing_table", None) if services is not None else None
        if live_table is None:
            return JSONResponse({"error": "live_routing_table_unavailable"}, status_code=503)
        results: list[dict[str, Any]] = []
        for mid, bundle in sorted(live_table.all_bundles().items()):
            if model and mid != model:
                continue
            router = bundle.router
            rw = (
                router
                if type(router).__name__ == "RouteWiseRouter"
                else getattr(router, "cloud_routewise_router", None)
            )
            if rw is None or not hasattr(rw, "run_probe_once"):
                continue
            probe_res = await rw.run_probe_once(model_id=mid, idle_only=False)
            for item in probe_res or ():
                results.append(
                    {
                        "model_id": getattr(item, "model_id", mid),
                        "endpoint_id": getattr(item, "endpoint_id", None),
                        "ok": bool(getattr(item, "ok", False)),
                        "ttft_ms": getattr(item, "ttft_ms", None),
                        "error": getattr(item, "error", None),
                    }
                )
        all_ok = bool(results) and all(bool(r.get("ok")) for r in results)
        return JSONResponse(
            {
                "ok": all_ok,
                "http_ok": True,
                "worker_id": worker_id,
                "pid": os.getpid(),
                "results": results,
            }
        )
