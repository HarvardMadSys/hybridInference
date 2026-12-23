"""What the native passthrough does with each request of a recorded Claude Code session.

Claude Code 2.1.341 in auto mode -- its default permission mode in a terminal,
and ``--permission-mode auto`` with ``-p`` -- asks the provider to review its tool
calls: the ``safeguards`` field, with the ``dangerous-tool-use-`` beta. Anthropic
runs that review as part of the request, at no charge, and returns its verdicts
in the response's ``safeguard_results``. The passthrough forwards the request as
sent and returns the response as the provider sent it.

Each recorded session is every Messages request one run of Claude Code sent, through a
stand-in that answered as the passthrough does (``CLAUDE_CODE_SESSIONS``) but,
like a provider that does not run the review, returned no ``safeguard_results``.
Each request is replayed here, with the header it carried, and must be refused
or forwarded as it was answered: refused with the same message and nothing sent,
or forwarded as sent.
"""

from __future__ import annotations

from typing import Any

import pytest

from serving.adapters.anthropic import ServerToolRefused
from tests.fixtures.anthropic_upstream import (
    call_native,
    claude_code_session_requests,
    record_upstream,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

#: One session in a terminal, one with ``-p``, and one with a refused request (the
#: classifier's, for the 1M-token context); the other recordings repeat their requests.
REPLAYED = (
    "2.1.341-auto-interactive-claude-opus-4.7",
    "2.1.341-auto-print-claude-opus-5-5",
    "2.1.341-auto-print-claude-opus-5-5-sonnet-claude-sonnet-4.6",
)


@pytest.fixture
def upstream(monkeypatch):
    """Record every upstream call; answer each with a minimal message."""
    return record_upstream(monkeypatch)


async def _replay(request: dict[str, Any]) -> Any:
    """Send *request* through the adapter as Claude Code sent it: streamed or not, its betas."""
    body = request["body"]
    return await call_native(
        bool(body.get("stream")), body, {"anthropic-beta": request["anthropic-beta"]}
    )


@pytest.mark.parametrize(
    "recorded",
    [
        pytest.param(request, id=name)
        for name, request in claude_code_session_requests()
        if name.split("#")[0] in REPLAYED
    ],
)
async def test_each_request_is_refused_or_forwarded_as_it_was_answered(upstream, recorded):
    """A refused request is refused with the message Claude Code read; any other is sent as is."""
    answered = recorded["answered"]

    if answered["status"] == 400:
        with pytest.raises(ServerToolRefused) as refused:
            await _replay(recorded)
        assert refused.value.status == 400
        assert refused.value.message == answered["message"]
        assert upstream == []
        return

    await _replay(recorded)

    (sent,) = upstream
    assert sent["json"] == {**recorded["body"], "model": "claude-x"}
    assert sent["headers"]["anthropic-beta"] == recorded["anthropic-beta"]
