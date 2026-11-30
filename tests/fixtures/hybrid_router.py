"""Backends and a policy for HybridRouter's composition contracts: a policy that always
names one backend, a backend that counts feedback and lifecycle calls, and a routing
observation.

They lived in ``tests/unit/routing/test_hybrid_router.py``, which other test modules
imported. Imported from a test module, the helpers loaded a second copy of it; from here
there is one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from routing.decisions import RoutingDecision, RoutingTarget
from routing.routers import RoutingObservation

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from routing.protocols import RoutingRequestOptions


_MODEL_ID = "combo-model"


_MESSAGES = [{"role": "user", "content": "hello"}]


_LOCAL_ENDPOINT = f"{_MODEL_ID}:local-12003"


_CLOUD_ENDPOINT = f"{_MODEL_ID}:zai-api"


@dataclass
class _ForceBackend:
    """Test policy that always names one backend, optionally with a target.

    Stands in for the Greedy/Nimbus policies a later task will add; the hybrid
    seam must be exercised without shipping a production policy here.
    """

    backend_name: str
    target: RoutingTarget | None = None
    fallbacks: tuple[str, ...] = ()
    calls: list[str] = field(default_factory=list)

    def select_backend(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> RoutingDecision:
        self.calls.append(model_id)
        return RoutingDecision(backend=self.backend_name, target=self.target)

    def fallback_backends(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        decision: RoutingDecision,
        *,
        routing_options: RoutingRequestOptions | None = None,
        **params: Any,
    ) -> tuple[str, ...]:
        return self.fallbacks


@dataclass
class _CountingBackend:
    """Minimal backend double that counts feedback and lifecycle calls.

    ``starts_before_this_call`` models a router another owner already started:
    the first start this backend attempts then reports "already running".
    """

    backend_name: str
    owns: bool = True
    observations: list[str] = field(default_factory=list)
    starts: int = 0
    stops: int = 0
    starts_before_this_call: int = 0
    is_local: bool = False
    is_cloud: bool = False
    serves_model: bool = True
    resolved_target: str | None = None
    targets_seen: list[RoutingTarget | None] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.backend_name

    async def chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        target: RoutingTarget | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        self.targets_seen.append(target)
        return {"choices": [], "model": model_id}

    async def stream_chat_completion(
        self,
        model_id: str,
        messages: list[dict[str, Any]],
        *,
        routing_options: RoutingRequestOptions | None = None,
        target: RoutingTarget | None = None,
        **params: Any,
    ) -> AsyncGenerator[str, None]:
        self.targets_seen.append(target)
        yield "data: [DONE]\n\n"

    def record_observation(self, obs: RoutingObservation) -> None:
        self.observations.append(obs.endpoint_id)

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        return {self.backend_name: {"circuit_state": "closed"}}

    def owns_observation(self, obs: RoutingObservation) -> bool:
        return self.owns

    def serves(self, model_id: str) -> bool:
        return self.serves_model

    def resolve_target(self, target: RoutingTarget, model_id: str) -> str | None:
        return self.resolved_target

    async def start(self) -> bool:
        self.starts += 1
        return self.starts > self.starts_before_this_call

    async def stop(self) -> bool:
        self.stops += 1
        return True


def _observation(
    endpoint_id: str,
    *,
    request_id: str | None = None,
    terminal: bool = True,
    success: bool = True,
) -> RoutingObservation:
    return RoutingObservation(
        model_id=_MODEL_ID,
        endpoint_id=endpoint_id,
        ttft_ms=10.0,
        total_latency_ms=30.0,
        token_count=4,
        success=success,
        request_id=request_id,
        terminal=terminal,
    )
