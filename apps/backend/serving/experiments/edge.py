"""The copy point: where an experiment takes its copy of a request.

:func:`capture_for` makes the dependency each covered route declares last,
after ``verify_api_key``, ``enforce_user_concurrency`` and
``release_unstarted_chat_streams``. FastAPI resolves a route's dependencies in
the order they are declared, so when it runs the request has been
authenticated and admitted -- a request refused for its key, its quota or its
concurrency has no primary to compare against, and is never copied -- and
nothing of the request's own handling has run.

It returns at once unless experiments are on, and never raises: the handler
answers a body it cannot read as it always has. Otherwise it hands the
request, as values (:class:`Capture`), to the runner
(:meth:`~serving.experiments.runner.ExperimentRunner.capture`), which samples
it and, when an experiment does, starts its shadow and returns the sample's
mark. The mark goes into the request's context (``req_ctx.EXPERIMENT_FORK``),
where the request logger reads it from every row the request logs.

The dependency yields, in the request's scope, so it resumes once the response
has been sent, or with whatever the handler raised. Either way it tells the
runner the request is over: with how it failed when it raised (some failures
log no row), else to wait a short grace for a row logged as a stream closed.
A route that answers a failure itself instead of raising it, as the Messages
route answers its error answers, says so (:func:`note_error_answer`), and is
told over as one that raised.

A batch item is copied the same way, around its execution
(:func:`batch_copy`, from ``serving.batch.dispatch``).

Never copied: a request pinned to a provider (``X-Route-Pin``), a trusted
probe, and a body that is not a JSON object naming a model. A request naming
an auto model is not copied either: experiments copy routed models.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Depends, Request

from serving.experiments import observe
from serving.servers.auth import verify_api_key
from serving.servers.request_body import refuse_excess_json_values
from serving.servers.surface_http import client_origin
from serving.storage.batch_store import TARGET_CHAT, TARGET_RESPONSES
from serving.storage.experiment_store import ArmOutcome
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger
from serving.utils.synthetic_probe import is_trusted_probe_headers

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping

    from serving.experiments.context import ExperimentFork
    from serving.experiments.runner import ExperimentRunner
    from serving.surfaces.context import BatchAttribution, ClientOrigin

logger = get_logger(__name__)

#: The attribute naming the surface a copy point serves, for the route registry's test.
SURFACE_ATTRIBUTE = "experiment_surface"

#: The batch targets an experiment copies, and the API each is.
BATCH_SURFACES = {TARGET_CHAT: "chat", TARGET_RESPONSES: "responses"}
#: Where a route leaves the error it answered for its copy point (:func:`note_error_answer`).
_ERROR_ANSWER_STATE = "experiment_error_answer"


@dataclass(frozen=True, slots=True, kw_only=True)
class Capture:
    """One request at the copy point, as values the runner samples it by."""

    #: The API it came in through (``serving.config.experiments.SURFACES``).
    surface: str
    #: Its decoded body, read and never changed.
    body: Mapping[str, Any]
    #: Its body as sent, which its shadow parses again for itself.
    raw_body: bytes
    #: Whether it came in through ``/v1/completions``.
    legacy_prompt: bool = False
    origin: ClientOrigin
    #: The authenticated caller.
    user_ctx: Mapping[str, Any]
    #: The batch attempt it is, for a batch item.
    batch: BatchAttribution | None = None


def _runner(services: Any) -> ExperimentRunner | None:
    runner = getattr(services, "experiment_runner", None)
    return runner if runner is not None and runner.watching() else None


def capture_for(surface: str, *, legacy_prompt: bool = False) -> Callable[..., AsyncIterator[None]]:
    """The copy point of a route serving *surface*, to declare last among its dependencies.

    Declare it with ``scope="request"``, after the route's concurrency
    dependency, as ``_experiment=Depends(capture_for("chat"), scope="request")``.

    Args:
        surface: The API the route serves: ``chat``, ``completions``,
            ``responses`` or ``messages``.
        legacy_prompt: Whether the route serves its body's ``prompt`` as one
            user message (``/v1/completions``).
    """

    async def experiment_capture(
        request: Request,
        user_ctx: dict = Depends(verify_api_key),
    ) -> AsyncIterator[None]:
        started = time.monotonic()
        runner = _runner(getattr(request.app.state, "services", None))
        fork = None
        if runner is not None:
            fork = await _take(runner, request, user_ctx, surface, legacy_prompt)
        if fork is None:
            yield
            return
        assert runner is not None
        try:
            yield
        except Exception as exc:
            runner.primary_ended(fork, arm=_failed(exc, started))
            raise
        except BaseException:
            runner.primary_ended(fork)
            raise
        answered = getattr(request.state, _ERROR_ANSWER_STATE, None)
        runner.primary_ended(fork, arm=None if answered is None else _answered(answered, started))

    experiment_capture.__name__ = f"experiment_capture_{surface}"
    setattr(experiment_capture, SURFACE_ATTRIBUTE, surface)
    return experiment_capture


async def _take(
    runner: ExperimentRunner,
    request: Request,
    user_ctx: Mapping[str, Any],
    surface: str,
    legacy_prompt: bool,
) -> ExperimentFork | None:
    """Hand *request* to *runner*; its sample's mark, or None. Never raises."""
    try:
        headers = request.headers
        if headers.get("x-route-pin") is not None or is_trusted_probe_headers(headers, user_ctx):
            return None
        # Both are cached on the request: the concurrency dependency read the
        # body before admitting it, and the handler reads it again after this.
        # A body with too many values is not decoded here; the handler
        # refuses it.
        await refuse_excess_json_values(request)
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            return None
        raw_body = await request.body()
        fork = await runner.capture(
            Capture(
                surface=surface,
                body=body,
                raw_body=raw_body,
                legacy_prompt=legacy_prompt,
                origin=client_origin(request, authorization=headers.get("authorization")),
                user_ctx=user_ctx,
            )
        )
    except Exception:
        logger.debug("Experiment copy skipped for %s", request.url.path, exc_info=True)
        return None
    if fork is not None:
        req_ctx.update({req_ctx.EXPERIMENT_FORK: fork})
    return fork


@contextlib.asynccontextmanager
async def batch_copy(
    services: Any,
    *,
    target: str,
    body: Mapping[str, Any],
    raw_body: Callable[[], bytes],
    origin: ClientOrigin,
    user_ctx: Mapping[str, Any],
    batch: BatchAttribution,
    timed_out: Callable[[], bool],
) -> AsyncIterator[None]:
    """Copy one batch item around its execution, as :func:`capture_for` copies a request.

    Entered in the item's own request scope, after its caller's role is
    published. An item the batch worker abandons at its deadline logs no row,
    so its end is told with how it ended.

    Args:
        services: The application's services.
        target: The item's batch target; only ``chat`` and ``responses`` are copied.
        body: The item's request body, as its execution receives it.
        raw_body: Its body as JSON bytes, made only when it is sampled.
        origin: The item's origin.
        user_ctx: The item's owner, as it runs.
        batch: The item's attempt.
        timed_out: Whether the item's own deadline has fired.
    """
    surface = BATCH_SURFACES.get(target)
    runner = _runner(services) if surface is not None else None
    fork = None
    started = time.monotonic()
    if runner is not None and surface is not None and isinstance(body.get("model"), str):
        try:
            fork = await runner.capture(
                Capture(
                    surface=surface,
                    body=body,
                    raw_body=raw_body(),
                    origin=origin,
                    user_ctx=user_ctx,
                    batch=batch,
                )
            )
        except Exception:
            logger.debug("Experiment copy skipped for batch %s", batch.batch_id, exc_info=True)
            fork = None
        if fork is not None:
            req_ctx.update({req_ctx.EXPERIMENT_FORK: fork})
    if fork is None:
        yield
        return
    assert runner is not None
    try:
        yield
    except Exception as exc:
        runner.primary_ended(fork, arm=_failed(exc, started))
        raise
    except BaseException:
        fired = False
        with contextlib.suppress(Exception):
            fired = bool(timed_out())
        runner.primary_ended(fork, arm=_cancelled(started, timed_out=fired))
        raise
    runner.primary_ended(fork)


def note_error_answer(request: Request, *, status: int, error: str) -> None:
    """Tell *request*'s copy point it was answered with the error *status*, which nothing raised.

    For a route that answers a refusal or a failure itself: some of them log
    no row, and the copy point takes this as the user's arm of a sample whose
    request logged none, as it takes what a handler raised (:func:`capture_for`).
    Costs one attribute on the request, whether or not it was copied.

    Args:
        request: The request answered.
        status: The status it was answered with.
        error: The error it was answered with, as the client read it.
    """
    setattr(request.state, _ERROR_ANSWER_STATE, (status, error))


def _answered(answered: tuple[int, str], started: float) -> ArmOutcome:
    """The user's arm of a request its route answered with an error (:func:`note_error_answer`)."""
    status, error = answered
    return ArmOutcome(status_code=status, error=error, latency_ms=_since(started))


def _failed(exc: BaseException, started: float) -> ArmOutcome:
    """The user's arm of a request that raised *exc*, taken when it logged no row first."""
    return observe.raised_arm(exc, latency_ms=_since(started))


def _cancelled(started: float, *, timed_out: bool) -> ArmOutcome:
    """The user's arm of a batch item the worker abandoned, which logs no row."""
    return observe.cancelled_arm(timed_out=timed_out, latency_ms=_since(started))


def _since(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))
