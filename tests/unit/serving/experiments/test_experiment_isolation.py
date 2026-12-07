"""The isolation guards: every store a shadow must never write skips the write, counts and logs it."""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from serving import spend_ledger
from serving.experiments import isolation
from serving.observability.log_handler import AlertingLogHandler
from serving.observability.rejection_log import log_rejection_from
from serving.shared_spend.ledger import SharedSpendLedger
from serving.spend_ledger import SpendLedger
from serving.storage.database import DatabaseLogger
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.responses_store import ResponseStore
from serving.utils import context as req_ctx


class _Untouchable:
    """A pool, store or source a guarded write must never reach."""

    def __getattr__(self, name: str):
        raise AssertionError(f"the guarded write reached {name!r}")


@pytest.fixture(autouse=True)
def _fresh_counts():
    isolation.reset_breaches()
    yield
    isolation.reset_breaches()


def _in_shadow(experiment_id: str = "e1"):
    return req_ctx.push(**{req_ctx.SHADOW_RUN: experiment_id})


def test_outside_a_shadow_nothing_is_a_breach():
    assert isolation.shadow_run() is None
    assert not isolation.breach(isolation.API_LOG)
    assert isolation.breaches() == {}
    # A value that names no experiment is no shadow.
    with req_ctx.push(**{req_ctx.SHADOW_RUN: ""}):
        assert not isolation.breach(isolation.API_LOG)


def test_a_breach_is_counted_each_time_and_logged_once_per_experiment_and_kind(caplog):
    caplog.set_level(logging.ERROR, logger=isolation.__name__)
    with _in_shadow("e1"):
        assert isolation.shadow_run() == "e1"
        assert isolation.breach(isolation.API_LOG)
        assert isolation.breach(isolation.API_LOG)
        assert isolation.breach(isolation.SPEND)
    with _in_shadow("e2"):
        assert isolation.breach(isolation.API_LOG)
    assert isolation.breaches("e1") == {"api_log": 2, "spend": 1}
    assert isolation.breaches("e2") == {"api_log": 1}
    assert isolation.breaches() == {"api_log": 3, "spend": 1}
    records = [r for r in caplog.records if getattr(r, "event", None) == isolation.BREACH_EVENT]
    assert sorted((r.experiment_id, r.kind) for r in records) == [
        ("e1", "api_log"),
        ("e1", "spend"),
        ("e2", "api_log"),
    ]


def test_the_counts_are_bounded(monkeypatch):
    monkeypatch.setattr(isolation, "_MAX_KEYS", 2)
    for experiment_id in ("e1", "e2", "e3", "e4"):
        with _in_shadow(experiment_id):
            isolation.breach(isolation.API_LOG)
    assert isolation.breaches() == {"api_log": 2, "*": 2}


async def test_the_request_log_stores_write_no_row_for_a_shadow():
    row = {
        "request_id": "shd_1",
        "model_id": "chat-a",
        "provider": "p",
        "prompt": "hi",
        "response": None,
        "usage": None,
        "latency_ms": 1,
        "status_code": 200,
    }
    with _in_shadow():
        await DatabaseLogger({"dsn": "postgresql://unused"}).log_request(**row)
        await PostgresLogStore(_Untouchable()).log_request(**row)
    assert isolation.breaches("e1") == {"api_log": 2}
    # Outside a shadow the same call goes on to the database.
    with pytest.raises(RuntimeError, match="not initialized"):
        await DatabaseLogger({"dsn": "postgresql://unused"}).log_request(**row)


def test_the_spend_ledgers_charge_no_one_for_a_shadow(monkeypatch):
    def _charged(*args, **kwargs):
        raise AssertionError("a shadow's cost reached the ledger")

    monkeypatch.setattr(spend_ledger, "capped_cost", _charged)
    with _in_shadow():
        assert SpendLedger(_Untouchable()).record("u-1", Decimal("0.5")) is None
        shared = SharedSpendLedger(_Untouchable(), instance_id="test")
        assert shared.record("u-1", Decimal("0.5")) is None
    assert isolation.breaches("e1") == {"spend": 1, "shared_spend": 1}


async def test_a_shadow_saves_no_response():
    with _in_shadow():
        await ResponseStore(_Untouchable()).save(
            response_id="resp_1", user_id="u-1", response={}, messages=[]
        )
    assert isolation.breaches("e1") == {"response_save": 1}


async def test_a_shadow_logs_no_rejection():
    with _in_shadow():
        await log_rejection_from(
            source=_Untouchable(),
            status_code=403,
            error_code="model_access_denied",
            reason="no",
            user={"user_id": "u-1"},
        )
    assert isolation.breaches("e1") == {"rejection": 1}


def _record(message: str, **extra) -> logging.LogRecord:
    record = logging.LogRecord("serving.test", logging.ERROR, __file__, 1, message, None, None)
    for name, value in extra.items():
        setattr(record, name, value)
    return record


async def test_a_shadows_log_lines_raise_no_alert_but_its_breaches_do():
    handler = AlertingLogHandler(maxsize=10)
    with _in_shadow():
        handler.emit(_record("Circuit opened for chat-a:candidate"))
        handler.emit(_record("breach", event=isolation.BREACH_EVENT))
    handler.emit(_record("Circuit opened for chat-a:prod"))
    queued = []
    while not handler.queue.empty():
        queued.append(handler.queue.get_nowait().getMessage())
    assert queued == ["breach", "Circuit opened for chat-a:prod"]
