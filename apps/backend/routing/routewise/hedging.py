"""Runtime hedge dispatch support for latency-aware routing."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from routing.endpoint_health import EndpointHealthRegistry

from llm_routewise.core import CheckpointBackupDispatch, CheckpointBackupSelector

from routing.endpoints import endpoint_id_for_adapter
from routing.observability import TaskTracker, noop_task_tracker
from routing.routers import drop_tracebacks
from routing.streaming import (
    PRE_CONTENT_BUFFER_MAX_BYTES,
    chunk_buffer_size,
    has_non_empty_content,
)
from routing.telemetry import failed_attempt, routing_chunk
from serving.adapters import attempt_context, dispatch_watch
from serving.adapters.base import BaseAdapter
from serving.utils.logging import get_logger

logger = get_logger(__name__)

_STREAM_RACE_BUFFER_MAX_BYTES = PRE_CONTENT_BUFFER_MAX_BYTES
_STREAM_RACE_DEADLINE_SECONDS = 60.0


class HedgeBackupUnavailable(RuntimeError):
    """Raised when a planned backup cannot reserve state at dispatch time."""


class HedgeStreamRaceTimeout(TimeoutError):
    """Raised when no stream produces race-winning output before the deadline."""


# ---------------------------------------------------------------------------
# HedgedAdapter
# ---------------------------------------------------------------------------


class HedgedAdapter(BaseAdapter):
    """Composite adapter that races a primary against a delayed backup.

    RouteWiseRouter sees HedgedAdapter as a single opaque BaseAdapter. Internally
    it launches the primary immediately and evaluates checkpoint backup
    selectors until one returns a concrete backup dispatch. The first provider
    to produce a result wins; the loser is cancelled.

    Per-provider outcomes are recorded directly in the ``event_sink`` endpoint
    health registry so circuit breakers see individual provider results. A leg
    refused before anything was sent is recorded like any other: the registry
    charges no endpoint for it, and logs it under the name alerts count.

    Attributes:
        primary: The primary adapter (launched immediately).
        backup: Optional fixed backup adapter for legacy/direct callers.
        hedge_threshold_sec: Delay for a fixed backup adapter.
        stream_race_deadline_sec: Maximum time to wait for race-winning output.
        backup_release: Optional reservation release for fixed backup callers.
        primary_release_handoff: Optional hand-off of the primary's reservation
            (``ProviderReservation.hand_off``). When the primary's leg ends while
            the request carries on -- it failed, or it lost the race and its
            stream has closed -- the adapter takes the release over and frees
            the primary's capacity then, instead of leaving it held until the
            backup's whole response is done.
        backup_after_primary_failure: Optional predicate deciding whether a
            primary failure sends the request to a backup straight away. None
            keeps the legacy rule: always. When it says no and no backup has
            been sent yet, none is: a refusal that describes the request would
            only be repeated, and paid for, on the backup.
        event_sink: Registry that owns per-endpoint health and circuit state.
    """

    # The registry receives every leg's outcome (including the winner's
    # success) under its endpoint_id. RouteWiseRouter checks this marker to skip its
    # own post-execution success recording, which would otherwise double-count
    # the winning endpoint (inflated EWMA, double breaker reset).
    reports_leg_outcomes = True

    def __init__(
        self,
        primary: BaseAdapter,
        backup: BaseAdapter | None = None,
        hedge_threshold_sec: float | None = None,
        event_sink: EndpointHealthRegistry | None = None,
        backup_start_hook: Callable[[], bool] | None = None,
        backup_release: Callable[[], None] | None = None,
        checkpoint_backup_selector: CheckpointBackupSelector[BaseAdapter] | None = None,
        hedge_checkpoints_sec: Sequence[float] = (),
        stream_race_deadline_sec: float | None = _STREAM_RACE_DEADLINE_SECONDS,
        primary_release_handoff: Callable[[], Callable[[], None]] | None = None,
        backup_after_primary_failure: Callable[[BaseException], bool] | None = None,
        fork_bundle_lease: Callable[[], Any] | None = None,
        task_tracker: TaskTracker = noop_task_tracker,
        caller_id: str | None = None,
        caller_label: str | None = None,
    ) -> None:
        if event_sink is None:
            raise TypeError("event_sink is required")
        if checkpoint_backup_selector is None:
            if backup is None:
                raise TypeError(
                    "backup is required when checkpoint_backup_selector is not provided"
                )
            if hedge_threshold_sec is None:
                raise TypeError(
                    "hedge_threshold_sec is required when checkpoint_backup_selector "
                    "is not provided"
                )

        super().__init__(primary.config)  # RouteWise execution reads this config.
        self.primary = primary
        self.backup = backup
        self.hedge_threshold_sec = (
            float(hedge_threshold_sec)
            if hedge_threshold_sec is not None
            else _first_checkpoint(hedge_checkpoints_sec)
        )
        self.event_sink = event_sink
        self.backup_start_hook = backup_start_hook
        self.backup_release = backup_release
        self.primary_release_handoff = primary_release_handoff
        self.backup_after_primary_failure = backup_after_primary_failure
        self._fork_bundle_lease = fork_bundle_lease
        self._task_tracker = task_tracker
        self._caller_id = caller_id
        self._caller_label = caller_label
        self._primary_released = False
        self._stream_primary_cleanup_task: asyncio.Task[None] | None = None
        self.checkpoint_backup_selector = checkpoint_backup_selector
        self.hedge_checkpoints_sec = _normalize_checkpoints(
            hedge_checkpoints_sec
            if checkpoint_backup_selector is not None
            else (self.hedge_threshold_sec,)
        )
        self.hedge_triggered = False
        self.backup_won = False
        self.hedge_delay_sec: float | None = None
        self.hedge_success_probability: float | None = None
        self.failed_attempts: list[dict[str, Any]] = []
        # Each failed leg's endpoint and exception, in order: what
        # ``failed_attempts`` records, with the exception kept for the caller's
        # retry rules (``routing.routers.request_refusals_end_fallback``). The
        # caller takes the list over: an exception's traceback holds this
        # adapter, and the two would keep the request until a full garbage
        # collection.
        self.leg_failures: list[tuple[str, BaseException]] = []
        self.leg_first_content_ttft_ms: dict[str, float] = {}
        # Event-loop time the leg that won the stream race was started.
        self._winner_started_at: float | None = None
        self._stream_backup_dispatch: CheckpointBackupDispatch[BaseAdapter] | None = None
        self._stream_backup_gen: AsyncGenerator[str, None] | None = None
        self._stream_backup_released = False
        self._stream_backup_cleanup_task: asyncio.Task[None] | None = None
        self._stream_backup_cleanup_owns_generator = False
        # Each stream leg's attempt, as the request's dispatch record tells
        # them apart (``dispatch_watch.attempt``): a leg is read one step at a
        # time, each step in a task of its own, and its winner then in the
        # caller's task, so the task alone would split one leg's reports. New
        # for every stream, so a stream run again never reports as an ended leg.
        self._primary_leg = dispatch_watch.Attempt("hedge-primary")
        self._backup_leg = dispatch_watch.Attempt("hedge-backup")
        self._winner_leg: dispatch_watch.Attempt | None = None
        self.stream_race_deadline_sec = (
            None if stream_race_deadline_sec is None else max(0.0, float(stream_race_deadline_sec))
        )

    def winner_first_content_ms(self) -> float | None:
        """Return the stream race winner's time to first content, from its own start.

        The primary is timed from when it was dispatched and a backup from when
        it was started, so a winning backup is not charged the hedge delay it
        did not exist for. None before a stream race has a winner.
        """
        recorded = self.leg_first_content_ttft_ms.get(_endpoint_id_from_adapter(self))
        if recorded is not None:
            return recorded
        started = self._winner_started_at
        if started is None:
            return None
        return max(0.0, (asyncio.get_running_loop().time() - started) * 1000.0)

    def _start_backup_at(
        self,
        elapsed_sec: float,
    ) -> CheckpointBackupDispatch[BaseAdapter] | None:
        checkpoint_ts = time.time()
        if self.checkpoint_backup_selector is not None:
            try:
                dispatch = self.checkpoint_backup_selector(
                    float(elapsed_sec),
                    checkpoint_ts,
                )
            except Exception:
                logger.warning("checkpoint backup selector raised", exc_info=True)
                return None
        else:
            if self.backup is None:
                return None
            if self.backup_start_hook is not None and not self.backup_start_hook():
                return None
            dispatch = CheckpointBackupDispatch(
                backup=self.backup,
                elapsed_sec=float(elapsed_sec),
                release=self.backup_release,
            )

        if dispatch is None:
            return None
        self.backup = dispatch.backup
        self.hedge_triggered = True
        self.hedge_delay_sec = dispatch.elapsed_sec
        self.hedge_success_probability = dispatch.success_probability
        return dispatch

    def _record_leg_failure(
        self,
        adapter: BaseAdapter | None,
        endpoint_id: str,
        exc: BaseException,
    ) -> None:
        self.failed_attempts.append(failed_attempt(adapter, exc))
        self.leg_failures.append((endpoint_id, exc))

    def _backs_up_failure(self, exc: BaseException) -> bool:
        """Return whether a primary failure sends the request to a backup now."""
        predicate = self.backup_after_primary_failure
        return predicate is None or bool(predicate(exc))

    def _take_primary_release(self) -> Callable[[], None] | None:
        """Take the primary's release over from the decision, at most once.

        From here on the decision's own release no longer frees the primary,
        so a caller that leaves cannot free it while its stream is still open.
        """
        handoff = self.primary_release_handoff
        if handoff is None or self._primary_released:
            return None
        self._primary_released = True
        return handoff()

    def _release_primary(self) -> None:
        """Free the primary's capacity now that its leg is over, once."""
        release = self._take_primary_release()
        if release is not None:
            release()

    async def _close_generator(self, gen: AsyncGenerator[Any, None]) -> None:
        if self._task_tracker is noop_task_tracker:
            await _safe_aclose(gen)
        else:
            await _safe_aclose(gen, task_tracker=self._task_tracker)

    def _schedule_stream_primary_cleanup(
        self,
        primary_gen: AsyncGenerator[str, None],
        primary_next_task: asyncio.Task[Any] | None,
    ) -> None:
        """Close a primary that lost the stream race, then free its capacity.

        Off the winner's path, as a losing backup's cleanup is, so the winning
        stream's first output is not held up by a slow provider close. The task
        owns the primary's generator from here on, and the primary's capacity
        stays held until the generator has actually stopped.
        """
        release = self._take_primary_release()
        if release is None:
            # Nothing to free early: the generator is closed with the rest
            # when the stream ends, and the router releases the primary then.
            _cancel_task(primary_next_task)
            return

        bundle_lease = self._fork_bundle_lease() if callable(self._fork_bundle_lease) else None
        cleaned_up = False
        started = False
        next_cancelled = False

        def _cancel_primary_next_once() -> None:
            nonlocal next_cancelled
            if not next_cancelled:
                next_cancelled = True
                _cancel_task(primary_next_task)

        def _release_primary_once() -> None:
            nonlocal cleaned_up
            if cleaned_up:
                return
            cleaned_up = True
            try:
                release()
            finally:
                if bundle_lease is not None:
                    bundle_lease.release()

        async def _run_primary_cleanup_body() -> None:
            try:
                with attempt_context.push_bundle_lease(bundle_lease):
                    _cancel_primary_next_once()
                    await _safe_await_task(primary_next_task)
                    if primary_next_task is not None and not primary_next_task.done():
                        _cancel_task(primary_next_task)
                    await self._close_generator(primary_gen)
            finally:
                _release_primary_once()

        async def _close_then_release() -> None:
            nonlocal started
            started = True
            await _run_primary_cleanup_body()

        try:
            task = asyncio.create_task(_close_then_release())
        except BaseException:
            _release_primary_once()
            raise
        if bundle_lease is not None:
            bind_task = getattr(bundle_lease, "bind_task", None)
            if callable(bind_task):
                bind_task(task, replace=True)
        self._task_tracker(task, name="hedge_cleanup")
        self._stream_primary_cleanup_task = task

        def _on_primary_cleanup_done(done_task: asyncio.Task[Any]) -> None:
            _consume_task_result(done_task)
            if started or cleaned_up:
                return
            # Cancelled before its first coroutine step while the parent stream
            # already delegated generator ownership here: spawn one fallback
            # cleanup task so capacity and bundle lease stay held while
            # primary_next_task / primary_gen actually close.
            _cancel_primary_next_once()
            try:
                loop = done_task.get_loop()
                if loop.is_closed():
                    raise RuntimeError("Event loop is closed")
                fallback = loop.create_task(_run_primary_cleanup_body())
            except BaseException:
                _release_primary_once()
                return
            if bundle_lease is not None:
                bind_task = getattr(bundle_lease, "bind_task", None)
                if callable(bind_task):
                    bind_task(fallback, replace=True)
            self._task_tracker(fallback, name="hedge_cleanup")
            self._stream_primary_cleanup_task = fallback

            def _on_primary_fallback_done(fb_task: asyncio.Task[Any]) -> None:
                if not cleaned_up:
                    _release_primary_once()
                _consume_task_result(fb_task)

            fallback.add_done_callback(_on_primary_fallback_done)

        task.add_done_callback(_on_primary_cleanup_done)

    def _finish_backup(
        self,
        dispatch: CheckpointBackupDispatch[BaseAdapter] | None,
    ) -> None:
        if dispatch is not None and dispatch.release is not None:
            dispatch.release()

    async def _finish_stream_backup(
        self,
        *,
        next_task: asyncio.Task[Any] | None = None,
        close_generator: bool = False,
        captured_dispatch: CheckpointBackupDispatch[BaseAdapter] | None = None,
        captured_generator: AsyncGenerator[str, None] | None = None,
        cancel_next: bool = True,
    ) -> None:
        """Release a stream backup's capacity once its generator/task stops."""
        dispatch = captured_dispatch or self._stream_backup_dispatch
        if dispatch is None or self._stream_backup_released:
            return
        cleanup_task = self._stream_backup_cleanup_task
        if cleanup_task is not None and cleanup_task is not asyncio.current_task():
            # A winning stream hands loser cleanup to an independent task so
            # its first output is not delayed by a slow provider close. That
            # task owns both the generator and the reservation from here on.
            return
        # Provider capacity remains held until the generator/task has
        # actually stopped.
        gen_to_close = captured_generator or self._stream_backup_gen
        try:
            if cancel_next:
                _cancel_task(next_task)
            await _safe_await_task(next_task)
            if next_task is not None and not next_task.done():
                _cancel_task(next_task)
            if close_generator and gen_to_close is not None:
                await self._close_generator(gen_to_close)
        finally:
            self._stream_backup_released = True
            self._finish_backup(dispatch)

    def _schedule_stream_backup_cleanup(
        self,
        *,
        next_task: asyncio.Task[Any] | None = None,
        close_generator: bool = False,
    ) -> None:
        """Finish a losing backup without delaying the winning stream."""
        if (
            self._stream_backup_dispatch is None
            or self._stream_backup_released
            or self._stream_backup_cleanup_task is not None
        ):
            return
        self._stream_backup_cleanup_owns_generator = close_generator
        captured_dispatch = self._stream_backup_dispatch
        captured_generator = self._stream_backup_gen
        bundle_lease = self._fork_bundle_lease() if callable(self._fork_bundle_lease) else None
        cleaned_up = False
        started = False
        next_cancelled = False

        def _cancel_backup_next_once() -> None:
            nonlocal next_cancelled
            if not next_cancelled:
                next_cancelled = True
                _cancel_task(next_task)

        def _release_backup_once() -> None:
            nonlocal cleaned_up
            if cleaned_up:
                return
            cleaned_up = True
            try:
                if not self._stream_backup_released:
                    self._stream_backup_released = True
                    self._finish_backup(captured_dispatch)
            finally:
                if bundle_lease is not None:
                    bundle_lease.release()

        async def _run_backup_cleanup_body() -> None:
            try:
                with attempt_context.push_bundle_lease(bundle_lease):
                    _cancel_backup_next_once()
                    await self._finish_stream_backup(
                        next_task=next_task,
                        close_generator=close_generator,
                        captured_dispatch=captured_dispatch,
                        captured_generator=captured_generator,
                        cancel_next=False,
                    )
            finally:
                _release_backup_once()

        async def _drain_backup_then_release_lease() -> None:
            nonlocal started
            started = True
            await _run_backup_cleanup_body()

        try:
            task = asyncio.create_task(_drain_backup_then_release_lease())
        except BaseException:
            _release_backup_once()
            raise
        if bundle_lease is not None:
            bind_task = getattr(bundle_lease, "bind_task", None)
            if callable(bind_task):
                bind_task(task, replace=True)
        self._task_tracker(task, name="hedge_cleanup")
        self._stream_backup_cleanup_task = task

        def _on_backup_cleanup_done(done_task: asyncio.Task[Any]) -> None:
            _consume_task_result(done_task)
            if started or cleaned_up:
                return
            # Cancelled before its first coroutine step while the parent stream
            # delegated backup generator ownership here: spawn one fallback
            # cleanup task so capacity and bundle lease stay held while
            # next_task / captured_generator actually close.
            _cancel_backup_next_once()
            try:
                loop = done_task.get_loop()
                if loop.is_closed():
                    raise RuntimeError("Event loop is closed")
                fallback = loop.create_task(_run_backup_cleanup_body())
            except BaseException:
                _release_backup_once()
                return
            if bundle_lease is not None:
                bind_task = getattr(bundle_lease, "bind_task", None)
                if callable(bind_task):
                    bind_task(fallback, replace=True)
            self._task_tracker(fallback, name="hedge_cleanup")
            self._stream_backup_cleanup_task = fallback

            def _on_backup_fallback_done(fb_task: asyncio.Task[Any]) -> None:
                if not cleaned_up:
                    _release_backup_once()
                _consume_task_result(fb_task)

            fallback.add_done_callback(_on_backup_fallback_done)

        task.add_done_callback(_on_backup_cleanup_done)

    def _record_sink_success(self, endpoint_id: str) -> None:
        if self._caller_id is not None:
            self.event_sink.record_success(endpoint_id, caller_id=self._caller_id)
        else:
            self.event_sink.record_success(endpoint_id)

    def _record_sink_failure(
        self,
        endpoint_id: str,
        *,
        reason: str,
        exc: BaseException,
    ) -> None:
        if self._caller_id is not None or self._caller_label is not None:
            self.event_sink.record_failure(
                endpoint_id,
                reason=reason,
                exc=exc,
                caller_id=self._caller_id,
                caller_label=self._caller_label,
            )
        else:
            self.event_sink.record_failure(endpoint_id, reason=reason, exc=exc)

    # ---------------------------------------------------------------
    # Non-streaming race
    # ---------------------------------------------------------------

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> dict[str, Any]:
        """Race primary against delayed backup for non-streaming completion.

        When backup wins, ``self.config`` is swapped to the backup adapter's
        config so that RouteWise execution reads the real winner's provider/endpoint_id
        for ``_routing`` metadata.
        """
        primary_endpoint = _endpoint_id_from_adapter(self.primary)

        # Tracks whether the backup task has progressed past its initial
        # sleep(h*) delay.  When primary fails, we only cancel+relaunch the
        # backup if it is still sleeping; if the real request is already
        # in-flight, cancelling it would waste an otherwise-useful attempt.
        backup_past_sleep = False

        async def _run_primary() -> dict[str, Any]:
            return await self.primary.chat_completion(messages, **params)

        async def _run_backup_delayed() -> dict[str, Any]:
            nonlocal backup_past_sleep
            loop = asyncio.get_running_loop()
            schedule_start = loop.time()
            for checkpoint_sec in self.hedge_checkpoints_sec:
                wait_remaining = schedule_start + checkpoint_sec - loop.time()
                if wait_remaining > 0.0:
                    await asyncio.sleep(wait_remaining)
                dispatch = self._start_backup_at(checkpoint_sec)
                if dispatch is None:
                    continue
                backup_past_sleep = True
                try:
                    return await dispatch.backup.chat_completion(messages, **params)
                finally:
                    self._finish_backup(dispatch)
            raise HedgeBackupUnavailable("no checkpoint hedge backup selected")

        async def _run_backup_immediate() -> dict[str, Any]:
            nonlocal backup_past_sleep
            elapsed_sec = max(
                0.0,
                asyncio.get_running_loop().time() - schedule_start,
            )
            dispatch = self._start_backup_at(elapsed_sec)
            if dispatch is None:
                raise HedgeBackupUnavailable("no checkpoint hedge backup selected")
            backup_past_sleep = True
            try:
                return await dispatch.backup.chat_completion(messages, **params)
            finally:
                self._finish_backup(dispatch)

        schedule_start = asyncio.get_running_loop().time()
        primary_task = asyncio.ensure_future(_run_primary())
        backup_task = asyncio.ensure_future(_run_backup_delayed())
        pending = {primary_task, backup_task}

        primary_error: BaseException | None = None

        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    exc = task.exception()
                    if exc is not None:
                        if task is primary_task:
                            self._record_sink_failure(
                                primary_endpoint,
                                reason=exc.__class__.__name__,
                                exc=exc,
                            )
                            self._record_leg_failure(self.primary, primary_endpoint, exc)
                            primary_error = exc
                            # The primary's call is over; a backup may still be
                            # serving the request on its own capacity.
                            self._release_primary()
                            # Primary failed.  If the backup is still in its
                            # initial sleep(h*), cancel it and re-launch without
                            # the delay -- unless the failure says a backup
                            # would only repeat it, in which case none is sent
                            # at all.  If the backup is already executing the
                            # real request, let it continue.
                            if not backup_past_sleep:
                                if backup_task in pending:
                                    await _stop_tasks(backup_task)
                                    pending.discard(backup_task)
                                if self._backs_up_failure(exc):
                                    backup_task = asyncio.ensure_future(_run_backup_immediate())
                                    pending.add(backup_task)
                        else:
                            if not isinstance(exc, HedgeBackupUnavailable):
                                backup_endpoint = _endpoint_id_from_adapter(self.backup)
                                self._record_sink_failure(
                                    backup_endpoint,
                                    reason=exc.__class__.__name__,
                                    exc=exc,
                                )
                                self._record_leg_failure(self.backup, backup_endpoint, exc)
                    else:
                        # Winner found -- cancel the loser.
                        winner_result = task.result()
                        if task is primary_task:
                            self._record_sink_success(primary_endpoint)
                            # self.config stays as primary.config (already correct).
                            backup_task.cancel()
                            await _safe_await_task(backup_task)
                        else:
                            self._record_sink_success(_endpoint_id_from_adapter(self.backup))
                            # Swap config so RouteWise attributes to the real winner.
                            assert self.backup is not None
                            self.config = self.backup.config
                            self.backup_won = True
                            primary_task.cancel()
                            await _safe_await_task(primary_task)
                            self._release_primary()
                        return winner_result

            # Both tasks completed with errors.
            assert primary_error is not None
            raise primary_error  # type: ignore[misc]
        except BaseException:
            # Clean up on unexpected exceptions (e.g. CancelledError from caller).
            for t in pending:
                t.cancel()
            for t in pending:
                await _safe_await_task(t)
            raise
        finally:
            # The primary's error, raised here, holds this frame: nothing in it
            # may lead back to that error (see ``leg_failures``).
            primary_error = exc = None
            primary_task = task = done = None

    # ---------------------------------------------------------------
    # Streaming race
    # ---------------------------------------------------------------

    async def stream_chat_completion(
        self,
        messages: list[dict[str, Any]],
        **params: Any,
    ) -> AsyncGenerator[Any, None]:
        """Race primary against delayed backup for streaming completion.

        Algorithm:
        1. Start primary stream immediately.
        2. At checkpoints (or immediately if primary errors), ask for a backup.
        3. Pull chunks from active streams via asyncio tasks wrapping __anext__.
        4. First stream to yield non-empty content wins.
        5. Buffer pre-content chunks (role deltas); yield winner's buffer + rest.
        6. Close loser via aclose().
        7. Primary tiebreaker: if both produce content in same await, primary wins.

        What each leg's adapter reports to the request's dispatch record is
        kept for that leg (``dispatch_watch.attempt``), and the record is told
        which leg is relayed and which ended, so a stream the client cuts off
        is billed for the answer it read, not for the loser's usage.
        """
        primary_provider = self.primary.config.provider
        self._primary_leg = dispatch_watch.Attempt("hedge-primary")
        self._backup_leg = dispatch_watch.Attempt("hedge-backup")
        self._winner_leg = None

        primary_gen: AsyncGenerator[Any, None] | None = None
        winner_gen: AsyncGenerator[Any, None] | None = None
        loser_gen: AsyncGenerator[Any, None] | None = None

        try:
            primary_gen = self.primary.stream_chat_completion(messages, **params)

            winner_buffer: list[Any] = []

            # Phase 1: race for first content chunk.
            winner_gen, loser_gen, winner_buffer = await self._race_streams(
                primary_gen,
                primary_provider,
                messages,
                params,
            )

            # After the race, self.config has been swapped to the winner's
            # config (backup.config if backup won). When backup won, emit a
            # synthetic routing chunk so stream consumers update RoutingInfo
            # and request-context attribution to the winning route.
            if self.backup_won:
                yield routing_chunk(self)

            # Phase 2: yield buffered chunks from winner.
            for chunk in winner_buffer:
                yield chunk

            # Phase 3: yield remaining chunks from winner, each read as the
            # winning leg's step, so what its adapter reports stays the leg's.
            winner_leg = self._winner_leg or self._primary_leg
            while True:
                with dispatch_watch.attempt(winner_leg):
                    try:
                        chunk = await winner_gen.__anext__()
                    except StopAsyncIteration:
                        break
                yield chunk

        finally:
            try:
                # Close every generator we may have opened.
                seen: set[int] = set()
                for gen in (primary_gen, winner_gen, loser_gen, self._stream_backup_gen):
                    if (
                        self._stream_backup_cleanup_owns_generator
                        and gen is self._stream_backup_gen
                    ):
                        continue
                    if self._stream_primary_cleanup_task is not None and gen is primary_gen:
                        continue
                    if gen is not None and id(gen) not in seen:
                        seen.add(id(gen))
                        await self._close_generator(gen)
            finally:
                # A caller cancellation while closing an earlier generator must
                # not strand the backup reservation behind this cleanup loop.
                await self._finish_stream_backup()
                self._stream_backup_dispatch = None
                self._stream_backup_gen = None

    async def _race_streams(
        self,
        primary_gen: AsyncGenerator[Any, None],
        primary_provider: str,
        messages: list[dict[str, Any]],
        params: dict[str, Any],
    ) -> tuple[AsyncGenerator[Any, None], AsyncGenerator[Any, None] | None, list[Any]]:
        """Race two streams, returning (winner_gen, loser_gen, winner_buffer).

        The winner is the first stream to produce a chunk with non-empty
        content.  If primary produces content in the same batch as backup,
        primary wins (tiebreaker).
        """
        primary_buffer: list[Any] = []
        backup_buffer: list[Any] = []
        primary_buffer_bytes = 0
        backup_buffer_bytes = 0
        primary_done = False
        backup_started = False
        backup_gen: AsyncGenerator[Any, None] | None = None
        backup_provider: str | None = None
        # Health/circuit outcomes are keyed by endpoint_id (what selection
        # consults), not the provider label used for logging.
        primary_endpoint = _endpoint_id_from_adapter(self.primary)
        backup_endpoint: str | None = None
        primary_error: BaseException | None = None
        checkpoint_index = 0
        schedule_start = asyncio.get_running_loop().time()
        backup_start: float | None = None
        race_deadline_sec = self.stream_race_deadline_sec
        primary_leg = self._primary_leg
        backup_leg = self._backup_leg

        def _next_step(
            gen: AsyncGenerator[Any, None], leg: dispatch_watch.Attempt
        ) -> asyncio.Task[Any]:
            # The step's task copies the leg's scope: what the adapter reports
            # while it reads is the leg's (dispatch_watch.attempt).
            with dispatch_watch.attempt(leg):
                return asyncio.ensure_future(gen.__anext__())

        def _decided(winner: dispatch_watch.Attempt) -> None:
            loser = backup_leg if winner is primary_leg else primary_leg
            self._winner_leg = winner
            dispatch_watch.report_attempt_ended(loser)
            dispatch_watch.report_attempt_relayed(winner)

        def _record_first_content_ttft(
            adapter: BaseAdapter | None,
            started_at: float | None,
        ) -> None:
            if adapter is None or started_at is None:
                return
            endpoint_id = _endpoint_id_from_adapter(adapter)
            self.leg_first_content_ttft_ms.setdefault(
                endpoint_id,
                max(0.0, (asyncio.get_running_loop().time() - started_at) * 1000.0),
            )

        async def _checkpoint_timer(elapsed_sec: float) -> float:
            wait_remaining = schedule_start + elapsed_sec - asyncio.get_running_loop().time()
            if wait_remaining > 0.0:
                await asyncio.sleep(wait_remaining)
            return elapsed_sec

        def _next_checkpoint_task() -> asyncio.Task[float] | None:
            nonlocal checkpoint_index
            if checkpoint_index >= len(self.hedge_checkpoints_sec):
                return None
            elapsed_sec = self.hedge_checkpoints_sec[checkpoint_index]
            checkpoint_index += 1
            return asyncio.ensure_future(_checkpoint_timer(elapsed_sec))

        def _start_stream_backup(elapsed_sec: float) -> bool:
            nonlocal backup_gen, backup_provider, backup_endpoint
            nonlocal backup_started, backup_next_task, backup_start
            dispatch = self._start_backup_at(elapsed_sec)
            if dispatch is None:
                return False
            backup_started = True
            backup_start = asyncio.get_running_loop().time()
            self._stream_backup_dispatch = dispatch
            self._stream_backup_released = False
            self._stream_backup_cleanup_task = None
            self._stream_backup_cleanup_owns_generator = False
            self._stream_backup_gen = dispatch.backup.stream_chat_completion(
                messages,
                **params,
            )
            backup_gen = self._stream_backup_gen
            backup_provider = dispatch.backup.config.provider
            backup_endpoint = _endpoint_id_from_adapter(dispatch.backup)
            backup_next_task = _next_step(backup_gen, backup_leg)
            return True

        primary_next_task: asyncio.Task[Any] | None = None
        backup_next_task: asyncio.Task[Any] | None = None
        hedge_timer_task = _next_checkpoint_task()
        race_deadline_task = (
            asyncio.ensure_future(asyncio.sleep(race_deadline_sec))
            if race_deadline_sec is not None
            else None
        )

        try:
            # Start pulling from primary immediately.
            primary_next_task = _next_step(primary_gen, primary_leg)

            while True:
                wait_set: set[asyncio.Task[Any]] = set()
                if primary_next_task is not None:
                    wait_set.add(primary_next_task)
                if backup_next_task is not None:
                    wait_set.add(backup_next_task)
                if hedge_timer_task is not None:
                    wait_set.add(hedge_timer_task)

                if not wait_set:
                    break

                if race_deadline_task is not None:
                    wait_set.add(race_deadline_task)

                done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
                race_deadline_expired = race_deadline_task in done

                # Process hedge timer.
                if hedge_timer_task in done:
                    elapsed_sec = hedge_timer_task.result()
                    hedge_timer_task = None
                    if (
                        not backup_started
                        and not primary_done
                        and not _start_stream_backup(elapsed_sec)
                    ):
                        hedge_timer_task = _next_checkpoint_task()

                # Check for primary content.
                primary_has_content = False
                if primary_next_task in done:
                    try:
                        chunk = primary_next_task.result()
                        primary_buffer.append(chunk)
                        primary_content = has_non_empty_content(chunk)
                        if primary_content:
                            _record_first_content_ttft(self.primary, schedule_start)
                        primary_buffer_bytes += _chunk_buffer_size(chunk)
                        if primary_content or _stream_race_buffer_cap_reached(
                            primary_buffer_bytes,
                            leg="primary",
                        ):
                            primary_has_content = True
                    except StopAsyncIteration:
                        primary_done = True
                        primary_next_task = None
                        # No checkpoint starts a backup once the primary is
                        # done, so waiting for one would only delay the finish.
                        if not backup_started:
                            _cancel_task(hedge_timer_task)
                            hedge_timer_task = None
                    except Exception as e:
                        primary_error = e
                        primary_done = True
                        primary_next_task = None
                        # Its answer, if any, will not be relayed.
                        dispatch_watch.report_attempt_ended(primary_leg)
                        self._record_sink_failure(
                            primary_endpoint, reason=e.__class__.__name__, exc=e
                        )
                        self._record_leg_failure(self.primary, primary_endpoint, e)
                        # The primary's stream raised, so it has stopped; a
                        # backup may carry the request on its own capacity.
                        self._release_primary()
                        # Start backup immediately if not already running --
                        # and none at all for a failure it would only repeat.
                        if not backup_started:
                            if hedge_timer_task is not None:
                                hedge_timer_task.cancel()
                                hedge_timer_task = None
                            if self._backs_up_failure(e):
                                elapsed_sec = max(
                                    0.0,
                                    asyncio.get_running_loop().time() - schedule_start,
                                )
                                _start_stream_backup(elapsed_sec)
                        continue

                # Check for backup content.
                backup_has_content = False
                if backup_next_task is not None and backup_next_task in done:
                    try:
                        chunk = backup_next_task.result()
                        backup_buffer.append(chunk)
                        backup_content = has_non_empty_content(chunk)
                        if backup_content:
                            _record_first_content_ttft(self.backup, backup_start)
                        backup_buffer_bytes += _chunk_buffer_size(chunk)
                        if backup_content or _stream_race_buffer_cap_reached(
                            backup_buffer_bytes,
                            leg="backup",
                        ):
                            backup_has_content = True
                    except StopAsyncIteration:
                        dispatch_watch.report_attempt_ended(backup_leg)
                        await self._finish_stream_backup(
                            next_task=backup_next_task,
                            close_generator=True,
                        )
                        backup_next_task = None
                    except Exception as e:
                        dispatch_watch.report_attempt_ended(backup_leg)
                        await self._finish_stream_backup(
                            next_task=backup_next_task,
                            close_generator=True,
                        )
                        if not isinstance(e, HedgeBackupUnavailable):
                            endpoint = backup_endpoint or _endpoint_id_from_adapter(self.backup)
                            self._record_sink_failure(endpoint, reason=e.__class__.__name__, exc=e)
                            self._record_leg_failure(self.backup, endpoint, e)
                        backup_next_task = None

                # Decide winner.
                if primary_has_content and backup_has_content:
                    # Tiebreaker: primary wins.
                    _decided(primary_leg)
                    self._record_sink_success(primary_endpoint)
                    # self.config stays as primary.config (already correct).
                    self._winner_started_at = schedule_start
                    self._schedule_stream_backup_cleanup(
                        next_task=backup_next_task,
                        close_generator=True,
                    )
                    _cancel_task(hedge_timer_task)
                    _cancel_task(race_deadline_task)
                    return primary_gen, backup_gen, primary_buffer
                elif primary_has_content:
                    _decided(primary_leg)
                    self._record_sink_success(primary_endpoint)
                    self._winner_started_at = schedule_start
                    self._schedule_stream_backup_cleanup(
                        next_task=backup_next_task,
                        close_generator=True,
                    )
                    _cancel_task(hedge_timer_task)
                    _cancel_task(race_deadline_task)
                    return primary_gen, backup_gen, primary_buffer
                elif backup_has_content:
                    _decided(backup_leg)
                    endpoint = backup_endpoint or _endpoint_id_from_adapter(self.backup)
                    self._record_sink_success(endpoint)
                    # Swap config so RouteWise attributes to the real winner.
                    assert self.backup is not None
                    self.config = self.backup.config
                    self.backup_won = True
                    self._winner_started_at = backup_start
                    # The primary lost: close it and free its capacity now,
                    # rather than holding a slot for the backup's whole stream.
                    self._schedule_stream_primary_cleanup(primary_gen, primary_next_task)
                    _cancel_task(hedge_timer_task)
                    _cancel_task(race_deadline_task)
                    assert backup_gen is not None
                    return backup_gen, primary_gen, backup_buffer

                if race_deadline_expired:
                    deadline_sec = race_deadline_sec if race_deadline_sec is not None else 0.0
                    exc = HedgeStreamRaceTimeout(
                        f"RouteWise stream race exceeded {deadline_sec:.3f}s before first output"
                    )
                    logger.warning(
                        "routewise_stream_race_deadline_exceeded",
                        extra={
                            "event": "routewise_stream_race_deadline_exceeded",
                            "deadline_sec": deadline_sec,
                            "primary_provider": primary_provider,
                            "backup_provider": backup_provider,
                            "primary_buffer_bytes": primary_buffer_bytes,
                            "backup_buffer_bytes": backup_buffer_bytes,
                        },
                    )
                    # Recorded as each open leg's failed attempt, but not
                    # charged to either breaker: the deadline is this gateway's
                    # own, and a prompt that is merely long to prefill reaches
                    # it on both legs -- one such request would count against
                    # two healthy endpoints at once.
                    if not primary_done:
                        self._record_leg_failure(self.primary, primary_endpoint, exc)
                    if backup_started and backup_next_task is not None:
                        endpoint = backup_endpoint or _endpoint_id_from_adapter(self.backup)
                        self._record_leg_failure(self.backup, endpoint, exc)
                    raise exc

                # No content yet; continue pulling from active streams.
                if primary_next_task in done and not primary_done:
                    primary_next_task = _next_step(primary_gen, primary_leg)
                if backup_started and backup_next_task is not None and backup_next_task in done:
                    backup_next_task = _next_step(backup_gen, backup_leg)

            # Both streams exhausted without content.
            # If primary had an error, raise it.
            if primary_error is not None:
                raise primary_error  # type: ignore[misc]

            # Return primary's buffer (even if empty -- no content from either).
            _decided(primary_leg)
            self._record_sink_success(primary_endpoint)
            self._winner_started_at = schedule_start
            _cancel_task(race_deadline_task)
            return primary_gen, backup_gen, primary_buffer

        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError):
                # The race failed: neither leg's answer is relayed, and a
                # fallback answers afresh. A cancelled race keeps both: the
                # client left while they ran, and what they did is billed.
                dispatch_watch.report_attempt_ended(primary_leg)
                dispatch_watch.report_attempt_ended(backup_leg)
            try:
                await _stop_tasks(
                    primary_next_task,
                    backup_next_task,
                    hedge_timer_task,
                    race_deadline_task,
                )
            finally:
                await self._finish_stream_backup(
                    next_task=backup_next_task,
                    close_generator=True,
                )
            raise
        finally:
            # As in chat_completion: a leg's error holds this frame.
            primary_error = done = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _safe_await_task(task: asyncio.Task[Any] | None) -> None:
    """Wait for a task to end, suppressing any exception (CancelledError or otherwise)."""
    if task is None:
        return
    # Awaiting a task that has already failed would chain its error to the one a
    # caller is handling.
    if not task.done():
        with contextlib.suppress(BaseException):
            await task
    _let_go_of_error(task)


def _let_go_of_error(task: asyncio.Task[Any]) -> None:
    """Drop the traceback of a task's error that ends here.

    It holds the callers' frames, they hold the task, and the task holds the error:
    a cycle that would keep the request until a full garbage collection.
    """
    if task.done() and not task.cancelled():
        drop_tracebacks([task.exception()])


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    """Observe detached cleanup failures so they do not become warnings."""
    with contextlib.suppress(BaseException):
        task.exception()


async def _safe_aclose(
    gen: AsyncGenerator[Any, None],
    *,
    task_tracker: TaskTracker = noop_task_tracker,
) -> None:
    """Close a losing async generator without masking caller cancellation.

    A generator may raise ``CancelledError`` from its own cleanup even when
    the request task was not cancelled.  That is non-fatal loser cleanup and
    must not abort the winning stream.  A cancellation delivered to this
    task, however, remains observable to the caller.
    """
    close_task = task_tracker(asyncio.ensure_future(gen.aclose()), name="hedge_cleanup")
    try:
        await asyncio.shield(close_task)
    except asyncio.CancelledError:
        if close_task.done() and close_task.cancelled():
            return

        close_task.cancel()
        await _safe_await_task(close_task)
        raise
    except Exception:
        _let_go_of_error(close_task)


_chunk_buffer_size = chunk_buffer_size


def _stream_race_buffer_cap_reached(buffer_bytes: int, *, leg: str) -> bool:
    if buffer_bytes < _STREAM_RACE_BUFFER_MAX_BYTES:
        return False
    logger.warning(
        "routewise_stream_race_buffer_cap_reached",
        extra={
            "event": "routewise_stream_race_buffer_cap_reached",
            "leg": leg,
            "buffer_bytes": buffer_bytes,
            "limit_bytes": _STREAM_RACE_BUFFER_MAX_BYTES,
        },
    )
    return True


def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    """Cancel a task if it exists and is not done."""
    if task is not None and not task.done():
        task.cancel()


async def _stop_tasks(*tasks: asyncio.Task[Any] | None) -> None:
    """Cancel the tasks and wait until they have stopped, whatever they end with.

    As in ``_safe_aclose``, a cancellation delivered to this task remains
    observable to the caller: it is raised once the tasks have stopped.
    Awaiting a cancelled task would hide it, since both end that wait alike.
    """
    for task in tasks:
        _cancel_task(task)
    try:
        if running := [task for task in tasks if task is not None and not task.done()]:
            # Raises this task's own cancellation, and nothing the tasks end with.
            await asyncio.wait(running)
    except asyncio.CancelledError:
        # Passed on to a task that is still closing, as in ``_safe_aclose``.
        for task in running:
            _cancel_task(task)
        raise
    finally:
        for task in tasks:
            if task is not None:
                # Also reads the error of a task that had already failed, which
                # asyncio would otherwise log as never retrieved.
                await _safe_await_task(task)


def _normalize_checkpoints(checkpoints: Sequence[float]) -> tuple[float, ...]:
    return tuple(sorted(float(value) for value in checkpoints if float(value) >= 0.0))


def _first_checkpoint(checkpoints: Sequence[float]) -> float:
    normalized = _normalize_checkpoints(checkpoints)
    return normalized[0] if normalized else 0.0


def _endpoint_id_from_adapter(adapter: BaseAdapter | None) -> str:
    if adapter is None:
        return "unknown-backup"
    return str(endpoint_id_for_adapter(adapter))
