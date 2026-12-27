"""Replaying a sampled request in shadow mode: the gateway's own execution, writing nothing.

A shadow is a sampled request run a second time, with its experiment's variant
applied: a prompt variant's change is made to the shadow's own parse of the
body (:mod:`serving.experiments.prompts`), and the variant's target serves it.
:func:`replay` runs it through the execution of the API it came in
through -- ``execute_chat`` for chat and ``/completion``,
``execute_responses`` for Responses, ``execute_messages`` for Messages -- in
process and with no HTTP request, as the batch worker runs an item: under an
:class:`~serving.surfaces.context.ExecutionContext` built from what the copy
point captured (:class:`ShadowRequest`). The runner calls it in the shadow's
own task and context (:mod:`serving.experiments.context`), with the
experiment's timeout.

The execution is handed services built for the one shadow from the live ones
(:func:`shadow_services`): the same classes, every read passed through, every
write kept or dropped.

======================  ========================================================
Service                 The shadow's
======================  ========================================================
router                  :class:`RouterView`: the route table, and nothing else
model router registry   :class:`ShadowRegistry`: the variant's dispatch, for
                        every model (``serving.experiments.variants``)
Messages dispatch       the variant's ``MessagesTarget``: the route, health,
                        prefill and admission terms a Messages request is
                        served with (``MessagesServices.dispatch``)
visibility, pricing     the live ones, which only read
log store               :class:`ShadowLogStore`: present, so the execution
                        builds its rows; anything asked of it raises
request logger          :class:`CapturingLogger`: keeps the would-be
                        ``api_logs`` row and writes nothing
cost tracker            a ``CostTracker`` with no operational store: it prices
                        the request and records no spend; Messages, which
                        bills on its own, is handed no operational store
app services            :class:`ShadowAppServices`: no auto mode
response store          :class:`ShadowResponseStore`: reads the user's stored
                        conversations and saves nothing; none for a batch item,
                        as its primary has none
======================  ========================================================

The row the execution would have logged is the shadow's outcome: both arms of
a sample are read from rows the same code builds
(:mod:`serving.experiments.observe`). A stream is read to its end the way its
HTTP renderer reads it, then closed. A Messages request answered with an error
instead of an answer raises it, with its status, as the other executions do.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

from serving.config.experiments import SURFACE_MESSAGES
from serving.experiments.prompts import change_prompt
from serving.routing_runtime.checkout import acquire_shadow_target_lease
from serving.servers.routers.anthropic_messages import (
    MessagesConstraints,
    MessagesError,
    MessagesServices,
    MessagesStream,
    execute_messages,
)
from serving.servers.routers.completions import (
    ChatOptions,
    ChatServices,
    ChatStream,
    execute_chat,
)
from serving.servers.routers.completions_cost import CostTracker
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.servers.routers.responses import (
    ResponsesServices,
    ResponsesStream,
    execute_responses,
)
from serving.surfaces.context import UNTRACKED, ExecutionContext, read_only

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from serving.config.experiments import PromptVariant
    from serving.surfaces.context import BatchAttribution, ClientOrigin, ShadowRun

#: The API whose execution a ``responses`` sample replays through.
SURFACE_RESPONSES = "responses"


@dataclass(frozen=True, slots=True, kw_only=True)
class ShadowRequest:
    """One sampled request, as the copy point captured it for its shadow."""

    #: The API it came in through: ``chat``, ``completions``, ``responses`` or ``messages``.
    surface: str
    #: The body as the client sent it, parsed again for the shadow, so nothing
    #: the user's handler changes in its own copy reaches the shadow.
    body: bytes
    #: Where it came from, as values: the readable headers without a route pin
    #: or probe marker, and the client address already resolved.
    origin: ClientOrigin
    #: The caller the shadow runs as (``serving.experiments.context.shadow_caller``).
    user_ctx: Mapping[str, Any]
    #: The batch attempt it copies, for a batch item.
    batch: BatchAttribution | None = None
    shadow: ShadowRun
    #: The prompt variant whose change the shadow's body takes before it runs,
    #: when the experiment's variant is one; the copy point checked that the
    #: request has a place for it.
    prompt: PromptVariant | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveServices:
    """The live services a shadow reads, from which its own are built."""

    #: The shared router, whose route table a shadow reads.
    router: Any
    visibility: Any
    pricing_lookup: Any
    #: Read for forced streaming only (``ChatOptions.online``).
    runtime_settings: Any
    #: Where the user's Responses conversations are kept; None when nowhere.
    response_store: Any
    #: Live routing table for leasing source and target bundles during shadows.
    live_routing_table: Any = None


class RouterView:
    """The live router as a shadow's execution reads it: its route table, nothing else.

    The chat execution reads the route of the model asked for, and a batch
    item's batch routes; anything else raises, so a new use of the router on
    that path fails a shadow instead of reaching the user's routers.
    """

    __slots__ = ("_router",)

    _READS = frozenset({"routes", "batch_route_resolver"})

    def __init__(self, router: Any) -> None:
        """Read *router*'s route table."""
        self._router = router

    def __getattr__(self, name: str) -> Any:
        if name in RouterView._READS:
            return getattr(self._router, name)
        raise AttributeError(f"a shadow does not use the router's {name!r}")


class ShadowRegistry:
    """The model router registry of one shadow: its variant's dispatch, for every model."""

    __slots__ = ("_dispatch",)

    def __init__(self, dispatch: Any) -> None:
        """Answer every model with *dispatch*."""
        self._dispatch = dispatch

    def get_router(self, model_id: str) -> Any:
        """The shadow's dispatch, whichever model the execution asks about."""
        return self._dispatch


class ShadowLogStore:
    """Where the request log store stands for a shadow: present, and never used.

    The execution builds a row only when it has a log store; the row goes to
    the shadow's :class:`CapturingLogger`, never here.
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"a shadow never uses the request log store ({name!r})")


SHADOW_LOG_STORE = ShadowLogStore()


@dataclass(frozen=True, slots=True)
class ShadowAppServices:
    """The application services a shadow's execution reads: no auto mode.

    A request naming an auto model is never sampled (an experiment copies a
    routed model's requests), so nothing here selects a model. Carries the live
    router and routing table when present so shadow replays still check out
    published bundles instead of bypassing ``LiveRoutingTable``.
    """

    auto_mode: None = None
    router: Any = None
    live_routing_table: Any = None


SHADOW_APP_SERVICES = ShadowAppServices()


class ShadowResponseStore:
    """The Responses store as a shadow uses it: the user's conversations read, nothing saved.

    A shadow reads the history a ``previous_response_id`` names as the user's
    request does, under the same owner; whether a turn would be stored
    (``persist_enabled``) is the live store's answer, so the shadow's answer
    says what the user's says.
    """

    __slots__ = ("_live",)

    def __init__(self, live: Any) -> None:
        """Read from *live*."""
        self._live = live

    @property
    def persist_enabled(self) -> bool:
        """Whether the live store saves turns."""
        return bool(getattr(self._live, "persist_enabled", True))

    async def get_conversation(self, response_id: str, *, user_id: str) -> Any:
        """The stored conversation *response_id* ends, if *user_id* owns it."""
        return await self._live.get_conversation(response_id, user_id=user_id)

    async def save(self, **_fields: Any) -> None:
        """Save nothing: a shadow's turn is never a turn of the user's conversation."""


class CapturingLogger(CompletionsLogger):
    """The request logger of one shadow: keeps the row its execution would log.

    The first row is the shadow's, as the first row of a request is its
    primary's (``PairRegistry.add_primary``); a later one, which an
    observation that failed after the row would log, is only counted. Routing
    observations go to the dispatch the execution was handed.
    """

    def __init__(self) -> None:
        """Keep rows, write none."""
        super().__init__(log_store=None)
        self.row: dict[str, Any] | None = None
        self.extra_rows = 0

    def schedule_log(self, request_id: str, log_data: dict[str, Any]) -> None:
        """Keep the first row, a copy of it; count the rest."""
        if self.row is None:
            self.row = dict(log_data)
        else:
            self.extra_rows += 1


@dataclass(frozen=True, slots=True)
class ShadowServices:
    """The services one shadow runs with, and the row it leaves in its logger.

    A Messages shadow has ``messages`` and no ``chat``; any other has ``chat``
    and no ``messages``.
    """

    chat: ChatServices | None
    response_store: ShadowResponseStore | None
    runtime_settings: Any
    logger: CapturingLogger
    messages: MessagesServices | None = None


def shadow_services(
    live: LiveServices, dispatch: Any, *, batch: bool, surface: str = "chat"
) -> ShadowServices:
    """The services of one shadow, sending what it sends to *dispatch*.

    Args:
        live: The live services it reads.
        dispatch: Where its execution sends the request: for a Messages
            shadow, the variant's ``MessagesTarget``; for any other, the router
            its execution calls for every model, the variant's
            ``EngineDispatch`` (``serving.experiments.variants``).
        batch: Whether it copies a batch item, whose primary has no response store.
        surface: The API the request came in through.
    """
    logger = CapturingLogger()
    app_services = (
        SHADOW_APP_SERVICES
        if live.live_routing_table is None
        else ShadowAppServices(
            router=live.router,
            live_routing_table=live.live_routing_table,
        )
    )
    if surface == SURFACE_MESSAGES:
        return ShadowServices(
            chat=None,
            response_store=None,
            runtime_settings=live.runtime_settings,
            logger=logger,
            messages=MessagesServices(
                router=RouterView(live.router),
                log_store=SHADOW_LOG_STORE,
                # The Messages execution records spend through this store, and
                # only through it: a shadow's would-be cost is read from its row.
                op_store=None,
                visibility=live.visibility,
                completions_logger=logger,
                app_services=app_services,
                dispatch=dispatch,
            ),
        )
    response_store = (
        None if batch or live.response_store is None else ShadowResponseStore(live.response_store)
    )
    return ShadowServices(
        chat=ChatServices(
            router=RouterView(live.router),
            model_router_registry=ShadowRegistry(dispatch),
            visibility=live.visibility,
            log_store=SHADOW_LOG_STORE,
            completions_logger=logger,
            pricing_lookup=live.pricing_lookup,
            cost_tracker=CostTracker(op_store=None, pricing=live.pricing_lookup),
            app_services=app_services,
        ),
        response_store=response_store,
        runtime_settings=live.runtime_settings,
        logger=logger,
    )


async def replay(
    request: ShadowRequest,
    services: ShadowServices,
    *,
    timeout_probe: Callable[[], bool] | None = None,
) -> None:
    """Run *request* through the execution of its API with *services*, reading all of it.

    The body is parsed from the bytes the copy point kept and changed by the
    request's prompt variant, if it has one, before the execution reads it.

    Raises what the execution raises (``HTTPException`` for a request it
    refuses or a failure it answers with a status; the Messages execution's
    error answer is raised as one), and lets a cancellation through; the row
    it logged, if any, is in ``services.logger``.

    Args:
        request: The sampled request.
        services: Its shadow's services (:func:`shadow_services`).
        timeout_probe: Whether the shadow's own deadline has fired, read where
            the execution tells a timeout from a cancellation.
    """
    body = json.loads(request.body)
    if request.prompt is not None:
        body = change_prompt(request.surface, body, request.prompt)
    ctx = ExecutionContext(
        user_ctx=read_only(request.user_ctx),
        origin=request.origin,
        admission=UNTRACKED,
        batch=request.batch,
        timeout_probe=timeout_probe,
        shadow=request.shadow,
    )
    if request.surface == SURFACE_MESSAGES:
        assert services.messages is not None
        dispatch = services.messages.dispatch
        live_table = getattr(services.messages.app_services, "live_routing_table", None)
        acquired_here = False
        if (
            live_table is not None
            and dispatch is not None
            and not getattr(dispatch, "has_bundle_lease", False)
            and hasattr(dispatch, "plan")
            and callable(getattr(dispatch, "bind_bundle_lease", None))
        ):
            plan = dispatch.plan
            target_ok, target_lease = acquire_shadow_target_lease(
                live_table,
                target_model=plan.target_model,
                adapter=plan.route.adapter if plan.route is not None else None,
                router=plan.router,
            )
            if not target_ok:
                raise HTTPException(503, "Shadow target unavailable")
            if target_lease is not None:
                dispatch.bind_bundle_lease(target_lease)
                acquired_here = True
        try:
            answer = await execute_messages(
                body, ctx, services.messages, MessagesConstraints.online()
            )
            if isinstance(answer, MessagesStream):
                await _drain_messages(answer)
            elif isinstance(answer, MessagesError):
                # Its own failure, if the target failed it, is the dispatch's
                # ``target_error``; a model's queue is this answer's.
                raise HTTPException(answer.status, answer.message) from answer.queued
        finally:
            if acquired_here and callable(getattr(dispatch, "release", None)):
                dispatch.release()
        return
    assert services.chat is not None
    dispatch = getattr(services.chat.model_router_registry, "_dispatch", None)
    live_table = getattr(services.chat.app_services, "live_routing_table", None)
    acquired_here = False
    if (
        live_table is not None
        and dispatch is not None
        and not getattr(dispatch, "has_bundle_lease", False)
        and hasattr(dispatch, "plan")
        and callable(getattr(dispatch, "bind_bundle_lease", None))
    ):
        plan = dispatch.plan
        target_ok, target_lease = acquire_shadow_target_lease(
            live_table,
            target_model=plan.target_model,
            adapter=plan.route.adapter if plan.route is not None else None,
            router=plan.router,
        )
        if not target_ok:
            raise HTTPException(503, "Shadow target unavailable")
        if target_lease is not None:
            dispatch.bind_bundle_lease(target_lease)
            acquired_here = True
    try:
        if request.surface == SURFACE_RESPONSES:
            result = await execute_responses(
                body,
                ctx,
                ResponsesServices(chat=services.chat, response_store=services.response_store),
            )
            if isinstance(result, ResponsesStream):
                await _drain_responses(result)
            return
        options = (
            ChatOptions.batch()
            if request.batch is not None
            else ChatOptions.online(services.runtime_settings)
        )
        outcome = await execute_chat(body, ctx, services.chat, options)
        if isinstance(outcome, ChatStream):
            await _drain_chat(outcome)
    finally:
        if acquired_here and callable(getattr(dispatch, "release", None)):
            dispatch.release()


async def _drain_chat(stream: ChatStream) -> None:
    """Read a chat stream as the chat route renders it, then close it."""
    try:
        if stream.buffered:
            items = stream.session_stream()
            try:
                async for _ in items:
                    pass
            finally:
                await _aclose(items)
        else:
            await stream.prime()
            async for _ in stream.chunks():
                pass
    finally:
        await stream.aclose()


async def _drain_responses(result: ResponsesStream) -> None:
    """Read a Responses stream as its route renders it, then close it."""
    try:
        if result.chat_stream is not None:
            await result.chat_stream.prime()
        async for _ in result.events:
            pass
    finally:
        await _aclose(result.events)
        if result.chat_stream is not None:
            await result.chat_stream.aclose()


async def _drain_messages(stream: MessagesStream) -> None:
    """Read a Messages stream as its route renders it, then close it."""
    try:
        async for _ in stream.frames:
            pass
    finally:
        await stream.aclose()


async def _aclose(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(Exception):
            await aclose()
