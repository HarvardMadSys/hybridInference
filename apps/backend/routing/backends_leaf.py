"""The leaf backend: one adapter, bound to one endpoint, executed as it is.

This is the end of the dispatch recursion and nothing more: it calls the adapter
it was built with and hands back whatever that call produced. It keeps no queue,
no reservation, no health record, no failed-attempt sample, no routing metadata
and no connection lifecycle, because every one of those already belongs to the
router that chose this endpoint -- a second copy here would double-count them.

The call signatures are the adapter's own, not the router's. A leaf stands in for one
adapter wherever an adapter is executed, so the router that wrapped it keeps
doing the deciding, the admission, the accounting and the metadata.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from routing.dispatch import (
    BackendDispatch,
    DispatchMismatchError,
    EndpointBinding,
    ExecuteEndpoint,
)
from routing.endpoints import endpoint_id_for_adapter
from serving.adapters import attempt_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from routing.decisions import RoutingTarget
    from routing.protocols import OutboundDispatchGate
    from routing.routers import RoutingObservation

__all__ = ["LEAF_EXECUTOR_PARAM", "LeafBackend", "LeafExecutor"]

_UNSET_API_KEY = object()

#: Optional internal execution hook passed in ``params`` for surfaces that
#: execute a non-chat protocol (such as ``/v1/messages`` across mixed native
#: and OpenAI-compatible candidates) at each bound :class:`LeafBackend` hop
#: without coupling ``routing/`` to upper serving protocol modules.
LEAF_EXECUTOR_PARAM = "_leaf_executor"


class LeafExecutor(Protocol):
    """Protocol-agnostic execution delegate run at one bound :class:`LeafBackend` hop."""

    async def execute_unary(
        self,
        adapter: Any,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Run one unary attempt on *adapter* and return a dict carrying optional ``_routing``."""
        ...

    def execute_stream(
        self,
        adapter: Any,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> AsyncIterator[Any]:
        """Return the async stream iterator for one streaming attempt on *adapter*."""
        ...


class _SendCheck:
    """The gate's check of one attempt, published for its adapter to repeat right before a send.

    Whatever the call creates -- a connection, a timer, a task -- keeps a copy of the
    request context, and this object with it, for as long as it lives. A pooled
    connection lives for as long as requests keep coming, so the prompt is let go when
    the attempt ends.
    """

    __slots__ = ("_guard", "_leaf", "_messages", "_outer", "_params")

    def __init__(
        self,
        leaf: LeafBackend,
        messages: list[dict[str, Any]],
        params: Mapping[str, Any],
    ) -> None:
        self._guard = attempt_context.get_dispatch_guard()
        self._leaf: LeafBackend | None = leaf
        self._messages = messages
        self._params = params
        self._outer = attempt_context.get_attempt_state().send_validator

    def __call__(self, adapter: Any, selected_api_key: str | None = None) -> None:
        if self._leaf is None:
            raise RuntimeError("the attempt has ended, so its sends cannot be checked")
        if callable(self._guard):
            self._guard()
        if callable(self._outer):
            self._outer(adapter, selected_api_key)
        self._leaf._check_dispatch(
            self._messages,
            self._params,
            adapter=adapter,
            selected_api_key=selected_api_key,
            at_send_time=True,
        )

    def end(self) -> None:
        """Let the prompt go, and refuse any later send."""
        self._guard, self._leaf, self._messages, self._params, self._outer = (
            None,
            None,
            [],
            {},
            None,
        )


class _GuardedStreamIterator:
    """Thin async-iterator wrapper enforcing dispatch checks on first pull without an extra generator frame."""

    __slots__ = ("_executor", "_inner", "_leaf", "_messages", "_params", "_started", "_validator")

    def __init__(
        self,
        leaf: LeafBackend,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
        *,
        executor: LeafExecutor | None = None,
    ) -> None:
        self._leaf = leaf
        self._messages = messages
        self._params = params
        self._executor = executor
        self._inner: Any = None
        self._started = False
        self._validator = _SendCheck(leaf, messages, params)

    def _end(self) -> None:
        """Drop retained prompt and validator references once the stream ends or aborts."""
        self._messages = []
        self._params = {}
        self._validator.end()

    def __aiter__(self) -> _GuardedStreamIterator:
        return self

    async def __anext__(self) -> Any:
        if not self._started:
            try:
                if attempt_context.get_dispatch_guard() is None and callable(
                    self._validator._guard
                ):
                    self._validator._guard()
                self._leaf._check_dispatch(self._messages, self._params)
                with (
                    attempt_context.clear_dispatch_guard(),
                    attempt_context.push_attempt_state(send_validator=self._validator),
                ):
                    stream = (
                        self._executor.execute_stream(
                            self._leaf._adapter, self._messages, self._params
                        )
                        if self._executor is not None
                        else self._leaf._adapter.stream_chat_completion(
                            self._messages, **self._params
                        )
                    )
                    self._inner = stream.__aiter__()
                self._started = True
            except BaseException:
                self._end()
                raise
        try:
            with (
                attempt_context.clear_dispatch_guard(),
                attempt_context.push_attempt_state(send_validator=self._validator),
            ):
                return await self._inner.__anext__()
        except BaseException:
            # Over, whichever way: exhausted, failed or cancelled.
            self._end()
            raise

    async def aclose(self) -> None:
        self._end()
        if self._inner is not None:
            close = getattr(self._inner, "aclose", None)
            if callable(close):
                await close()


class LeafBackend:
    """One adapter, bound to one endpoint, executed as it is.

    This is the end of the dispatch recursion and nothing more: it calls the
    adapter it was built with and hands back whatever that call produced. It
    keeps no queue, no reservation, no health record, no failed-attempt sample,
    no ``_routing`` block and no connection lifecycle, because every one of those
    already belongs to the router that chose this endpoint -- a second copy here
    would double-count them.

    Binding the adapter is what makes "execute exactly this endpoint" true rather
    than conventional. Nothing is looked up at dispatch time, so a route edit
    cannot redirect a request that is already in flight, and a caller releases
    the capacity it reserved through the reservation it already holds rather than
    through anything this object remembers.

    ``config`` is the adapter's own config object, not a copy: upstream metadata,
    endpoint identity and the response ``_routing`` block are all read from it,
    and a copy would silently stop matching the adapter it came from.

    The call signatures are the adapter's, not the router's. A leaf stands in for
    one adapter wherever an adapter is executed, so the router that wrapped it
    keeps doing the deciding, the admission, the accounting and the metadata.

    Args:
        adapter: The adapter that runs this endpoint.
        endpoint_id: Canonical endpoint id, recorded for identity and diagnostics.
        model_id: Canonical model the endpoint was resolved for.
        pool_id: Pool the binding was resolved inside, when the caller knows it.
        generation: Route-table generation the binding was taken from. Diagnostics
            only; nothing consults it to decide where a request goes.
        name: Identity reported in diagnostics.
    """

    __slots__ = (
        "_adapter",
        "_caller_role",
        "_dispatch_gate",
        "_endpoint_id",
        "_generation",
        "_model_id",
        "_model_role_exempt",
        "_name",
        "_pool_id",
    )

    def __init__(
        self,
        adapter: Any,
        *,
        endpoint_id: str,
        model_id: str,
        pool_id: str | None = None,
        generation: int | None = None,
        name: str = "leaf",
        dispatch_gate: OutboundDispatchGate | None = None,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
    ) -> None:
        if not endpoint_id:
            raise ValueError("LeafBackend requires a non-empty endpoint_id")
        if not model_id:
            raise ValueError("LeafBackend requires a non-empty model_id")
        if endpoint_id_for_adapter(adapter) != endpoint_id:
            raise DispatchMismatchError("LeafBackend endpoint does not match its adapter")
        if getattr(adapter, "reports_leg_outcomes", False) is True:
            # A composite executor races or fans out across endpoints, so binding
            # it to one endpoint would be a claim it cannot keep -- and the
            # per-leg accounting it already does would sit under a boundary that
            # says one endpoint ran. Composition belongs above the leaf.
            #
            # Read as the literal True, like every other caller of this marker: a
            # test double built from MagicMock answers any attribute with a
            # truthy Mock, and a leaf must not refuse an ordinary adapter because
            # of what the double would have said.
            raise DispatchMismatchError(
                f"{type(adapter).__name__} executes across endpoints and cannot be bound "
                f"to the single endpoint {endpoint_id!r}; wrap each leg in its own leaf"
            )
        self._adapter = adapter
        self._endpoint_id = endpoint_id
        self._model_id = model_id
        self._pool_id = pool_id
        self._generation = generation
        self._name = name
        self._dispatch_gate = dispatch_gate
        self._caller_role = caller_role
        self._model_role_exempt = bool(model_role_exempt)

    @classmethod
    def for_binding(
        cls,
        binding: EndpointBinding,
        *,
        name: str = "leaf",
        dispatch_gate: OutboundDispatchGate | None = None,
        caller_role: str | None = None,
        model_role_exempt: bool = False,
    ) -> LeafBackend:
        """Return the leaf that executes ``binding``."""
        return cls(
            binding.adapter,
            endpoint_id=binding.endpoint_id,
            model_id=binding.model_id,
            pool_id=binding.pool_id,
            generation=binding.generation,
            name=name,
            dispatch_gate=dispatch_gate,
            caller_role=caller_role,
            model_role_exempt=model_role_exempt,
        )

    @property
    def config(self) -> Any:
        """Return the bound adapter's own config object."""
        return self._adapter.config

    @property
    def adapter(self) -> Any:
        """Return the bound adapter."""
        return self._adapter

    @property
    def endpoint_id(self) -> str:
        """Return the one endpoint this leaf executes."""
        return self._endpoint_id

    @property
    def model_id(self) -> str:
        """Return the model the endpoint was resolved for."""
        return self._model_id

    @property
    def pool_id(self) -> str | None:
        """Return the pool the binding was resolved inside, if it was named."""
        return self._pool_id

    @property
    def generation(self) -> int | None:
        """Return the route-table generation the binding was taken from."""
        return self._generation

    @property
    def name(self) -> str:
        """Return this leaf's identity in diagnostics."""
        return self._name

    def _check_dispatch(
        self,
        messages: list[dict[str, Any]],
        params: Mapping[str, Any],
        *,
        adapter: Any | None = None,
        selected_api_key: Any = _UNSET_API_KEY,
        at_send_time: bool = False,
    ) -> None:
        target = self._adapter if adapter is None else adapter
        if not at_send_time:
            attempt_context.check_dispatch_guard()
        if self._dispatch_gate is not None:
            kwargs: dict[str, Any] = {
                "model_id": self._model_id,
                "endpoint_id": self._endpoint_id,
                "adapter": target,
                "messages": messages,
                "params": params,
                "caller_role": self._caller_role,
                "model_role_exempt": self._model_role_exempt,
                "at_send_time": at_send_time,
            }
            if selected_api_key is not _UNSET_API_KEY:
                kwargs["selected_api_key"] = selected_api_key
            self._dispatch_gate.check_attempt(**kwargs)

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> dict[str, Any]:
        """Run the bound adapter and return its response unchanged."""
        executor: LeafExecutor | None = params.pop(LEAF_EXECUTOR_PARAM, None)
        self._check_dispatch(messages, params)
        if (
            self._dispatch_gate is None
            and attempt_context.get_attempt_state().send_validator is None
            and attempt_context.get_dispatch_guard() is None
        ):
            if executor is not None:
                return await executor.execute_unary(self._adapter, messages, params)
            return await self._adapter.chat_completion(messages, **params)
        validator = _SendCheck(self, messages, params)
        try:
            with (
                attempt_context.clear_dispatch_guard(),
                attempt_context.push_attempt_state(send_validator=validator),
            ):
                if executor is not None:
                    return await executor.execute_unary(self._adapter, messages, params)
                return await self._adapter.chat_completion(messages, **params)
        finally:
            validator.end()

    def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> AsyncIterator[Any]:
        """Return the bound adapter's own iterator (guarded on first pull when gated).

        A plain ``def`` on purpose: wrapping it in another generator would insert
        a frame between the caller and the upstream stream, which changes when the
        connection is opened and closed and can swallow a cancellation.
        """
        executor: LeafExecutor | None = params.pop(LEAF_EXECUTOR_PARAM, None)
        if (
            self._dispatch_gate is None
            and attempt_context.get_attempt_state().send_validator is None
            and attempt_context.get_dispatch_guard() is None
        ):
            if executor is not None:
                return executor.execute_stream(self._adapter, messages, params)
            return self._adapter.stream_chat_completion(messages, **params)
        self._check_dispatch(messages, params)
        return _GuardedStreamIterator(self, messages, params, executor=executor)

    def owns_observation(self, obs: RoutingObservation) -> bool:
        """Return whether ``obs`` names the endpoint this leaf executed."""
        return obs.model_id == self._model_id and obs.endpoint_id == self._endpoint_id

    def owns_model(self, model_id: str) -> bool:
        """Return whether the bound endpoint belongs to ``model_id``."""
        return model_id == self._model_id

    def canonical_id(self, model_id: str) -> str:
        """Return ``model_id``; a leaf has no route table to resolve aliases in."""
        return model_id

    def serves(self, model_id: str) -> bool:
        """Return whether this leaf can serve ``model_id``."""
        return self.owns_model(model_id)

    def resolve_target(self, target: RoutingTarget, model_id: str) -> str | None:
        """Resolve a target, which here can only be the bound endpoint."""
        return self._endpoint_id if target.endpoint_id == self._endpoint_id else None

    def dispatch_scope(self, model_id: str) -> frozenset[str]:
        """Return the single-endpoint range this leaf may dispatch to."""
        return frozenset({self._endpoint_id})

    def check_instruction(self, instruction: BackendDispatch, model_id: str) -> None:
        """Refuse anything but an exact dispatch of the bound endpoint."""
        if isinstance(instruction, ExecuteEndpoint):
            bound = instruction.binding.endpoint_id
            if bound != self._endpoint_id:
                raise DispatchMismatchError(
                    f"{type(self).__name__} {self._name!r} is bound to {self._endpoint_id!r} "
                    f"and was asked to execute {bound!r}"
                )
            return
        raise DispatchMismatchError(
            f"{type(self).__name__} {self._name!r} executes one endpoint and has no "
            f"pool to delegate to, but was handed pool {instruction.pool_id!r}"
        )
