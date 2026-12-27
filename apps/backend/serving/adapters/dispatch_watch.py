"""What the serving layer tells a dispatch's first-token watch.

``FixedRouter`` pushes a report around every attempt, as
``req_ctx.UPSTREAM_DISPATCH_WATCH``: it counts the attempt's prefill lease
against other callers only once the request has left the gateway, and passes
each report on to a first-token watch (``routing.engine_wait.FirstTokenWatch``)
around a streaming attempt it would offload if the engine did not start
answering in time. The router sees only what the attempt yields; these report
what only the serving layer knows:

- :func:`report_queued` and :func:`report_sent` -- the outbound limiter
  (``upstream_limiter``) is making the request wait for a slot, or has given it
  one, so the engine's wait starts when the request leaves the gateway.
- :func:`report_first_token` -- a streaming adapter has read the first output of
  the upstream's answer, before anything it does with that output can hold it
  back from the router.

The first-token report also gives up the dispatch's place in line for a local
engine, so the next held request can go: through the outbound slot the adapter
passes in (``upstream_limiter.UpstreamSlot.first_token``), and through the
queue-wait offload's per-request hold (``upstream_limiter.EngineHold``,
``req_ctx.UPSTREAM_ENGINE_HOLD``). They hold the same place, given up once.

Each is a no-op when the dispatch has no watch, hold or place, and a failing one
is logged and ignored: they only refine routing, and must never cost a request
its slot or its answer.

:func:`report_sent` also marks the handler's :class:`DispatchRecord`
(``req_ctx.UPSTREAM_DISPATCH_RECORD``), which a handler pushes around each
upstream call: a call a cancellation cuts short is billed only once it left the
gateway. More reports reach the record alone, for billing a stream cut off
before the upstream reported its usage:

- :func:`report_hidden_reasoning` -- a streaming adapter read reasoning the
  stream does not show as text: an Anthropic ``thinking`` or
  ``redacted_thinking`` block, or an answer that starts with no reasoning text
  although the request it sent has the upstream reason. It reports with it the
  most output it let the upstream generate, as it sent the request.
- :func:`report_usage` -- a streaming adapter read the upstream's usage so far,
  before the frame it came with reaches the client.
- :func:`report_withheld_output` -- a stream processor removed text the
  upstream generated before it could reach the client (the ``<think>`` blocks
  ``ThinkBlockProcessor`` strips).

A hedged race runs two attempts side by side and relays one. It scopes each
leg's reports with :func:`attempt`, and tells the record which leg it relays
(:func:`report_attempt_relayed`) and which ended unrelayed
(:func:`report_attempt_ended`), so a cut-off stream is billed for the attempt
whose answer the client read.
"""

from __future__ import annotations

import asyncio
import math
import time
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from serving.adapters import attempt_context
from serving.config.app_config import config_value
from serving.stream import StreamText
from serving.utils import context as req_ctx
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from serving.adapters.upstream_limiter import UpstreamSlot

logger = get_logger(__name__)

__all__ = [
    "DECODE_TIME_BOUND",
    "DEFAULT_HIDDEN_REASONING_RATE",
    "HIDDEN_REASONING_RATE_SETTING",
    "NO_FLOOR",
    "OUTPUT_CAP_BOUND",
    "Attempt",
    "DispatchRecord",
    "OutputFloor",
    "attempt",
    "hidden_reasoning_rate",
    "report_attempt_ended",
    "report_attempt_relayed",
    "report_first_token",
    "report_hidden_reasoning",
    "report_queued",
    "report_sent",
    "report_usage",
    "report_withheld_output",
]

#: The setting that names the fastest an upstream is assumed to generate output
#: it does not show, in tokens a second (:func:`hidden_reasoning_rate`).
HIDDEN_REASONING_RATE_SETTING = "HIDDEN_REASONING_TOKENS_PER_SECOND"
#: Its default, set high: public measurements put the hosted models that hide
#: their reasoning under about 1000 output tokens a second for one stream, most
#: at a few hundred. A route on faster hardware needs it raised.
DEFAULT_HIDDEN_REASONING_RATE = 2000

#: :attr:`OutputFloor.bound` when the output cap the request was sent with set
#: the floor.
OUTPUT_CAP_BOUND = "output_cap"
#: :attr:`OutputFloor.bound` when the time the attempt had been running set it.
DECODE_TIME_BOUND = "decode_time"

# The attempt the reports made in this context belong to (:func:`attempt`).
# Unset, an attempt is the task it runs in.
_ATTEMPT: ContextVar[object | None] = ContextVar("upstream_dispatch_attempt", default=None)


@dataclass(frozen=True)
class OutputFloor:
    """The least output a cut-off stream is billed, and what set it.

    ``bound`` is :data:`OUTPUT_CAP_BOUND` or :data:`DECODE_TIME_BOUND`, and
    ``None`` with no floor (``tokens`` 0).
    """

    tokens: int
    bound: str | None


#: No floor: no stream reported reasoning it does not show, with a cap.
NO_FLOOR = OutputFloor(0, None)


class Attempt:
    """One upstream call of a request that runs beside another: a leg of a hedged race.

    Only its identity matters: reports made inside :func:`attempt` with it are
    kept for it, whichever task makes them.
    """

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return f"Attempt({self.name!r})"


@contextmanager
def attempt(key: object) -> Iterator[None]:
    """Count every report made inside, and in tasks created inside, as attempt *key*'s.

    Without it an attempt is the task it runs in. A hedged race reads each leg
    one step at a time, each step in a task of its own, and then reads the
    winner in the task that reads the race: it creates each step's task, and
    awaits each of the winner's steps, inside its leg's scope. Never hold the
    scope across a ``yield``: a generator's next step may run in another task.
    """
    token = _ATTEMPT.set(key)
    try:
        yield
    finally:
        _ATTEMPT.reset(token)


def hidden_reasoning_rate() -> float:
    """The fastest an upstream is assumed to generate output it does not show, in tokens a second.

    ``HIDDEN_REASONING_TOKENS_PER_SECOND``, read each time a cut-off stream is
    billed, so a change applies to the next one. A value that is not a
    positive number reads as the default.
    """
    raw = config_value(HIDDEN_REASONING_RATE_SETTING, str(DEFAULT_HIDDEN_REASONING_RATE))
    try:
        rate = float(raw or "")
    except (TypeError, ValueError):
        return float(DEFAULT_HIDDEN_REASONING_RATE)
    if not math.isfinite(rate) or rate <= 0:
        return float(DEFAULT_HIDDEN_REASONING_RATE)
    return rate


def report_queued() -> None:
    """Tell the watch, and the dispatch record, the request is about to wait for a slot."""
    _tell("on_queued")
    _tell("on_queued", key=req_ctx.UPSTREAM_DISPATCH_RECORD)


class _AttemptState:
    """What one attempt reported: when it was sent, and what its stream said of its answer."""

    __slots__ = (
        "cancelled_prompt",
        "hidden",
        "hidden_cap",
        "sent_at",
        "usage",
        "usage_order",
        "withheld",
    )

    def __init__(self, sent_at: float | None) -> None:
        self.sent_at = sent_at
        self.cancelled_prompt: dict[str, Any] | None = None
        self.hidden = False
        # The output cap the attempt was sent with, once it reasoned out of sight.
        self.hidden_cap = 0
        self.usage: dict[str, Any] | None = None
        self.usage_order = 0
        self.withheld: StreamText | None = None


class DispatchRecord:
    """Whether a handler's upstream call has been sent, and what its stream reported.

    :attr:`sent` turns true when the outbound limiter gives the call its slot,
    right before the request leaves the gateway; before that the upstream has
    not seen it. An attempt that then waits for another slot -- a key rotation,
    or a fallback after a failed attempt, which nobody charges for -- is off the
    wire again. ``provider`` is the label of the route the router was
    dispatching to when the request was last sent (``req_ctx.PROVIDER``, which
    it pushes around each attempt), so a call cut off before it answered can be
    priced.

    Attempts are told apart by the task they run in, or by the key a hedged
    race scopes each leg with (:func:`attempt`), so the race's two legs count
    separately. What a stream reports about its answer is kept for its attempt,
    and forgotten when the attempt waits for a slot or is sent again: a
    fallback answers afresh. The race tells the record which leg it relays
    (:meth:`on_attempt_relayed`), which forgets every other attempt, and which
    leg ended unrelayed (:meth:`on_attempt_ended`), whose later reports are
    ignored. What the record reports -- :attr:`hidden_reasoning`,
    :attr:`reported_usage`, :attr:`withheld_output`, :meth:`output_floor` --
    is then the relayed attempt's; before a race is decided, the most any of
    its legs reported. It matters only once the call was :attr:`sent`.

    Args:
        clock: Seconds on a monotonic clock, for how long an attempt has been
            running when a cut-off stream is billed (:meth:`output_floor`).
        capture_cancelled_prompt: Save the wire input for a cancelled Messages retry.
    """

    __slots__ = (
        "_attempts",
        "_clock",
        "_ended",
        "_reports",
        "capture_cancelled_prompt",
        "provider",
    )

    def __init__(
        self, *, clock: Callable[[], float] = time.monotonic, capture_cancelled_prompt: bool = False
    ) -> None:
        """Start unsent."""
        self._clock = clock
        self.capture_cancelled_prompt = capture_cancelled_prompt
        self._attempts: dict[object, _AttemptState] = {}
        # Hedged legs that ended unrelayed; what they report later is ignored.
        self._ended: set[object] = set()
        # Orders the usage reports, so the latest one can be found.
        self._reports = 0
        self.provider: str | None = None

    @property
    def sent(self) -> bool:
        """Whether an attempt of the call has been sent and not given up its place since."""
        return any(state.sent_at is not None for state in self._attempts.values())

    def take_cancelled_prompt(self) -> dict[str, Any] | None:
        """Release the wire input so copied contexts cannot keep a prompt alive."""
        prompt = None
        for state in self._attempts.values():
            if state.cancelled_prompt is not None:
                prompt, state.cancelled_prompt = state.cancelled_prompt, None
        return prompt

    def on_cancelled_prompt(self, payload: dict[str, Any]) -> None:
        """Keep only the fields needed for input accounting on a cancelled send."""
        state = self._attempts.get(_attempt())
        if self.capture_cancelled_prompt and state is not None and state.sent_at is not None:
            state.cancelled_prompt = {
                key: payload[key]
                for key in ("messages", "tools", "response_format")
                if key in payload
            }

    @property
    def hidden_reasoning(self) -> bool:
        """Whether a stream of the call reported reasoning it does not show."""
        return any(state.hidden for state in self._attempts.values())

    @property
    def reported_usage(self) -> dict[str, Any] | None:
        """The usage a stream of the call reported last, OpenAI-shaped; None without one."""
        latest: _AttemptState | None = None
        for state in self._attempts.values():
            if state.usage is not None and (
                latest is None or state.usage_order > latest.usage_order
            ):
                latest = state
        return latest.usage if latest is not None else None

    @property
    def withheld_output(self) -> str:
        """Generated text a stream processor kept from the client; ``""`` without any.

        While a hedged race is undecided, the longest a leg reported.
        """
        texts = [state.withheld.text for state in self._attempts.values() if state.withheld]
        return max(texts, key=len, default="")

    def output_floor(self, tokens_per_second: float) -> OutputFloor:
        """The least output a cut-off stream that reasoned out of sight is billed.

        For an attempt that reported such reasoning: the output cap it was sent
        with, or, when less, as much as it can have generated since it was sent
        at *tokens_per_second*, rounded up. Without a time to start from, or a
        usable rate, the cap. :data:`NO_FLOOR` when no attempt reported hidden
        reasoning with a cap; while a hedged race is undecided, the largest
        floor of its legs.
        """
        usable_rate = (
            isinstance(tokens_per_second, (int, float))
            and not isinstance(tokens_per_second, bool)
            and math.isfinite(tokens_per_second)
            and tokens_per_second > 0
        )
        now = self._clock()
        floor = NO_FLOOR
        for state in self._attempts.values():
            if not state.hidden or state.hidden_cap <= 0:
                continue
            candidate = OutputFloor(state.hidden_cap, OUTPUT_CAP_BOUND)
            if usable_rate and state.sent_at is not None:
                elapsed = max(0.0, now - state.sent_at)
                by_time = math.ceil(elapsed * tokens_per_second)
                if by_time < state.hidden_cap:
                    candidate = OutputFloor(by_time, DECODE_TIME_BOUND)
            if candidate.tokens > floor.tokens:
                floor = candidate
        return floor

    def on_queued(self) -> None:
        """This attempt waits for an outbound slot: what it sent before has ended."""
        key = _attempt()
        if key not in self._ended:
            self._attempts.pop(key, None)

    def on_sent(self) -> None:
        """This attempt holds its slot and is about to be sent."""
        key = _attempt()
        if key in self._ended:
            return
        self._attempts.pop(key, None)
        self._attempts[key] = _AttemptState(self._clock())
        provider = attempt_context.resolve_attempt_field(
            "provider",
            lambda: req_ctx.get().get(req_ctx.PROVIDER),
        )
        if not isinstance(provider, str) or provider in ("", req_ctx.ROUTER_PROVIDER_SENTINEL):
            provider = req_ctx.get().get(req_ctx.PROVIDER)
        if isinstance(provider, str) and provider not in ("", req_ctx.ROUTER_PROVIDER_SENTINEL):
            self.provider = provider

    def on_hidden_reasoning(self, output_cap: int) -> None:
        """The stream this attempt reads reasons out of sight, and may generate *output_cap* tokens.

        A cap that is not a positive int counts as 0: the reasoning is recorded,
        but no floor is known for it. A later report never lowers the cap.
        """
        state = self._state()
        if state is None:
            return
        valid = isinstance(output_cap, int) and not isinstance(output_cap, bool)
        state.hidden = True
        state.hidden_cap = max(output_cap if valid and output_cap > 0 else 0, state.hidden_cap)

    def on_usage(self, usage: dict[str, Any]) -> None:
        """The stream this attempt reads reported its usage so far."""
        state = self._state()
        if state is None:
            return
        self._reports += 1
        state.usage = dict(usage)
        state.usage_order = self._reports

    def on_withheld_output(self, text: str) -> None:
        """A processor kept *text*, which the upstream generated, from this attempt's client."""
        if not isinstance(text, str) or not text:
            return
        state = self._state()
        if state is None:
            return
        if state.withheld is None:
            state.withheld = StreamText()
        state.withheld.append(text)

    def on_attempt_relayed(self, leg: object) -> None:
        """The answer of attempt *leg* is the one relayed: every other attempt so far has ended."""
        for other in [other for other in self._attempts if other is not leg]:
            del self._attempts[other]

    def on_attempt_ended(self, leg: object) -> None:
        """Attempt *leg* ended and its answer is not relayed: forget it, now and later."""
        self._attempts.pop(leg, None)
        self._ended.add(leg)

    def _state(self) -> _AttemptState | None:
        key = _attempt()
        if key in self._ended:
            return None
        state = self._attempts.get(key)
        if state is None:
            # Reported before it was sent, or on a path no limiter marks.
            state = self._attempts[key] = _AttemptState(None)
        return state


def report_sent() -> None:
    """Tell the watch, and the dispatch record, the request holds a slot and is about to be sent."""
    _tell("on_sent")
    _tell("on_sent", key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def report_first_token(slot: UpstreamSlot | None = None) -> None:
    """Tell the watch, and the engine hold, that the upstream has started answering.

    Call it once, at the first frame carrying generated output -- text,
    reasoning, or any part of a tool call -- as read from the upstream, before a
    processor or accumulator can hold that output back.

    Args:
        slot: The outbound slot the adapter holds for this request. Its place
            in line for a local engine is given up here, so the engine's next
            held request can go while this one streams; without it the place is
            held until the slot is released, at the end of the generation.
    """
    _tell("on_first_token")
    _tell("on_first_token", key=req_ctx.UPSTREAM_ENGINE_HOLD)
    if slot is None:
        return
    try:
        slot.first_token()
    except Exception:
        logger.error(
            "upstream_dispatch_watch_failed",
            exc_info=True,
            extra={
                "event": "upstream_dispatch_watch_failed",
                "hook": "first_token",
                "target": "slot",
            },
        )


def report_hidden_reasoning(output_cap: int) -> None:
    """Tell the dispatch record the upstream reasons in a way the stream does not show.

    Call it from a streaming adapter at the frame that shows it: a
    ``thinking`` or ``redacted_thinking`` block, or an answer that starts with
    no reasoning text although the request the adapter sent has the upstream
    reason. *output_cap* is the most output the request as sent lets the
    upstream generate (``tokens.dispatched_output_cap``), never a number read
    from the client's body, which no upstream need have seen. A stream cut off
    before the upstream reported its usage is then billed at least that, or
    what the upstream can have generated in the time it ran, when less
    (:meth:`DispatchRecord.output_floor`), not just the text it relayed.
    """
    _tell("on_hidden_reasoning", output_cap, key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def report_usage(usage: dict[str, Any]) -> None:
    """Tell the dispatch record the usage the upstream has reported so far.

    OpenAI-shaped (``prompt_tokens``, ``completion_tokens``, ``total_tokens``
    and, when reported, ``reasoning_tokens``, ``cache_read_tokens`` and
    ``cache_write_tokens``), with the upstream's own counts only. Leave
    ``completion_tokens`` out while the upstream has not counted its output: a
    stream cut off then is billed the prompt reported and an estimate of the
    output. Call it before the frame the usage came with is passed on, so a
    stream cut off after that frame is billed those counts.
    """
    _tell("on_usage", usage, key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def report_withheld_output(text: str) -> None:
    """Tell the dispatch record a processor kept *text*, which the upstream generated, from the client.

    The upstream bills it as output, but the handler never relays it, so a
    stream cut off before the upstream reported its usage counts it with the
    text it relayed. Call it before the processor's output for the same frame
    is passed on.
    """
    _tell("on_withheld_output", text, key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def report_attempt_relayed(leg: object) -> None:
    """Tell the dispatch record the answer of attempt *leg* is the one the client reads."""
    _tell("on_attempt_relayed", leg, key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def report_attempt_ended(leg: object) -> None:
    """Tell the dispatch record attempt *leg* ended and its answer is not relayed."""
    _tell("on_attempt_ended", leg, key=req_ctx.UPSTREAM_DISPATCH_RECORD)


def _attempt() -> object:
    """The attempt a report belongs to: its :func:`attempt` scope, or its task (None outside one)."""
    scoped = _ATTEMPT.get()
    if scoped is not None:
        return scoped
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    # Weak: the task's context holds the record, and what checks the request before each
    # send. Together they would keep the request until a full garbage collection.
    return None if task is None else weakref.ref(task)


_ATTEMPT_FIELD_BY_KEY = {
    req_ctx.UPSTREAM_DISPATCH_WATCH: "dispatch_watch",
    req_ctx.UPSTREAM_ENGINE_HOLD: "engine_hold",
}


def _tell(hook: str, *args: Any, key: str = req_ctx.UPSTREAM_DISPATCH_WATCH) -> None:
    field_name = _ATTEMPT_FIELD_BY_KEY.get(key)
    if field_name is not None:
        target = attempt_context.resolve_attempt_field(
            field_name,
            lambda: req_ctx.get().get(key),
        )
    else:
        target = req_ctx.get().get(key)
    if target is None:
        return
    try:
        getattr(target, hook)(*args)
    except Exception:
        logger.error(
            "upstream_dispatch_watch_failed",
            exc_info=True,
            extra={"event": "upstream_dispatch_watch_failed", "hook": hook, "target": key},
        )
