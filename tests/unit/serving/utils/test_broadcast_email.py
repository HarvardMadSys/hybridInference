"""Unit tests for broadcast email feature."""

from __future__ import annotations

import pytest


def test_email_templates_keys_exist():
    from serving.utils.email import EMAIL_TEMPLATES

    assert "maintenance" in EMAIL_TEMPLATES
    assert "announcement" in EMAIL_TEMPLATES
    assert "quota_change" in EMAIL_TEMPLATES


def test_render_broadcast_template_missing_var_leaves_placeholder():
    from serving.utils.email import render_broadcast_template

    result = render_broadcast_template("maintenance", {})
    # Missing vars should appear as {var_name} — no KeyError raised
    assert "{date}" in result["body_html"] or "{duration}" in result["body_html"]


def test_render_broadcast_template_escapes_values_in_the_html_only():
    from serving.utils.email import render_broadcast_template

    result = render_broadcast_template(
        "announcement", {"feature_name": "R&D <beta>", "description": "limit < 5"}
    )

    assert "New: R&amp;D &lt;beta&gt;</h2>" in result["body_html"]
    assert "<p>limit &lt; 5</p>" in result["body_html"]
    assert result["subject"] == "Announcing R&D <beta>"
    assert result["body_text"] == "New: R&D <beta>\n\nlimit < 5"


def test_render_broadcast_template_markdown_takes_precedence_over_html():
    from serving.utils.email import render_broadcast_template

    result = render_broadcast_template(
        None,
        {},
        custom_subject="Subj",
        custom_body_html="<p>raw html should be ignored</p>",
        custom_body_markdown="# Markdown wins",
    )
    assert "Markdown wins" in result["body_html"]
    assert "<h1" in result["body_html"]
    assert "raw html should be ignored" not in result["body_html"]


# ── Scheduler / execute_broadcast tests ───────────────────────────────────

from unittest.mock import AsyncMock, MagicMock, patch

from serving.utils.delivery import EmailDelivery


class _AcquireCtx:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *_):
        pass


def _make_pool(conn):
    pool = MagicMock()
    pool.acquire.side_effect = lambda: _AcquireCtx(conn)
    return pool


def _broadcast_row(bid: str = "bc1") -> dict:
    return {
        "id": bid,
        "subject": "Hello",
        "body_html": "<p>Hi</p>",
        "body_text": "Hi",
    }


@pytest.mark.asyncio
async def test_execute_broadcast_sends_and_updates_recipients():
    """execute_broadcast claims atomically, sends, and updates recipient statuses."""
    from serving.utils import email_scheduler

    conn = AsyncMock()
    conn.fetchrow.return_value = _broadcast_row("bc1")
    conn.fetchval.return_value = "sending"
    conn.fetch.return_value = [
        {"user_id": "u1", "email": "a@example.com"},
        {"user_id": "u2", "email": "b@example.com"},
    ]
    conn.execute = AsyncMock()

    pool = _make_pool(conn)
    email_scheduler._db_pool = pool

    with patch(
        "serving.utils.email_scheduler.deliver_email", return_value=EmailDelivery(True)
    ) as mock_send:
        await email_scheduler.execute_broadcast("bc1")

    assert mock_send.call_count == 2
    # Atomic claim returns row; fetch returns recipients; one batch update + final status.
    calls = " ".join(str(c) for c in conn.execute.call_args_list)
    assert "sent" in calls


@pytest.mark.asyncio
async def test_execute_broadcast_skips_when_not_scheduled():
    """If atomic claim returns no row (already claimed), execute_broadcast is a no-op."""
    from serving.utils import email_scheduler

    conn = AsyncMock()
    conn.fetchrow.return_value = None  # atomic claim found no 'scheduled' row
    conn.execute = AsyncMock()
    pool = _make_pool(conn)
    email_scheduler._db_pool = pool

    with patch(
        "serving.utils.email_scheduler.deliver_email", return_value=EmailDelivery(True)
    ) as mock_send:
        await email_scheduler.execute_broadcast("bc-already-claimed")

    assert mock_send.call_count == 0
    # No recipient fetch, no status updates after the claim attempt.
    conn.fetch.assert_not_called()


@pytest.mark.asyncio
async def test_execute_broadcast_partial_failure():
    """execute_broadcast marks broadcast 'sent' when at least one recipient succeeds."""
    from serving.utils import email_scheduler

    conn = AsyncMock()
    conn.fetchrow.return_value = _broadcast_row("bc2")
    conn.fetchval.return_value = "sending"
    conn.fetch.return_value = [
        {"user_id": "u1", "email": "ok@example.com"},
        {"user_id": "u2", "email": "fail@example.com"},
    ]
    conn.execute = AsyncMock()
    pool = _make_pool(conn)
    email_scheduler._db_pool = pool

    def _send(to_email, *a, **kw):
        return EmailDelivery(to_email != "fail@example.com", "refused")

    with patch("serving.utils.email_scheduler.deliver_email", side_effect=_send):
        await email_scheduler.execute_broadcast("bc2")

    calls = [str(c) for c in conn.execute.call_args_list]
    assert any("'sent'" in c or "sent" in c for c in calls)


@pytest.mark.asyncio
async def test_execute_broadcast_persists_exception_message():
    """When deliver_email raises, the exception class+message is stored in the
    recipient row, not a generic placeholder."""
    from serving.utils import email_scheduler

    conn = AsyncMock()
    conn.fetchrow.return_value = _broadcast_row("bc-exc")
    conn.fetchval.return_value = "sending"
    conn.fetch.return_value = [{"user_id": "u1", "email": "boom@example.com"}]
    conn.execute = AsyncMock()
    pool = _make_pool(conn)
    email_scheduler._db_pool = pool

    def _raises(*a, **kw):
        raise RuntimeError("smtp boom")

    with patch("serving.utils.email_scheduler.deliver_email", side_effect=_raises):
        await email_scheduler.execute_broadcast("bc-exc")

    failed_call = next(c for c in conn.execute.call_args_list if "status = 'failed'" in str(c))
    # Args include the per-user error list; the actual message should be in there.
    args_str = str(failed_call)
    assert "RuntimeError" in args_str and "smtp boom" in args_str


# ── Recipient WHERE-clause builder ────────────────────────────────────────
