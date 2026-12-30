"""In-process batch worker: drains queued batch items through their targets.

One loop per gateway process claims items from the shared store
(``serving.storage.batch_store``) and runs each in a task of its own. Claiming
is per model and continuous: every model with room under its cap is topped up
whenever the loop runs, and the loop runs as soon as a batch is created in this
process (:meth:`BatchScheduler.notify`), whenever one of its items finishes,
and otherwise every few seconds while any batch has work (less often while
none has) -- so a batch drains at its models' pace, and a busy model never holds
up an idle one.

A model's cap is deployment-wide: ``claim_items`` counts the live items of every
process against it. It is the model's own cap
(:class:`~serving.batch.model_limits.BatchModelLimits`) or
``BATCH_MODEL_CONCURRENCY``, less the interactive requests in flight on the
model while ``BATCH_YIELD_TO_INTERACTIVE`` is on -- every process's, read from
the shared view (:class:`~serving.batch.interactive_load.SharedInteractiveLoad`)
while ``BATCH_SHARED_INTERACTIVE_LOAD`` is on, else this process's own. When the
shared view cannot be read, no new item starts that round.
``BATCH_INTERACTIVE_RESERVE`` keeps that many more slots of every cap free.
Users take turns before batches do; how many of a user's items run at once is
their role's batch quota (below). Claimed items carry a lease that a task of
its own keeps extending, however long a round takes; when a process dies its
leases run out and any process claims those items again. A process never
claims an item it is still running, even should its lease have run out.

Before every attempt the item's owner is authenticated afresh from the stored
key (:func:`~serving.servers.auth.authenticate_stored_key`): a revoked key or
closed account fails the batch, a spent daily quota pauses the owner's batches
until it renews, and a role below ``BATCH_MIN_ROLE`` pauses them for a while. The item then takes a
slot of the owner's batch quota -- ``BATCH_ROLE_CONCURRENCY_<ROLE>``, counted in
this process by a limiter of the worker's own, apart from the interactive
per-user limiter, so batch work and the owner's own requests never compete for
one budget -- its attempt is marked as dispatched, and it runs through :func:`~serving.batch.dispatch.dispatch_item`
on its target. A claim is told how many more of each owner's items this
process can run, by the role the owner last authenticated with, so an owner
whose quota is taken is skipped rather than claimed, looked up and handed back;
an item handed back to wait does not wake the loop. A failure that may pass (a
408/425/429, a 5xx) is
retried with exponential backoff for as long as its batch's window is open:
it fails with its last error once the next try would start after the window
closes. A batch with no window (``BATCH_COMPLETION_WINDOW_HOURS`` 0, a null
``expires_at``) never closes, so only ``max_attempts`` bounds its retries; an
answer that the model is queued for capacity spends no attempt and is waited
out however long it lasts. Only such failures count toward cooling a model down; a caller error
(any other 4xx) fails the item at once, and so does a timeout (a 504, the
upstream call's timeout, the item's deadline), without cooling the model down:
the request generates past every limit and a retry would only repeat it.

The same loop also starts the background work batches need besides
inference, each in at most one task per process at a time and none of it
holding up a claim. Validating and sealing are looked for every
``poll_seconds``, when a batch is created here, when the last item running here
of a batch ends (sealing), and before an idle wait, not whenever an item
finishes. The work is: validating uploaded input files
(:mod:`serving.batch.validation`), sealing finished file batches
(:mod:`serving.batch.delivery`), delivering webhooks
(:mod:`serving.batch.webhooks`), and, every sweep, expiry, retention and file
collection.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import os
import random
import secrets
import socket
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from serving.batch.config import batch_config, may_use_batch
from serving.batch.delivery import seal_file_batch
from serving.batch.dispatch import dispatch_item
from serving.batch.interactive_load import INTERACTIVE_LOAD, InteractiveLoad
from serving.batch.validation import validate_file_batch
from serving.batch.webhooks import deliver_due_events
from serving.config.batch_routes import (
    BATCH_PAUSED_RETRY_SECONDS,
    BATCH_ROUTE_UNAVAILABLE,
    batch_route_available,
    batch_route_paused,
    batch_route_refusal,
)
from serving.observability import detached_tasks
from serving.observability.alerts import AlertSeverity, alert_on_transition
from serving.protocols.text_completions import completion_model, text_completion_refusal
from serving.routing_runtime.view import resolve_readonly_model_view
from serving.servers.auth import (
    StoredKeyOrganizationSuspended,
    StoredKeyQuotaExceeded,
    StoredKeyRejected,
    authenticate_stored_key,
    stored_key_quota_exceeded,
)
from serving.servers.concurrency import (
    UserConcurrencyLimiter,
    _make_model_view_lookup,
    canonical_model_id,
    request_cost_estimate,
    scope_concurrency_limits,
)
from serving.shared_spend.ledger import AccountErased
from serving.spend_ledger import spend_check_of
from serving.storage.batch_store import (
    ORGANIZATION_PAUSE_SECONDS,
    PAUSE_ORGANIZATION_SUSPENDED,
    RESULT_BUDGET_SPENT_MESSAGE,
    TARGET_CHAT,
    TARGET_COMPLETIONS,
    TARGET_EMBEDDINGS,
)
from serving.storage.pools import DatabaseBusyError
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from serving.batch.config import BatchConfig
    from serving.batch.dispatch import DispatchResult
    from serving.batch.interactive_load import SharedInteractiveLoad
    from serving.spend_ledger import SpendCheck
    from serving.storage.batch_store import EncodedResponse

logger = get_logger(__name__)

#: "Model queued" answers for a model at most this far apart are one wait for
#: capacity; the scheduler asks again every couple of minutes while it has work.
QUEUED_GAP_SECONDS = 3600.0
#: The long-wait alert repeats at most daily while the wait goes on.
QUEUED_ALERT_COOLDOWN_SECONDS = 86400
#: The longest one "model queued" answer stops this worker claiming the model's
#: other items. The answered item waits out the upstream's own ``Retry-After``
#: (capped at a week); the hold only keeps every slot from asking again at
#: once, so a long or bogus hint costs a probe per hold here, not a week of
#: the model's batch work on this worker.
MAX_MODEL_HOLD_SECONDS = 15 * 60.0
#: Owners whose role the worker remembers between claims (see ``_owner_rooms``).
_MAX_REMEMBERED_OWNERS = 4096


@dataclass(frozen=True)
class SchedulerTimings:
    """The worker's intervals and bounds. Durations are in seconds."""

    #: Longest the loop waits before looking for work again while some batch
    #: has work (it is woken sooner by a new batch or a finished item) ...
    poll_seconds: float = 2.0
    #: ... and while none has.
    idle_poll_seconds: float = 15.0
    #: How often expired batches are settled and old ones purged.
    sweep_seconds: float = 60.0
    #: How long a claim holds an item before another process may take it over.
    lease_seconds: int = 300
    #: How often the leases of this process's running items are extended.
    heartbeat_seconds: float = 60.0
    #: A runaway guard on the attempts an item gets. A retryable failure is
    #: retried until its batch's window closes (see ``_settle``), which this
    #: does not reach in a window of a week at the backoff cap; it also bounds
    #: an item whose attempts never report back (a worker that keeps dying).
    #: In a batch with no window it is the only bound on retryable failures
    #: (some two weeks of them at the jittered backoff cap). A "model queued" answer
    #: spends no attempt, so waiting for capacity never reaches it.
    max_attempts: int = 2000
    #: Delay before a retry: doubles with every attempt, up to the cap, and
    #: is jittered down by up to half.
    backoff_base_seconds: float = 5.0
    backoff_cap_seconds: float = 900.0
    #: Consecutive retryable failures on a model before it is cooled down,
    #: and how long it then gets no new claims.
    cooldown_failures: int = 5
    cooldown_seconds: float = 180.0
    #: Delay before an item whose owner's concurrency slots were all taken is
    #: claimed again.
    slot_retry_seconds: float = 3.0
    #: Delay before an item handed back on its owner's account may be claimed
    #: again: the owner could not be authenticated (a store error), or was
    #: refused, in which case the batch is failed or paused and that verdict
    #: governs -- the delay only matters if recording it failed.
    owner_retry_seconds: float = 15.0
    #: How long the batches of an owner whose role no longer qualifies stay
    #: paused before the role is checked again.
    role_pause_seconds: float = 300.0
    #: How long an owner's items wait when a cost limit refuses them only
    #: because of what is still in flight (the reservations of requests
    #: running, costs not written yet), while what the database holds leaves
    #: room: those end soon, and the limit is checked again then.
    spend_retry_seconds: float = 30.0
    #: At most how long batches paused on a spent key budget or a spent daily or
    #: monthly quota wait before the limit is checked again: a budget or quota
    #: can be raised any time, and renews only at the end of its day or month.
    budget_recheck_seconds: float = 3600.0
    #: How long one attempt may run before it is abandoned as a timeout. The
    #: adapters bound each upstream call already; this bounds an attempt that
    #: never returns, which would otherwise hold its slot, and with the
    #: heartbeat its lease, forever.
    attempt_timeout_seconds: float = 3600.0
    #: How long running items get to finish when the worker stops.
    stop_grace_seconds: float = 5.0
    #: Pauses between the tries at recording an item's result when the store
    #: fails: one more try than there are pauses.
    record_retry_seconds: tuple[float, ...] = (0.5, 2.0)
    #: Work lease of a batch being validated or sealed.
    work_lease_seconds: int = 300
    #: How often webhook deliveries are looked for.
    webhook_poll_seconds: float = 5.0


@dataclass
class _InFlight:
    """One claimed item this process is running."""

    item_id: int
    model_id: str
    attempt: int
    # When the item's batch stops starting requests: no retry is scheduled
    # after it. None when the claim did not say (retries are then bounded by
    # ``max_attempts`` alone).
    expires_at: datetime | None = None
    # The batch's owner, whose batch quota the item counts against.
    user_id: str = ""
    batch_id: str = ""
    task: asyncio.Task[None] | None = None
    # The item has been handed back to the store (finished, scheduled for
    # retry or released), so it is no longer this process's to release.
    settled: bool = False
    # Its upstream call began: a release now leaves its cost unknown.
    dispatched: bool = False
    # It was handed back to wait (deferred): its end frees no capacity worth
    # waking the loop for.
    deferred: bool = False
    # Whether other items of its model were queued right after its claim, sent to
    # an on-demand route with its attempt (``req_ctx.BATCH_MORE_QUEUED``); None
    # when the store could not say.
    more_queued: bool | None = None


def _default_worker_id() -> str:
    """Return an id naming this process in claims; unique per worker instance."""
    return f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"


async def _role_quota() -> dict[str, int]:
    """The batch quota of each role, read live like every batch setting."""
    return dict(batch_config().role_concurrency)


class BatchScheduler:
    """Claims and runs this process's share of the queued batch items."""

    def __init__(
        self,
        *,
        app: Any,
        services: Any,
        store: Any,
        limits: Any,
        load: InteractiveLoad | None = None,
        share_interactive_load: bool = False,
        file_store: Any = None,
        webhook_store: Any = None,
        decrypt_secret: Callable[[str], str] | None = None,
        worker_id: str | None = None,
        timings: SchedulerTimings | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Set the worker up; nothing runs until :meth:`start`.

        Args:
            app: The FastAPI application the items' requests run in.
            services: The application's services.
            store: The batch store (``serving.storage.batch_store.BatchStore``).
            limits: The per-model caps
                (:class:`~serving.batch.model_limits.BatchModelLimits`).
            load: Interactive requests in flight per model; the process's own
                count by default.
            share_interactive_load: Yield to the whole deployment's interactive
                load, shared through *store* under this worker's id, rather
                than to this process's own load only.
            file_store: The batch file store, for validation and collection.
            webhook_store: The webhook store, for deliveries.
            decrypt_secret: Decrypts a stored webhook signing secret.
            worker_id: The name this process claims items under; unique by
                default.
            timings: Intervals and bounds; the defaults by default.
            clock: Monotonic clock for the worker's own schedule.
        """
        self._app = app
        self._services = services
        self._store = store
        self._limits = limits
        # The batch quota of each owner, by role: a limiter of its own, never
        # the interactive one (see the module docstring).
        self._role_slots = UserConcurrencyLimiter(_role_quota)
        self._load = load if load is not None else INTERACTIVE_LOAD
        self._shared_load: SharedInteractiveLoad | None = None
        self._file_store = file_store
        self._webhook_store = webhook_store
        self._decrypt_secret = decrypt_secret
        self._worker_id = worker_id or _default_worker_id()
        if share_interactive_load:
            from serving.batch.interactive_load import SharedInteractiveLoad

            self._shared_load = SharedInteractiveLoad(
                store, process_id=self._worker_id, local=self._load
            )
        self._timings = timings or SchedulerTimings()
        self._clock = clock
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._publisher: asyncio.Task[None] | None = None
        self._heartbeater: asyncio.Task[None] | None = None
        self._background: dict[str, asyncio.Task[Any]] = {}
        self._stopping = False
        self._in_flight: dict[int, _InFlight] = {}
        # Every item's task until it ends, whether or not its item has been
        # handed back: what it does after the hand-back (failing the batch,
        # pausing the owner) is still this process's work (handoff_report).
        self._item_tasks: set[asyncio.Task[None]] = set()
        self._running: Counter[str] = Counter()
        # Per owner: their items in flight here, the batch quota slots those
        # hold, and the role they last authenticated with, which says what
        # their quota is. A claim is told how much room each owner has left,
        # so an owner at their quota is not claimed only to be handed back.
        self._owner_running: Counter[str] = Counter()
        self._owner_slots: Counter[str] = Counter()
        self._owner_roles: dict[str, tuple[str, bool]] = {}
        # Owners held back here for a moment (see _refused_spend), until when,
        # and those whose hold ended: one item of theirs is tried before more.
        self._owner_held: dict[str, float] = {}
        self._owner_probing: set[str] = set()
        # Each owner's project concurrency cap as last looked up (shared with
        # their interactive requests), and the owners whose quota or project
        # had no slot free here a moment ago, until when: their items are not
        # claimed or looked up meanwhile, rather than claimed and handed back
        # round after round.
        self._owner_scope_caps: dict[str, int] = {}
        self._owner_slot_held: dict[str, float] = {}
        # When each owner was last refused a slot of their project, for the
        # console, until one is granted: the hold above lasts only until the
        # next claim tries again (see _project_refused).
        self._owner_slot_refused: dict[str, float] = {}
        self._failure_streak: Counter[str] = Counter()
        self._cooldown_until: dict[str, float] = {}
        # Why each model in _cooldown_until is held: "failures" (failed
        # cooldown_failures times in a row) or "queued" (its upstream queued it).
        self._hold_reasons: dict[str, str] = {}
        # A model's current wait for capacity upstream: since when, the latest
        # "queued" answer, and whether its alert has been sent.
        self._queued_since: dict[str, float] = {}
        self._queued_last: dict[str, float] = {}
        self._queued_alerted: set[str] = set()
        # Models answered "queued" here and not served since: one item probes
        # whether the model serves yet before the rest of its cap is claimed.
        # Only a success ends it: an error (a caller's 4xx, a timeout, a 5xx
        # while the job starts, or a late answer from before the wait) does not
        # show the model serving, and claiming the cap on it brings the burst back.
        self._queued_probing: set[str] = set()
        self._alerts: set[asyncio.Task[Any]] = set()
        self._next_sweep = 0.0
        self._next_webhooks = 0.0
        # Which of "validate" and "seal" to start at the next round, and when
        # both are due next whatever happens.
        self._phases_due: set[str] = set()
        self._next_phases = 0.0
        self._enabled: bool | None = None
        self._shared_unavailable = False
        # This process claims nothing while paused (a release handoff drains
        # it); what it runs goes on, its leases kept.
        self._paused = False
        # Claims under way: their items are in the database's hands and not
        # yet in _in_flight, so a handoff must wait for them too.
        self._claiming = 0

    @property
    def worker_id(self) -> str:
        """The name this process claims under."""
        return self._worker_id

    def start(self) -> None:
        """Start the loop. Idempotent while it runs."""
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(
            self._run(), name="batch_scheduler", context=contextvars.Context()
        )
        if self._shared_load is not None and (self._publisher is None or self._publisher.done()):
            self._publisher = asyncio.create_task(
                self._publish_load(), name="batch_load_publisher", context=contextvars.Context()
            )
        if self._heartbeater is None or self._heartbeater.done():
            # A task of its own, so leases are kept however long a round, a
            # sweep or a claim takes.
            self._heartbeater = asyncio.create_task(
                self._keep_leases(), name="batch_lease_heartbeat", context=contextvars.Context()
            )

    def notify(self) -> None:
        """Wake the loop now, e.g. because a batch was just created."""
        self._phases_due.update(("validate", "seal"))
        self._wake.set()

    def pause_claims(self) -> None:
        """Claim nothing more, and start no validation, sealing, delivery or sweep, until resumed.

        Only this process. Items it runs go on to their end, their leases kept
        by the heartbeat; a round under way claims for no further model. The
        other processes' workers take what is queued.
        """
        if not self._paused:
            self._paused = True
            logger.info(
                "batch worker %s paused: claims nothing until resumed",
                self._worker_id,
                extra={"event": "batch_worker_paused"},
            )

    def resume_claims(self) -> None:
        """Claim again after :meth:`pause_claims`."""
        if self._paused:
            self._paused = False
            logger.info(
                "batch worker %s resumed", self._worker_id, extra={"event": "batch_worker_resumed"}
            )
            self.notify()

    def status_snapshot(self) -> dict[str, Any]:
        """What this process's worker is doing and holding back, for the admin console.

        Only this process: another gateway process runs a worker of its own,
        and the deployment-wide picture comes from the database
        (``BatchStore.health``). What only a worker knows is here: a model it
        gives no new claims for a while, after ``cooldown_failures`` retryable
        failures in a row (``failures``) or because the model's upstream queued
        it for capacity (``queued``), the models it is ``probing`` after such a
        wait (one item at a time until one succeeds), and each model's current
        failure streak. Times are epoch seconds. ``owner_holds`` are the
        owners whose items it claims none of now, and why (``_owner_hold``).
        """
        now = self._clock()
        cfg = batch_config()
        owner_holds = []
        for owner in dict.fromkeys(
            [
                *self._owner_roles,
                *self._owner_scope_caps,
                *self._owner_held,
                *self._owner_probing,
                *self._owner_slot_refused,
            ]
        ):
            hold = self._owner_hold(owner, cfg, now)
            if hold is not None:
                owner_holds.append(hold)
        owner_holds.sort(key=lambda hold: hold["user_id"])
        offset = time.time() - now
        holds = [
            {
                "model_id": model_id,
                "reason": self._hold_reasons.get(model_id, "failures"),
                "until": until + offset,
            }
            for model_id, until in sorted(self._cooldown_until.items())
            if until > now
        ]
        waiting = [
            {"model_id": model_id, "since": since + offset}
            for model_id, since in sorted(self._queued_since.items())
        ]
        return {
            "worker_id": self._worker_id,
            "running": self._task is not None and not self._task.done(),
            "enabled": self._enabled,
            "draining": self._paused,
            "items_running": sum(self._running.values()),
            "models_running": dict(sorted(self._running.items())),
            "model_holds": holds,
            "models_waiting_for_capacity": waiting,
            "probing": sorted(self._queued_probing),
            "failure_streaks": dict(sorted(self._failure_streak.items())),
            "cooldown_failures": self._timings.cooldown_failures,
            "owners_held": sum(1 for until in self._owner_held.values() if until > now),
            "owner_holds": owner_holds,
            "shared_load_unavailable": self._shared_unavailable,
        }

    def handoff_report(self) -> dict[str, Any]:
        """What this worker still runs, for a release handoff (:mod:`serving.servers.handoff`).

        ``items`` are the item tasks still running, however far along -- an
        item handed back may still have its batch to fail or its owner to
        pause -- plus claimed items not yet handed back that have no task
        running. ``jobs`` are the validation, sealing, delivery and sweep tasks
        running. Finished when all are none.
        """
        running = {task for task in self._item_tasks if not task.done()}
        waiting = sum(
            1
            for entry in self._in_flight.values()
            if not entry.settled and (entry.task is None or entry.task not in running)
        )
        items = len(running) + waiting
        jobs = sum(1 for task in self._background.values() if not task.done())
        return {
            "running": self._task is not None and not self._task.done(),
            "paused": self._paused,
            "items": items,
            "claiming": self._claiming,
            "jobs": jobs,
            "finished": items == 0 and jobs == 0 and self._claiming == 0,
        }

    async def stop(self) -> None:
        """Stop claiming, let running items finish briefly, release the rest.

        A round in progress completes first, so no claim is dropped half-way.
        Items still running when the grace period ends are cancelled and
        released without using up their attempt, so another process picks them
        up at once instead of waiting out their leases; one whose upstream call
        had begun is recorded with an unknown cost.
        """
        self._stopping = True
        self._wake.set()
        deadline = self._clock() + self._timings.stop_grace_seconds
        loop_task, self._task = self._task, None
        publisher, self._publisher = self._publisher, None
        if publisher is not None:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)
            if self._shared_load is not None:
                with contextlib.suppress(Exception):
                    await self._shared_load.withdraw()
        heartbeater, self._heartbeater = self._heartbeater, None
        if heartbeater is not None:
            heartbeater.cancel()
            await asyncio.gather(heartbeater, return_exceptions=True)
        background = list(self._background.values())
        self._background.clear()
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        if loop_task is None and not self._in_flight:
            return
        if loop_task is not None:
            _, pending = await asyncio.wait({loop_task}, timeout=self._remaining(deadline))
            for task in pending:
                task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)

        entries = list(self._in_flight.values())
        tasks = [e.task for e in entries if e.task is not None and not e.task.done()]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=self._remaining(deadline))
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        unsettled = [e for e in entries if not e.settled]
        outcomes = await asyncio.gather(
            *(self._release(e, dispatched=e.dispatched) for e in unsettled),
            return_exceptions=True,
        )
        for entry, outcome in zip(unsettled, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                logger.warning(
                    "batch item %s could not be released at shutdown; its lease will expire",
                    entry.item_id,
                    extra={"event": "batch_release_failed", "error_type": type(outcome).__name__},
                )
        logger.info(
            "batch worker %s stopped (%d running item(s) released)",
            self._worker_id,
            len(unsettled),
            extra={"event": "batch_worker_stopped"},
        )

    def _remaining(self, deadline: float) -> float:
        return max(0.0, deadline - self._clock())

    # -- the loop -------------------------------------------------------------

    async def _run(self) -> None:
        logger.info(
            "batch worker %s started", self._worker_id, extra={"event": "batch_worker_started"}
        )
        while not self._stopping:
            try:
                delay = await self._round()
            except Exception:
                logger.exception(
                    "batch worker round failed", extra={"event": "batch_worker_round_failed"}
                )
                delay = self._timings.idle_poll_seconds
            await self._sleep(delay)

    async def _keep_leases(self) -> None:
        """Extend the leases of this process's running items, every heartbeat interval."""
        while not self._stopping:
            await asyncio.sleep(self._timings.heartbeat_seconds)
            if self._stopping:
                return
            try:
                await self._heartbeat()
            except Exception:
                logger.warning(
                    "batch lease heartbeat failed",
                    extra={"event": "batch_heartbeat_failed"},
                    exc_info=True,
                )

    async def _publish_load(self) -> None:
        """Keep this process's interactive counts in the shared view."""
        shared = self._shared_load
        if shared is None:
            return
        while not self._stopping:
            try:
                await shared.publish()
            except Exception:
                logger.warning(
                    "batch: publishing interactive load failed",
                    extra={"event": "batch_load_publish_failed"},
                    exc_info=True,
                )
            await asyncio.sleep(shared.publish_seconds)

    async def _sleep(self, delay: float) -> None:
        if self._stopping:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._wake.wait(), timeout=delay)
        self._wake.clear()

    async def _round(self) -> float:
        """Claim what every model has room for; return how long to wait next."""
        cfg = batch_config()
        self._note_enabled(cfg.enabled)
        if not cfg.enabled or self._paused:
            return self._timings.idle_poll_seconds
        now = self._clock()
        sweep = now >= self._next_sweep
        if sweep:
            self._next_sweep = now + self._timings.sweep_seconds
        started = self._spawn_background(cfg, now, sweep=sweep)
        models = await self._store.active_models()
        if not models:
            # The next look may be a long way off: leave nothing waiting for it.
            self._phases_due.update({"validate", "seal"} - started)
            self._spawn_background(cfg, now)
            return self._timings.idle_poll_seconds
        interactive: dict[str, int] | None = None
        if cfg.yield_to_interactive and cfg.shared_interactive_load and self._shared_load:
            interactive = await self._shared_load.read()
            if interactive is None:
                if not self._shared_unavailable:
                    logger.warning(
                        "batch: the shared interactive load cannot be read; "
                        "starting no batch request until it can",
                        extra={"event": "batch_shared_load_unavailable"},
                    )
                self._shared_unavailable = True
                return self._timings.poll_seconds
            if self._shared_unavailable:
                logger.info(
                    "batch: the shared interactive load is readable again",
                    extra={"event": "batch_shared_load_available"},
                )
            self._shared_unavailable = False
        for model_id in models:
            if self._stopping or self._paused:
                break
            self._claiming += 1
            try:
                await self._top_up(model_id, cfg, now, interactive)
            except Exception:
                logger.warning(
                    "batch claim failed for model %s",
                    model_id,
                    extra={"event": "batch_claim_failed", "model": model_id},
                    exc_info=True,
                )
            finally:
                self._claiming -= 1
        # The phases are due at a fixed time, which this round may have come before.
        return min(self._timings.poll_seconds, max(self._next_phases - self._clock(), 0.0))

    def _note_enabled(self, enabled: bool) -> None:
        if enabled == self._enabled:
            return
        if self._enabled is not None or not enabled:
            logger.info(
                "batch inference %s; worker %s %s",
                "enabled" if enabled else "disabled",
                self._worker_id,
                "claiming" if enabled else "claims nothing",
                extra={"event": "batch_worker_enabled" if enabled else "batch_worker_disabled"},
            )
        self._enabled = enabled

    async def _sweep(self, cfg: BatchConfig) -> None:
        # Each step below runs whether or not the ones before it failed.
        counts: dict[str, int] = {}
        try:
            counts = await self._store.sweep(retention_days=cfg.retention_days)
        except Exception:
            logger.warning(
                "batch sweep failed", extra={"event": "batch_sweep_failed"}, exc_info=True
            )
        if self._file_store is not None:
            try:
                counts.update(await self._file_store.collect_garbage())
            except Exception:
                logger.warning(
                    "batch file collection failed",
                    extra={"event": "batch_file_gc_failed"},
                    exc_info=True,
                )
        try:
            for batch_id in await self._store.stale_validations():
                await self._store.fail_validation(
                    batch_id=batch_id, worker_id=None, errors={"object": "list", "data": []}
                )
                counts["validation_aborted"] = counts.get("validation_aborted", 0) + 1
        except Exception:
            logger.warning("batch: settling abandoned validations failed", exc_info=True)
        if self._webhook_store is not None:
            # Separately: one failing must not keep the other from running.
            try:
                await self._webhook_store.fail_exhausted()
            except Exception:
                logger.warning("batch: failing exhausted webhook events failed", exc_info=True)
            try:
                await self._webhook_store.purge_old_events()
            except Exception:
                logger.warning("batch: purging old webhook events failed", exc_info=True)
        try:
            backlog = await self._store.seal_backlog()
        except Exception:
            backlog = 0
        if backlog:
            logger.info(
                "batch: %d batch(es) waiting to be sealed",
                backlog,
                extra={"event": "batch_seal_backlog", "count": backlog},
            )
        if counts and any(counts.values()):
            logger.info(
                "batch sweep: %s",
                ", ".join(f"{name}={n}" for name, n in sorted(counts.items())),
                extra={"event": "batch_sweep"},
            )

    def _spawn_background(self, cfg: BatchConfig, now: float, *, sweep: bool = False) -> set[str]:
        """Start each kind of background work that is due and not already running here.

        The sweep too, when it is due: off the round, so however long it takes
        (a purge of large batches, say) it holds up no claim.

        Returns:
            The kinds started.
        """
        started: set[str] = set()
        if self._stopping:
            return started
        jobs: dict[str, Callable[[], Awaitable[Any]]] = {}
        if sweep:
            jobs["sweep"] = lambda: self._sweep(cfg)
        if now >= self._next_phases:
            self._next_phases = now + self._timings.poll_seconds
            self._phases_due.update(("validate", "seal"))
        if self._file_store is not None and "validate" in self._phases_due:
            jobs["validate"] = lambda: self._work_phase("validating", cfg)
        if "seal" in self._phases_due:
            jobs["seal"] = lambda: self._work_phase("sealing", cfg)
        if self._webhook_store is not None and now >= self._next_webhooks:
            self._next_webhooks = now + self._timings.webhook_poll_seconds
            jobs["webhooks"] = lambda: deliver_due_events(
                webhook_store=self._webhook_store,
                worker_id=self._worker_id,
                allow_private=cfg.webhook_allow_private,
                decrypt=self._decrypt_secret or (lambda value: value),
            )
        for name, factory in jobs.items():
            current = self._background.get(name)
            if current is not None and not current.done():
                continue
            task = asyncio.create_task(
                self._guarded(name, factory), name=f"batch_{name}", context=contextvars.Context()
            )
            self._background[name] = task
            self._phases_due.discard(name)
            started.add(name)
        return started

    async def _guarded(self, name: str, factory: Callable[[], Awaitable[Any]]) -> None:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "batch %s work failed", name, extra={"event": f"batch_{name}_failed"}, exc_info=True
            )

    async def _work_phase(self, phase: str, cfg: BatchConfig) -> None:
        """Validate or seal what is waiting, one batch at a time."""
        for _ in range(10):
            if self._stopping or self._paused:
                return
            leased = await self._store.claim_batch_work(
                phase=phase,
                worker_id=self._worker_id,
                lease_seconds=self._timings.work_lease_seconds,
            )
            if not leased:
                return
            batch = leased[0]
            if phase == "validating":
                await validate_file_batch(
                    store=self._store,
                    file_store=self._file_store,
                    batch=batch,
                    worker_id=self._worker_id,
                    services=self._services,
                    cfg=cfg,
                    lease_seconds=self._timings.work_lease_seconds,
                )
                self.notify()
            else:
                sealed = await seal_file_batch(
                    store=self._store,
                    batch=batch,
                    worker_id=self._worker_id,
                    lease_seconds=self._timings.work_lease_seconds,
                )
                if sealed is None:
                    logger.warning(
                        "batch %s: sealing lost its lease; another worker will seal it",
                        batch["id"],
                        extra={"event": "batch_seal_lost"},
                    )

    async def _top_up(
        self, model_id: str, cfg: BatchConfig, now: float, interactive: dict[str, int] | None
    ) -> None:
        """Claim as many of *model_id*'s items as its cap leaves room for.

        None while the model is paused for want of a lab machine
        (``batch_route_paused``): each item claimed would only be handed back,
        a claim and an attempt row apiece. Asked again every round, so claims
        resume on the round after a machine is switched back on. Every item of
        such a model waits, a text completion's too: no route of the model may
        serve batch work now, a route that serves one included. A text
        completion alone may be paused, its routes a subset of the model's:
        while only those wait for a machine, text completion batches are left
        out of the claim and the model's other work is claimed.
        """
        if self._cooling_down(model_id, now):
            return
        if batch_route_paused(self._services, model_id):
            return
        exclude_targets = (
            [TARGET_COMPLETIONS] if batch_route_paused(self._services, model_id, text=True) else []
        )
        cap = cfg.default_model_concurrency
        if self._limits is not None:
            cap = await self._limits.limit_for(model_id, cfg.default_model_concurrency)
        if cfg.yield_to_interactive:
            canonical = self._canonical(model_id)
            if interactive is not None:
                cap -= interactive.get(canonical, 0)
            else:
                cap -= self._load.in_flight(canonical)
            cap -= cfg.interactive_reserve
        if model_id in self._queued_probing:
            cap = min(cap, 1)
        room = cap - self._running[model_id]
        if room <= 0:
            return
        items = await self._store.claim_items(
            model_id=model_id,
            worker_id=self._worker_id,
            limit=room,
            max_running=cap,
            lease_seconds=self._timings.lease_seconds,
            user_rooms=self._owner_rooms(cfg),
            # Never what runs here already, even should its lease have run out
            # (the heartbeat failing for a while): it is still running.
            exclude_ids=[e.item_id for e in self._in_flight.values() if not e.settled],
            exclude_targets=exclude_targets,
        )
        if not items:
            return
        logger.debug("batch: claimed %d item(s) of model %s", len(items), model_id)
        more_queued = await self._more_queued(model_id)
        for item in items:
            running = self._in_flight.get(int(item["id"]))
            if running is not None and not running.settled:
                await self._adopt(running, item)
                continue
            entry = self._track(item)
            entry.more_queued = more_queued
            if self._stopping or self._paused:
                # Stopping, or paused, while the claim was in flight: hand them
                # straight back, unstarted, for another process to run.
                try:
                    await self._release(entry)
                except Exception:
                    logger.warning(
                        "batch item %s: handing it back failed; left to its lease",
                        entry.item_id,
                        extra={"event": "batch_release_failed", "model": entry.model_id},
                        exc_info=True,
                    )
                finally:
                    # Forgotten even so: counted as running here, its lease would
                    # be renewed by every heartbeat and never run out.
                    self._forget(entry)
                continue
            entry.task = asyncio.create_task(
                self._run_item(entry, item),
                name=f"batch_item:{entry.item_id}",
                context=contextvars.Context(),
            )
            entry.task.add_done_callback(lambda _task, entry=entry: self._forget(entry))
            self._item_tasks.add(entry.task)
            entry.task.add_done_callback(self._item_tasks.discard)

    async def _adopt(self, entry: _InFlight, item: dict[str, Any]) -> None:
        """Take over a new claim of an item this process is still running.

        Its lease ran out while it ran here and a claim took it again (a store
        that did not leave it out). Running it a second time would make a
        second upstream call, billed twice; instead the run in progress goes on
        under the newer claim, and its outcome is recorded with that claim's
        fencing token.
        """
        attempt = int(item.get("attempt_seq") or item["attempts"])
        logger.warning(
            "batch item %s was claimed again while it runs here; "
            "its run carries on under the new claim",
            entry.item_id,
            extra={"event": "batch_item_reclaimed_while_running", "model": entry.model_id},
        )
        entry.attempt = attempt
        if not entry.dispatched:
            return
        try:
            await self._store.mark_dispatched(
                item_id=entry.item_id, worker_id=self._worker_id, attempt=attempt
            )
        except Exception:
            logger.warning(
                "batch item %s: marking the adopted attempt dispatched failed",
                entry.item_id,
                exc_info=True,
            )

    async def _more_queued(self, model_id: str) -> bool | None:
        """Whether *model_id* has queued items besides those just claimed.

        Each attempt of the claim carries the answer to an on-demand route, whose
        proxy stops the model's GPU job once its batch work has run out. None, and
        no header, when the store cannot say: the proxy then keeps its own idle
        rule.
        """
        try:
            return await self._store.has_queued_items(model_id)
        except Exception:
            logger.warning(
                "batch: could not tell whether model %s has items queued",
                model_id,
                extra={"event": "batch_queued_check_failed", "model": model_id},
                exc_info=True,
            )
            return None

    def _canonical(self, model_id: str) -> str:
        """Return the canonical id interactive load is counted under for *model_id*."""
        router = getattr(self._services, "router", None)
        view_lookup = _make_model_view_lookup(self._services, router)
        embeddings = (
            None if view_lookup is not None else getattr(self._services, "embedding_adapters", None)
        )
        return (
            canonical_model_id(
                model_id,
                router=router,
                embedding_adapters=embeddings,
                model_view_lookup=view_lookup,
            )
            or model_id
        )

    def _cooling_down(self, model_id: str, now: float) -> bool:
        until = self._cooldown_until.get(model_id)
        if until is None:
            return False
        if now < until:
            return True
        del self._cooldown_until[model_id]
        self._hold_reasons.pop(model_id, None)
        logger.info(
            "batch: model %s cooled down; claiming again",
            model_id,
            extra={"event": "batch_model_cooldown_over", "model": model_id},
        )
        return False

    async def _heartbeat(self) -> None:
        item_ids = [e.item_id for e in self._in_flight.values() if not e.settled]
        if item_ids:
            await self._store.heartbeat(
                worker_id=self._worker_id,
                item_ids=item_ids,
                lease_seconds=self._timings.lease_seconds,
            )

    # -- bookkeeping ------------------------------------------------------------

    def _track(self, item: dict[str, Any]) -> _InFlight:
        entry = _InFlight(
            item_id=int(item["id"]),
            model_id=item["model_id"],
            attempt=int(item.get("attempt_seq") or item["attempts"]),
            expires_at=item.get("expires_at"),
            user_id=str(item.get("user_id") or ""),
            batch_id=str(item.get("batch_id") or ""),
        )
        self._in_flight[entry.item_id] = entry
        self._running[entry.model_id] += 1
        self._owner_running[entry.user_id] += 1
        return entry

    def _forget(self, entry: _InFlight) -> None:
        if self._in_flight.get(entry.item_id) is entry:
            del self._in_flight[entry.item_id]
        self._running[entry.model_id] -= 1
        if self._running[entry.model_id] <= 0:
            del self._running[entry.model_id]
        self._owner_running[entry.user_id] -= 1
        if self._owner_running[entry.user_id] <= 0:
            del self._owner_running[entry.user_id]
        if entry.deferred:
            # Handed back to wait: whatever kept it from running (its owner's
            # quota, an unreachable store) has not changed, and waking the loop
            # would only claim the next of the same owner's items to defer too.
            return
        if all(other.batch_id != entry.batch_id for other in self._in_flight.values()):
            # Perhaps the last item of its batch, which is then ready to seal.
            self._phases_due.add("seal")
        # A slot on the model is free again: let the loop fill it now.
        self._wake.set()

    # -- each owner's batch quota -------------------------------------------------

    def _owner_cap(self, owner: str, cfg: BatchConfig) -> int | None:
        """The owner's batch quota by the role they last authenticated with.

        None when this process has not authenticated them yet, or their role
        has no cap. The same lookup the quota's own limiter makes.
        """
        known = self._owner_roles.get(owner)
        if known is None:
            return None
        role, is_admin = known
        limits = cfg.role_concurrency
        if is_admin:
            cap = limits.get("admin", 0)
        elif role in limits:
            cap = limits[role]
        else:
            cap = limits.get("free", 0)
        return cap if cap > 0 else None

    def _owner_hold(self, owner: str, cfg: BatchConfig, now: float) -> dict[str, Any] | None:
        """Why this process claims none of the owner's items now, for the console; None if it may.

        ``reason`` is ``plan`` or ``project`` when as many of their items run
        here as their role's quota or their project's cap allows (``limit``,
        the smaller of the two), ``spend`` while what their items in flight may
        still cost holds them (``_refused_spend``), and ``project_busy`` when
        no slot of their project was free at their last try (their interactive
        requests and other members share it; ``limit`` is its cap). With
        ``running``, their items running here.
        """
        running = self._owner_running[owner]
        role_cap = self._owner_cap(owner, cfg)
        project_cap = self._owner_scope_caps.get(owner)
        caps = [
            (cap, why)
            for cap, why in ((role_cap, "plan"), (project_cap, "project"))
            if cap is not None
        ]
        reason: str | None = None
        limit: int | None = None
        if caps and running >= min(caps)[0]:
            limit, reason = min(caps)
        elif self._owner_held.get(owner, 0) > now or (owner in self._owner_probing and running):
            reason = "spend"
        elif self._project_refused(owner, now):
            reason, limit = "project_busy", project_cap
        if reason is None:
            return None
        return {"user_id": owner, "reason": reason, "running": running, "limit": limit}

    def _owner_rooms(self, cfg: BatchConfig) -> dict[str, int]:
        """How many more items of each known owner this process can run now.

        An item in flight counts whether or not it has taken its slot yet, so
        the models claimed one after the other in a round never hand the same
        owner more than their quota between them.
        """
        rooms: dict[str, int] = {}
        for owner in self._owner_roles:
            cap = self._owner_cap(owner, cfg)
            if cap is not None:
                rooms[owner] = max(0, cap - self._owner_running[owner])
        for owner, scope_cap in self._owner_scope_caps.items():
            # The project's slots are shared deployment-wide and with the
            # owner's interactive requests, so this is only an upper bound; a
            # slot refused after all holds the owner for a moment (_attempt).
            room = max(0, scope_cap - self._owner_running[owner])
            rooms[owner] = min(rooms.get(owner, room), room)
        held = self._held_owners()
        for owner in self._owner_probing:
            rooms[owner] = 0 if self._owner_running[owner] else 1
        for owner in held:
            rooms[owner] = 0
        for owner in self._slot_held_owners():
            rooms[owner] = 0
        return rooms

    def _slot_held_owners(self) -> list[str]:
        """The owners with no slot of their quota or project free here a moment ago."""
        now = self._clock()
        for owner in [o for o, until in self._owner_slot_held.items() if until <= now]:
            del self._owner_slot_held[owner]
        for owner in [o for o in self._owner_slot_refused if not self._project_refused(o, now)]:
            del self._owner_slot_refused[owner]
        return list(self._owner_slot_held)

    def _project_refused(self, owner: str, now: float) -> bool:
        """Whether the owner's project refused them a slot within two retries of now.

        A refused item is tried again after ``slot_retry_seconds``, at the
        next round at the latest ``idle_poll_seconds`` on: refused again, the
        time moves on; granted, the refusal is dropped. One try may come late
        (a round busy with other work); past two, nothing of theirs is being
        tried (their batch ended, or their model is full), and the old refusal
        says nothing of why their items wait.
        """
        refused = self._owner_slot_refused.get(owner)
        window = 2 * (self._timings.slot_retry_seconds + self._timings.idle_poll_seconds)
        return refused is not None and now - refused <= window

    def _held_owners(self) -> list[str]:
        """The owners held back here for a moment, moving those whose hold ended to probing."""
        now = self._clock()
        for owner in [o for o, until in self._owner_held.items() if until <= now]:
            del self._owner_held[owner]
            if len(self._owner_probing) >= _MAX_REMEMBERED_OWNERS:
                self._owner_probing.clear()
            self._owner_probing.add(owner)
        return list(self._owner_held)

    def _remember_role(self, owner: str, user_ctx: dict[str, Any]) -> None:
        """Note the role an owner just authenticated with, for the next claim's rooms."""
        role = user_ctx.get("role", "free") or "free"
        self._owner_roles.pop(owner, None)
        self._owner_roles[owner] = (role, bool(user_ctx.get("is_admin", False)))
        scope_caps = [capacity for _scope, _slot, capacity in scope_concurrency_limits(user_ctx)]
        if scope_caps:
            self._owner_scope_caps[owner] = min(scope_caps)
        else:
            self._owner_scope_caps.pop(owner, None)
        if len(self._owner_roles) > _MAX_REMEMBERED_OWNERS:
            # Forget the owner seen longest ago with nothing running here; it
            # is looked up again on its next item.
            for stale in self._owner_roles:
                if not self._owner_running[stale]:
                    del self._owner_roles[stale]
                    self._owner_scope_caps.pop(stale, None)
                    self._owner_slot_refused.pop(stale, None)
                    break

    def _results_full(self, batch_id: str, cfg: BatchConfig) -> bool:
        """Whether the batch's stored responses have used up ``BATCH_MAX_RESULTS_MB_PER_BATCH``."""
        budget = cfg.max_results_per_batch_bytes
        spent = getattr(self._store, "result_budget_spent", None)
        return bool(budget) and spent is not None and spent(batch_id, budget)

    def _owner_at_cap(self, owner: str, cfg: BatchConfig) -> bool:
        """Whether every slot of the owner's batch quota, or project, is taken here, as last known."""
        cap = self._owner_cap(owner, cfg)
        if cap is not None and self._owner_slots[owner] >= cap:
            return True
        scope_cap = self._owner_scope_caps.get(owner)
        return scope_cap is not None and self._owner_slots[owner] >= scope_cap

    def _model_failed(self, model_id: str) -> None:
        streak = self._failure_streak[model_id] + 1
        if streak < self._timings.cooldown_failures:
            self._failure_streak[model_id] = streak
            return
        self._failure_streak.pop(model_id, None)
        until = self._clock() + self._timings.cooldown_seconds
        if until <= self._cooldown_until.get(model_id, 0.0):
            # Held longer already, as its upstream asked when it queued the
            # model: that hold, and the reason shown for it, stand.
            return
        self._cooldown_until[model_id] = until
        self._hold_reasons[model_id] = "failures"
        logger.info(
            "batch: model %s failed %d times in a row; no new claims for %.0fs",
            model_id,
            streak,
            self._timings.cooldown_seconds,
            extra={
                "event": "batch_model_cooldown",
                "model": model_id,
                "consecutive_failures": streak,
                "cooldown_sec": self._timings.cooldown_seconds,
            },
        )

    def _hold_model(self, model_id: str, seconds: float) -> None:
        """Give the model no new claims for ``seconds``: its upstream queued it.

        At most :data:`MAX_MODEL_HOLD_SECONDS`; only a deadline that comes later
        replaces the current one.
        """
        seconds = min(seconds, MAX_MODEL_HOLD_SECONDS)
        until = self._clock() + seconds
        if until <= self._cooldown_until.get(model_id, 0.0):
            return
        self._cooldown_until[model_id] = until
        self._hold_reasons[model_id] = "queued"
        logger.info(
            "batch: model %s is queued for capacity upstream; no new claims for %.0fs",
            model_id,
            seconds,
            extra={"event": "batch_model_queued", "model": model_id, "hold_sec": seconds},
        )

    def _model_succeeded(self, model_id: str) -> None:
        self._failure_streak.pop(model_id, None)
        self._queued_probing.discard(model_id)
        self._queued_since.pop(model_id, None)
        self._queued_last.pop(model_id, None)
        if model_id in self._queued_alerted:
            self._queued_alerted.discard(model_id)
            self._send_queued_alert(model_id, breached=False, waited=0.0)

    def _note_queued(self, model_id: str, alert_hours: int) -> None:
        """Count the model's wait for capacity; alert once if it outlasts ``alert_hours``.

        A wait for a GPU job is normal and says nothing is broken, so each
        "queued" answer alerts nothing. Only a wait longer than an operator
        would expect -- the job cannot be scheduled -- is worth one alert, and
        it resolves when the model serves again. Answers less than
        ``QUEUED_GAP_SECONDS`` apart are one wait; a longer silence (no batch
        work for the model) starts the count again.
        """
        now = self._clock()
        last = self._queued_last.get(model_id)
        if last is None or now - last > QUEUED_GAP_SECONDS:
            self._queued_since[model_id] = now
        self._queued_last[model_id] = now
        waited = now - self._queued_since[model_id]
        if alert_hours <= 0 or waited < alert_hours * 3600 or model_id in self._queued_alerted:
            return
        self._queued_alerted.add(model_id)
        self._send_queued_alert(model_id, breached=True, waited=waited)

    def _send_queued_alert(self, model_id: str, *, breached: bool, waited: float) -> None:
        if self._stopping:
            return
        context = {
            "model": model_id,
            "waiting_hours": round(waited / 3600, 1),
            "detail": "Its upstream has answered 'model queued' (GPU job waiting for a "
            "node) since then; its batch requests are held, not failed, until the "
            "batch window closes (or indefinitely, for a batch with no window).",
        }

        async def send() -> None:
            try:
                await alert_on_transition(
                    key=f"batch_model_queued:{model_id}",
                    breached=breached,
                    severity=AlertSeverity.WARN,
                    title="Batch model waiting for capacity",
                    context=lambda: context,
                    cooldown_sec=QUEUED_ALERT_COOLDOWN_SECONDS,
                    kind="state",
                )
            except Exception:
                logger.exception("batch: queued-model alert for %s failed", model_id)

        task = asyncio.create_task(
            send(), name=f"batch_queued_alert:{model_id}", context=contextvars.Context()
        )
        self._alerts.add(task)
        task.add_done_callback(self._alerts.discard)
        detached_tasks.track(task, name="alert_send")

    def _backoff(self, attempt: int) -> float:
        ceiling = min(
            self._timings.backoff_cap_seconds,
            self._timings.backoff_base_seconds * 2.0 ** min(max(attempt - 1, 0), 32),
        )
        return ceiling / 2 + random.uniform(0, ceiling / 2)

    # -- one item -----------------------------------------------------------------

    async def _run_item(self, entry: _InFlight, item: dict[str, Any]) -> None:
        try:
            await self._attempt(entry, item)
        except Exception:
            # Unless it was handed back already, the item is left running in
            # the store: its lease runs out, it is claimed again, and that
            # claim counts as another attempt.
            logger.exception(
                "batch item %s (batch %s) failed in the worker%s",
                entry.item_id,
                item.get("batch_id"),
                "" if entry.settled else "; left to its lease",
                extra={"event": "batch_item_error", "model": entry.model_id},
            )

    async def _attempt(self, entry: _InFlight, item: dict[str, Any]) -> None:
        cfg = batch_config()
        if not cfg.enabled:
            await self._release(entry)
            return
        attempts = int(item["attempts"])
        if attempts > self._timings.max_attempts:
            # Claimed again after its last attempt never reported back (a
            # crashed worker): give up with the last error there is.
            error = item.get("error") or {
                "code": "upstream_error",
                "message": f"The request did not complete in {self._timings.max_attempts} attempts.",
            }
            await self._complete(
                entry, error=error, status_code=error.get("status"), cost_status="not_billed"
            )
            return

        batch_id = item["batch_id"]
        owner = item["user_id"]
        if self._results_full(batch_id, cfg):
            # The batch's results have used up their budget: whatever this
            # request answered could not be stored, so it does not run.
            budget = cfg.max_results_per_batch_bytes
            await self._complete(
                entry,
                error={
                    "code": "result_too_large",
                    "message": RESULT_BUDGET_SPENT_MESSAGE.format(budget=budget)
                    + "; this request did not run.",
                    "status": 500,
                },
                status_code=500,
                cost_status="not_billed",
            )
            return
        if self._owner_at_cap(entry.user_id, cfg) or entry.user_id in self._slot_held_owners():
            # Every slot of the owner's quota or project is taken here, or was
            # a moment ago: no use looking the owner up only to find that out.
            await self._defer_for_slot(entry)
            return
        if entry.user_id in self._held_owners():
            await self._release(entry, delay=self._timings.spend_retry_seconds)
            return
        try:
            user_ctx = await authenticate_stored_key(
                item.get("key_hash"), getattr(self._services, "operational_store", None)
            )
        except StoredKeyRejected as exc:
            await self._release(entry, delay=self._timings.owner_retry_seconds)
            await self._fail_batch(batch_id, exc.reason)
            return
        except StoredKeyOrganizationSuspended:
            # Not a key that will never work again: a restore undoes the
            # suspension, and the same key then runs the batch. So nothing is
            # failed. Every running batch of the owner waits, and a restore
            # lifts the pause; without one the key is checked again when it
            # ends, a few minutes later.
            await self._release(entry, delay=self._timings.owner_retry_seconds)
            await self._pause_owner(
                owner,
                datetime.now(UTC) + timedelta(seconds=ORGANIZATION_PAUSE_SECONDS),
                "organization suspended",
                kind=PAUSE_ORGANIZATION_SUSPENDED,
            )
            return
        except StoredKeyQuotaExceeded as exc:
            await self._refused_spend(entry, item, exc, getattr(exc, "check", None))
            return
        except Exception:
            logger.warning(
                "batch item %s: owner could not be authenticated; retrying later",
                entry.item_id,
                extra={"event": "batch_owner_auth_unavailable", "user_id": owner},
                exc_info=True,
            )
            await self._release(entry, delay=self._timings.owner_retry_seconds)
            return
        self._remember_role(entry.user_id, user_ctx)

        role = user_ctx.get("role") or "free"
        if not may_use_batch(role, cfg):
            await self._release(entry, delay=self._timings.owner_retry_seconds)
            await self._pause_owner(
                owner,
                datetime.now(UTC) + timedelta(seconds=self._timings.role_pause_seconds),
                f"role {role!r} is below {cfg.min_role!r}",
                kind="role",
            )
            return

        target = item.get("target") or TARGET_CHAT
        # A text completion is judged on the routes that serve one alone.
        text = target == TARGET_COMPLETIONS
        if target != TARGET_EMBEDDINGS and batch_route_paused(
            self._services, entry.model_id, text=text
        ):
            # Its only batch routes are lab routes an administrator switched
            # off: not a failure of the item or the model. It goes back, its
            # attempt unspent, to wait for a machine to be switched back on;
            # the model is neither held nor counted as failing.
            await self._release(entry, delay=BATCH_PAUSED_RETRY_SECONDS)
            return
        if not batch_route_available(
            self._services, entry.model_id, embeddings=target == TARGET_EMBEDDINGS, text=text
        ):
            # No route of the model may serve batch work any more (an admin
            # changed it since the batch was created). Failed, with the reason a
            # new batch is refused for, rather than queued for a route that
            # never comes: for a text completion on a model that batch work may
            # still use, that none of those routes serves one.
            message = batch_route_refusal(entry.model_id)
            if text and (
                batch_route_available(self._services, entry.model_id)
                or batch_route_paused(self._services, entry.model_id)
            ):
                router = getattr(self._services, "router", None)
                route = resolve_readonly_model_view(self._services, entry.model_id, router)
                if route is None:
                    route = (getattr(router, "routes", None) or {}).get(entry.model_id)
                message = text_completion_refusal(entry.model_id, chat=not completion_model(route))
            await self._complete(
                entry,
                error={
                    "code": BATCH_ROUTE_UNAVAILABLE,
                    "message": message,
                    "status": 400,
                },
                status_code=400,
                cost_status="not_billed",
            )
            return
        dispatch_body = self._dispatch_body(item, entry, target)
        give_back = await self._take_user_slot(user_ctx, entry.model_id, owner=entry.user_id)
        if give_back is None:
            # No slot of the owner's quota, or of their project's cap (which
            # their interactive requests share), is free: their other items
            # wait, unclaimed and not looked up, until one may have ended.
            self._owner_slot_held[entry.user_id] = self._clock() + self._timings.slot_retry_seconds
            await self._defer_for_slot(entry)
            return
        self._owner_slot_refused.pop(entry.user_id, None)
        reservation = None
        try:
            # Admitted against the owner's quotas and the key's budgets in one
            # step with the reservation of its estimated cost, counting the
            # owner's other requests in flight (interactive ones too): the
            # check in authenticate_stored_key may since have been overtaken.
            check = spend_check_of(user_ctx)
            if check is not None:
                try:
                    reservation, refusal = await check.reserve(
                        self._estimated_cost(dispatch_body, entry.model_id, target),
                        operation="batch",
                    )
                except (DatabaseBusyError, AccountErased):
                    # The shared admission could not be made (the database did
                    # not answer in time) or the owner was erased meanwhile:
                    # nothing ran, the item is tried again later.
                    logger.warning(
                        "batch item %s: spend admission unavailable; retrying later",
                        entry.item_id,
                        extra={"event": "batch_spend_admission_unavailable"},
                        exc_info=True,
                    )
                    await self._release(entry, delay=self._timings.owner_retry_seconds)
                    return
                if refusal is not None:
                    await self._refused_spend(
                        entry, item, stored_key_quota_exceeded(refusal), check
                    )
                    return
            # Admitted: an owner whose hold ended may have their items again.
            self._owner_probing.discard(entry.user_id)
            marked = await self._store.mark_dispatched(
                item_id=entry.item_id, worker_id=self._worker_id, attempt=entry.attempt
            )
            if not marked:
                # The claim is gone (its lease was taken over, or the batch
                # deleted): nothing to run, nothing to record.
                entry.settled = True
                return
            entry.dispatched = True
            # A shared reservation rides into the attempt's request scope, so
            # the costs it records are settled with it.
            shared = (
                {"spend_reservation": reservation}
                if getattr(reservation, "charge", None) is not None
                else {}
            )
            result = await dispatch_item(
                app=self._app,
                services=self._services,
                user_ctx=user_ctx,
                body=dispatch_body,
                batch_id=batch_id,
                target=target,
                item_id=entry.item_id,
                attempt=entry.attempt,
                protocol_profile=item.get("protocol_profile"),
                timeout_s=self._timings.attempt_timeout_seconds,
                more_queued=entry.more_queued,
                **shared,
            )
        finally:
            # The item's real cost, if any, is recorded by now. An attempt
            # whose charge could not be told is recorded as such by the batch
            # itself (``cost_status``); its reservation is given back either way.
            if reservation is not None:
                reservation.release()
            give_back()
        await self._settle(entry, result, attempts, cfg)

    async def _refused_spend(
        self,
        entry: _InFlight,
        item: dict[str, Any],
        exc: StoredKeyQuotaExceeded,
        check: SpendCheck | None,
    ) -> None:
        """Hand back an item a cost limit refused, and hold back what the refusal covers.

        A refusal counts the requests in flight (each holds a reservation of
        its estimated cost while it runs) and costs not written yet, besides
        what the database holds. When the database alone still leaves room,
        the limit is not spent: the owner's items wait here for
        ``spend_retry_seconds``, until what is in flight has ended, instead of
        pausing every batch of the owner until the limit renews; then one item
        of theirs is tried before the rest. Refused again on what the database
        holds, they pause as a spent limit does.
        """
        if check is not None and dataclasses.replace(check, ledger=None).refusal() is None:
            logger.debug(
                "batch item %s: refused only by what is in flight; retrying shortly",
                entry.item_id,
            )
            self._owner_probing.discard(entry.user_id)
            self._owner_held[entry.user_id] = self._clock() + self._timings.spend_retry_seconds
            await self._release(entry, delay=self._timings.spend_retry_seconds)
            return
        self._owner_probing.discard(entry.user_id)
        await self._defer_for_spent_limit(entry, item, exc)

    async def _defer_for_spent_limit(
        self, entry: _InFlight, item: dict[str, Any], exc: StoredKeyQuotaExceeded
    ) -> None:
        """Hand the item back and pause what the spent limit covers."""
        owner = item["user_id"]
        await self._release(entry, delay=self._timings.owner_retry_seconds)
        # Every spent limit is checked again within the recheck interval, so one
        # raised mid-window takes effect. The daily quota was held until it
        # renewed at midnight UTC, however far it was raised meanwhile, while
        # the console told its owner the batches resume once it is raised.
        until = min(
            exc.reset_at,
            datetime.now(UTC) + timedelta(seconds=self._timings.budget_recheck_seconds),
        )
        if exc.scope == "account" and exc.window == "day":
            await self._pause_owner(owner, until, "daily cost quota spent", kind="quota")
            return
        if exc.scope == "account":
            await self._pause_owner(owner, until, "monthly cost quota spent", kind="monthly_quota")
            return
        if exc.scope == "organization":
            # The owner's organization has no room left this month: every
            # batch of the owner waits, as for the owner's own monthly quota,
            # and under the same kind, which the console already explains.
            await self._pause_owner(
                owner, until, "organization monthly limit reached", kind="monthly_quota"
            )
            return
        # Only this key's batches: the account's other keys still have
        # budget, and their batches keep running.
        await self._pause_owner(
            owner,
            until,
            f"{'Project' if exc.scope == 'project' else 'API key'} {'daily' if exc.window == 'day' else 'monthly'} budget spent",
            kind=f"{exc.scope}_budget",
            key_hash=item.get("key_hash"),
        )

    def _estimated_cost(self, body: Any, model_id: str, target: str) -> float:
        """What the item may cost, reserved while it runs: its own estimate, not the minimum.

        Estimated as an interactive request to its target's API is
        (:func:`~serving.servers.concurrency.request_cost_estimate`), from the
        body the attempt sends, JSON-encoded, and the model it is pinned to:
        the output it allows is read from the fields that API reads and no other
        (:data:`~serving.servers.concurrency.OUTPUT_LIMIT_FIELDS`, by the
        target's name). The flat minimum for a body that cannot be encoded.
        Reserved at the flat minimum alone, an owner's items that may each
        cost dollars would all run together on the cents a limit has left.

        The encoding escapes characters beyond ASCII (six bytes each, twelve
        for an emoji) on purpose: CJK text and emoji can make a token or more
        a character, which a token for every four of their UTF-8 bytes (three
        or four) would fall short of. An estimate that falls short lets
        concurrent items spend past a limit; one that runs over only makes
        them take turns near it.
        """
        try:
            raw = json.dumps(body).encode()
        except Exception:
            raw = None
        router = getattr(self._services, "router", None)
        view_lookup = _make_model_view_lookup(self._services, router)
        embeddings = (
            None if view_lookup is not None else getattr(self._services, "embedding_adapters", None)
        )
        return request_cost_estimate(
            raw,
            body,
            [model_id],
            surface=target,
            router=router,
            embedding_adapters=embeddings,
            model_view_lookup=view_lookup,
        )

    def _dispatch_body(self, item: dict[str, Any], entry: _InFlight, target: str) -> Any:
        """The body to run: the stored one, its model pinned to the admitted canonical id.

        The claim and deployment-wide cap are keyed by the canonical model
        admitted when the batch was created. The caller's saved alias is never
        resolved again at execution time: an admin may have remapped it
        meanwhile, which would otherwise run model B while consuming model A's
        capacity. Copied so retrieval still returns the body as the caller
        sent it.
        """
        body = item.get("request")
        if not isinstance(body, dict):
            return body
        # Every target, embeddings included: a model gone from the registry
        # fails as unavailable rather than letting its old alias pick another.
        return {**body, "model": entry.model_id}

    async def _take_user_slot(
        self, user_ctx: dict[str, Any], model: str, *, owner: str = ""
    ) -> Callable[[], None] | None:
        """Take a slot of the owner's batch quota; return how to give it back.

        The quota is the owner's role's ``BATCH_ROLE_CONCURRENCY_<ROLE>``, held
        across every model. ``None`` when the owner has none free. *model* only
        labels the deferral in the logs; *owner* is the batch's owner, whose
        slots held here the next claim's rooms count.
        """
        user_id = str(user_ctx.get("user_id") or "")
        granted, _limit, _role = await self._role_slots.try_acquire(
            user_id,
            user_ctx.get("role", "free") or "free",
            bool(user_ctx.get("is_admin", False)),
        )
        if not granted:
            return None
        self._owner_slots[owner] += 1

        scoped_limiter = getattr(self._services, "user_concurrency_limiter", None)
        acquired_scopes: list[str] = []

        def give_back() -> None:
            self._owner_slots[owner] -= 1
            if self._owner_slots[owner] <= 0:
                del self._owner_slots[owner]
            for slot in reversed(acquired_scopes):
                try:
                    scoped_limiter.release(slot)
                except Exception:
                    logger.exception(
                        "batch: releasing a scoped concurrency slot failed",
                        extra={
                            "event": "batch_slot_release_failed",
                            "user_id": user_ctx.get("user_id"),
                            "model": model,
                        },
                    )
            # Given back whatever happened to the scoped slots: a leaked role
            # slot would hold one of the owner's batch slots for good.
            try:
                self._role_slots.release(user_id)
            except Exception:
                logger.exception(
                    "batch: releasing a batch quota slot failed",
                    extra={
                        "event": "batch_slot_release_failed",
                        "user_id": user_ctx.get("user_id"),
                        "model": model,
                    },
                )

        try:
            if scoped_limiter is not None:
                for _scope, slot, capacity in scope_concurrency_limits(user_ctx):
                    granted, _, _ = await scoped_limiter.try_acquire(
                        slot,
                        user_ctx.get("role") or "free",
                        bool(user_ctx.get("is_admin", False)),
                        capacity,
                    )
                    if not granted:
                        give_back()
                        # Their project's slots are all taken, interactive
                        # requests and other members' included: the console
                        # says so until one is granted (_owner_hold).
                        self._owner_slot_refused[owner] = self._clock()
                        return None
                    acquired_scopes.append(slot)
        except BaseException:
            give_back()
            raise
        return give_back

    async def _settle(
        self, entry: _InFlight, result: DispatchResult, attempts: int, cfg: BatchConfig
    ) -> None:
        if result.error is None:
            self._model_succeeded(entry.model_id)
            await self._complete(
                entry,
                response=result.response,
                status_code=result.status_code,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                cost_usd=result.cost_usd,
                request_id=result.request_id,
                usage=result.usage,
                cost_status=result.cost_status,
                max_result_bytes=cfg.max_result_bytes,
                cached_tokens=result.cached_tokens,
                max_batch_result_bytes=cfg.max_results_per_batch_bytes or None,
            )
            return
        if result.paused:
            # Its lab routes were switched off after the check in _attempt: the
            # item goes back as it would have there, the model neither held nor
            # counted as failing.
            await self._release(entry, delay=result.requeue_after or BATCH_PAUSED_RETRY_SECONDS)
            return
        requeue = result.requeue_after
        if requeue is not None:
            # The model is queued for capacity on its upstream: not a failure of
            # the model or of the item. The item goes back without spending its
            # attempt, and the model gets no new claims until it may be ready,
            # rather than every slot of its cap asking again at once. Nor when the
            # hold ends: one item asks, and the rest of the cap is claimed once
            # the model serves one. Each "queued" answer is an api_logs row and a
            # batch_attempts row, and a model waiting all night for a GPU job
            # otherwise wrote its whole cap of both every couple of minutes
            # (2026-11-12: 720k of each in a day, against 15k items served).
            # As with a retry, once the next try would start after the window
            # closes the item fails now with this answer instead.
            self._hold_model(entry.model_id, requeue)
            self._queued_probing.add(entry.model_id)
            self._note_queued(entry.model_id, cfg.queued_alert_hours)
            retry_at = datetime.now(UTC) + timedelta(seconds=requeue)
            if entry.expires_at is None or retry_at < entry.expires_at:
                await self._release(entry, delay=requeue)
                return
        elif result.timed_out:
            # Ran out of time: a generation running past every limit, which a
            # retry only repeats on the same GPU. The item fails now, and the
            # model is not cooled down for it: one runaway request says nothing
            # about the model's health, and it stops claiming work the model
            # could serve.
            pass
        elif result.retryable:
            # Only a failure that may pass says anything about the model; a
            # caller's own error (4xx) is no reason to slow it down for others.
            self._model_failed(entry.model_id)
            delay = self._backoff(attempts)
            next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay)
            # Retried while the window is open; once the next try would start
            # after it closes, the item fails now with this error rather than
            # waiting to expire as though it had never run.
            in_window = entry.expires_at is None or next_attempt_at < entry.expires_at
            if attempts < self._timings.max_attempts and in_window:
                logger.debug(
                    "batch item %s: attempt %d failed (%s); retrying in %.1fs",
                    entry.item_id,
                    attempts,
                    result.error.get("code"),
                    delay,
                )
                await self._store.retry_item(
                    item_id=entry.item_id,
                    worker_id=self._worker_id,
                    attempt=entry.attempt,
                    next_attempt_at=next_attempt_at,
                    error=result.error,
                    cost_usd=result.cost_usd,
                    cost_status=result.cost_status,
                    status_code=result.status_code,
                    request_id=result.request_id,
                    usage=result.usage,
                )
                entry.settled = True
                return
        await self._complete(
            entry,
            error=result.error,
            status_code=result.status_code,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_usd=result.cost_usd,
            request_id=result.request_id,
            usage=result.usage,
            cost_status=result.cost_status,
            cached_tokens=result.cached_tokens,
        )

    # -- store transitions ------------------------------------------------------

    async def _complete(
        self,
        entry: _InFlight,
        *,
        response: EncodedResponse | None = None,
        error: dict[str, Any] | None = None,
        status_code: int | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        cost_usd: float | None = None,
        request_id: str | None = None,
        usage: dict[str, Any] | None = None,
        cost_status: str | None = None,
        max_result_bytes: int | None = None,
        cached_tokens: int | None = None,
        max_batch_result_bytes: int | None = None,
    ) -> None:
        """Record the item's final outcome.

        Retried briefly on a store error: the request has been served (and
        perhaps billed), and losing the write would leave the item to its lease
        and run it again. A retry that finds its first try committed changes
        nothing (the write is guarded on this claim).
        """
        for delay in (*self._timings.record_retry_seconds, None):
            try:
                recorded = await self._store.complete_item(
                    item_id=entry.item_id,
                    worker_id=self._worker_id,
                    attempt=entry.attempt,
                    response=response,
                    error=error,
                    status_code=status_code,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    request_id=request_id,
                    usage=usage,
                    cost_status=cost_status,
                    max_result_bytes=max_result_bytes,
                    cached_tokens=cached_tokens,
                    max_batch_result_bytes=max_batch_result_bytes,
                )
            except Exception:
                if delay is None:
                    raise
                logger.warning(
                    "batch item %s: recording its result failed; retrying",
                    entry.item_id,
                    extra={"event": "batch_complete_retry"},
                    exc_info=True,
                )
                await asyncio.sleep(delay)
                continue
            entry.settled = True
            logger.debug(
                "batch item %s: %s on attempt %d%s",
                entry.item_id,
                "completed" if error is None else f"failed ({error.get('code')})",
                entry.attempt,
                "" if recorded else " (no longer this worker's; not recorded)",
            )
            return

    async def _release(
        self, entry: _InFlight, *, delay: float | None = None, dispatched: bool = False
    ) -> None:
        """Hand the item back to the queue without using up its attempt.

        With a *delay* the item waits; so does whatever held it back, and its
        end does not wake the loop (see :meth:`_forget`).
        """
        entry.deferred = delay is not None
        await self._store.release_item(
            item_id=entry.item_id,
            worker_id=self._worker_id,
            attempt=entry.attempt,
            next_attempt_at=(
                datetime.now(UTC) + timedelta(seconds=delay) if delay is not None else None
            ),
            dispatched=dispatched,
        )
        entry.settled = True

    async def _defer_for_slot(self, entry: _InFlight) -> None:
        """Hand back an item whose owner has no batch quota slot free here."""
        logger.debug("batch item %s: owner at concurrency limit; deferred", entry.item_id)
        await self._release(entry, delay=self._timings.slot_retry_seconds)

    async def _fail_batch(self, batch_id: str, reason: str) -> None:
        failed = await self._store.fail_batch(
            batch_id,
            {
                "code": "owner_unauthorized",
                "message": f"The batch's API key no longer authenticates its owner: {reason}.",
            },
        )
        if failed:
            logger.info(
                "batch %s failed: its owner is no longer authorized (%s)",
                batch_id,
                reason,
                extra={"event": "batch_owner_unauthorized", "reason": reason},
            )

    async def _pause_owner(
        self,
        user_id: str,
        until: datetime,
        reason: str,
        *,
        kind: str,
        key_hash: str | None = None,
    ) -> None:
        paused = (
            await self._store.pause_user_batches(user_id, until, kind, key_hash=key_hash)
            if key_hash is not None
            else await self._store.pause_user_batches(user_id, until, kind)
        )
        logger.info(
            "batch: paused %d batch(es) of user %s until %s: %s",
            paused,
            user_id,
            until.isoformat(),
            reason,
            extra={"event": "batch_owner_paused", "user_id": user_id, "reason": reason},
        )
