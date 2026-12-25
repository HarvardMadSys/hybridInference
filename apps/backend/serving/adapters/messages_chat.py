"""Execute translated non-streaming Messages calls on a chat adapter or router."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from serving.adapters.anthropic_translator import (
    messages_from_chat,
    openai_usage_record,
)
from serving.adapters.dispatch_watch import DispatchRecord
from serving.protocols.structured_output import conform_reply, requested_format
from serving.utils import context as req_ctx
from serving.utils.token_utils import total_usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


async def complete_messages_from_chat(
    send: Callable[..., Awaitable[Any]],
    messages: list[dict[str, Any]],
    params: dict[str, Any],
    body: dict[str, Any],
    usage_sink: dict[str, Any] | None,
) -> dict[str, Any]:
    """Check whole chat replies before converting them to Messages.

    Keep only the returned reply's usage on the wire. Like chat, bill every
    generation at the final route's price, including discarded replies.
    """
    reply = await send(messages, **params)
    wanted = requested_format(params)
    if wanted is None:
        return messages_from_chat(reply, body, usage_sink)

    usages: list[dict[str, Any] | None] = []

    last_routing = None

    def record(candidate: Any) -> None:
        nonlocal last_routing
        if isinstance(candidate, dict):
            last_routing = candidate.get("_routing")
        usage = candidate.get("usage") if isinstance(candidate, dict) else None
        if isinstance(usage, dict) and usage:
            usages.append(openai_usage_record(usage))

    async def retry(prompt: list[dict[str, Any]]) -> Any:
        # A cancellation while queued must not charge the first call twice.
        pending = DispatchRecord(capture_cancelled_prompt=True)
        try:
            with req_ctx.push(**{req_ctx.UPSTREAM_DISPATCH_RECORD: pending}):
                candidate = await send(prompt, **params)
        except asyncio.CancelledError:
            if usage_sink is not None:
                usage_sink["retry_sent"] = pending.sent
                if pending.sent:
                    usage_sink["retry_prompt"] = pending.take_cancelled_prompt() or {
                        "messages": prompt,
                        "tools": params.get("tools"),
                        "response_format": params.get("response_format"),
                    }
                usage_sink["billing_usage"] = total_usage(usages)
                # A cancellation may carry a different endpoint's failure
                # routing, even before the retry has left its queue.
                usage_sink["completed_routing"] = last_routing
            raise
        record(candidate)
        return candidate

    record(reply)
    reply, summary = await conform_reply(reply, wanted, retry, messages)
    result = messages_from_chat(reply, body, usage_sink)
    if usage_sink is not None:
        usage_sink["structured_output"] = summary
        if summary["attempts"] > 1 and usages:
            usage_sink["billing_usage"] = total_usage(usages)
    return result
