"""What an experiment result's row carries, and how a write of it checks the erasure fence.

``tests/integration/serving/storage/test_experiment_store_postgres.py`` runs
the writes, reads and purges against PostgreSQL.
"""

from __future__ import annotations

import contextlib
import logging
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import pytest

from serving.storage import experiment_store as tms
from serving.storage.bounded_log import LOGGED_CONTENT_MAX_CHARS
from serving.storage.erasure_fence import fence_account_advisory_key, fence_account_digest
from serving.storage.experiment_store import (
    COLUMNS,
    ERROR_MAX_CHARS,
    LABEL_MAX_CHARS,
    ArmOutcome,
    ExperimentResult,
    ExperimentStore,
    ShadowOutcome,
    answer_hash,
    mean_interval,
    response_hash_key,
    t_critical_95,
)

SECRET = "fence-secret-for-unit-experiments"


class _Conn:
    def __init__(self, *, fenced: bool = False) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fenced = fenced
        self.transactions = 0

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "INSERT 0 1"

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return self.fenced

    @contextlib.asynccontextmanager
    async def _transaction(self) -> Any:
        self.transactions += 1
        yield

    def transaction(self) -> Any:
        return self._transaction()


def _pool(conn: _Conn | None = None, *, error: Exception | None = None) -> Any:
    pool = MagicMock()

    @contextlib.asynccontextmanager
    async def acquire() -> Any:
        if error is not None:
            raise error
        yield conn

    pool.acquire = acquire
    return pool


def _sample(**fields: Any) -> ExperimentResult:
    defaults: dict[str, Any] = {
        "experiment_id": "t-1",
        "experiment_version": 1,
        "variant_kind": "engine",
        "shadow_request_id": "shd-1",
        "primary_request_id": "req-1",
        "source_model": "model-a",
        "surface": "chat",
        "target_mode": "route",
        "target_model": "model-a",
    }
    return ExperimentResult(**{**defaults, **fields})


# -- the row ------------------------------------------------------------------


def test_a_row_carries_every_column_and_nothing_else():
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    values = store.row_values(
        _sample(primary=ArmOutcome(status_code=200), shadow=ShadowOutcome(status="ok"))
    )
    assert set(values) == set(COLUMNS)
    assert set(store.row_values(_sample())) == set(COLUMNS)


def test_a_missing_arm_leaves_its_columns_empty():
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    values = store.row_values(_sample(decline_reason="cap_full", primary=ArmOutcome(200)))
    assert values["decline_reason"] == "cap_full"
    assert values["primary_status_code"] == 200
    assert all(values[name] is None for name in COLUMNS if name.startswith("shadow_status"))
    assert values["shadow_latency_ms"] is None and values["shadow_response_hash"] is None


@pytest.mark.parametrize(
    ("persist", "wanted", "kept"),
    [(True, True, True), (True, False, False), (False, True, False), (False, False, False)],
)
def test_text_needs_the_experiment_and_the_deployment(persist, wanted, kept):
    store = ExperimentStore(_pool(), persist_text=persist, fence_secret=SECRET)
    values = store.row_values(
        _sample(
            store_text=wanted,
            prompt_text="the prompt",
            primary=ArmOutcome(status_code=200, response_text="answer one"),
            shadow=ShadowOutcome(status="ok", response_text="answer two"),
        )
    )
    texts = (values["prompt"], values["primary_response"], values["shadow_response"])
    assert texts == (("the prompt", "answer one", "answer two") if kept else (None,) * 3)
    assert (values["primary_response_chars"], values["shadow_response_chars"]) == (10, 10)
    assert values["primary_response_hash"] != values["shadow_response_hash"]


def test_text_and_errors_are_bounded_and_cleaned():
    store = ExperimentStore(_pool(), persist_text=True, fence_secret=SECRET)
    long_answer = "x" * (LOGGED_CONTENT_MAX_CHARS + 10)
    values = store.row_values(
        _sample(
            store_text=True,
            prompt_text="nul\x00byte and a lone \ud800 surrogate",
            primary=ArmOutcome(error="e" * (ERROR_MAX_CHARS * 2), response_text=long_answer),
            metadata={"note": "nul\x00"},
        )
    )
    assert len(values["primary_error"]) == ERROR_MAX_CHARS
    assert len(values["primary_response"]) == LOGGED_CONTENT_MAX_CHARS
    # The length is the answer's own, not the stored copy's.
    assert values["primary_response_chars"] == len(long_answer)
    assert values["prompt"] == "nulbyte and a lone ? surrogate"
    assert values["metadata"] == '{"note":"nul"}'


def test_what_an_upstream_reports_is_cleaned_and_bounded():
    # A finish reason or model id comes from the provider's reply: a null byte
    # in it would fail the whole write, and its length is the provider's.
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    values = store.row_values(
        _sample(
            primary=ArmOutcome(
                finish_reason="stop\x00",
                served_model_id="m" * (LABEL_MAX_CHARS + 50),
                endpoint_id="ep-\ud800",
            ),
            shadow=ShadowOutcome(status="error", error_class="Boom\x00", finish_reason="length"),
        )
    )
    assert values["primary_finish_reason"] == "stop"
    assert len(values["primary_served_model_id"]) == LABEL_MAX_CHARS
    assert values["primary_endpoint_id"] == "ep-?"
    assert values["shadow_error_class"] == "Boom"
    assert values["shadow_finish_reason"] == "length"
    assert values["shadow_served_model_id"] is None


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (12, 12),
        (12.9, 12),
        (2**40, 2**31 - 1),
        (-(2**40), -(2**31 - 1)),
        (True, None),
        (float("nan"), None),
        (float("inf"), None),
        ("12", 12),
        ("twelve", None),
        (None, None),
    ],
)
def test_counts_fit_an_integer_column(given, stored):
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    assert store.row_values(_sample(primary=ArmOutcome(latency_ms=given)))[
        "primary_latency_ms"
    ] == (stored)


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (Decimal("0.000123456789"), Decimal("0.00012346")),
        (0.25, Decimal("0.25000000")),
        ("1.5", Decimal("1.50000000")),
        (10**6, Decimal("9999.99999999")),
        (-1, None),
        (float("nan"), None),
        (True, None),
        ("free", None),
    ],
)
def test_costs_fit_their_numeric_column(given, stored):
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    assert store.row_values(_sample(shadow=ShadowOutcome(cost_usd=given)))["shadow_cost_usd"] == (
        stored
    )


# -- hashing and intervals ----------------------------------------------------


def test_answers_hash_alike_apart_from_their_outer_whitespace():
    key = response_hash_key(SECRET)
    assert answer_hash(" yes\n", key) == answer_hash("yes", key)
    assert answer_hash("yes", key) != answer_hash("no", key)
    assert -(2**63) <= answer_hash("yes", key) < 2**63
    # The hash is keyed: without the key a short answer cannot be looked up.
    assert answer_hash("yes", response_hash_key("another secret")) != answer_hash("yes", key)
    assert response_hash_key(SECRET) == key
    assert response_hash_key(None) != response_hash_key(None)
    assert isinstance(answer_hash("\ud800", key), int)


def test_a_digest_stands_in_for_the_text_it_was_taken_from():
    store = ExperimentStore(_pool(), fence_secret=SECRET)
    chars, digest = store.digest(" yes\n")
    assert (chars, digest) == (5, answer_hash("yes", response_hash_key(SECRET)))
    assert store.digest(None) == (None, None)
    from_text = store.row_values(_sample(shadow=ShadowOutcome(response_text=" yes\n")))
    from_digest = store.row_values(
        _sample(shadow=ShadowOutcome(response_chars=chars, response_hash=digest))
    )
    for column in ("shadow_response_chars", "shadow_response_hash"):
        assert from_digest[column] == from_text[column]
    # A digest does not keep text, whatever the experiment asks.
    keeping = ExperimentStore(_pool(), persist_text=True, fence_secret=SECRET)
    row = keeping.row_values(
        _sample(store_text=True, shadow=ShadowOutcome(response_chars=1, response_hash=7))
    )
    assert row["shadow_response"] is None
    assert (row["shadow_response_chars"], row["shadow_response_hash"]) == (1, 7)


def test_only_the_compared_start_of_an_answer_is_hashed(monkeypatch):
    key = response_hash_key(SECRET)
    monkeypatch.setattr(tms, "ANSWER_COMPARED_CHARS", 4)
    assert answer_hash("abcdX", key) == answer_hash("abcdY", key)
    assert answer_hash("abcX", key) != answer_hash("abcY", key)


@pytest.mark.asyncio
async def test_a_write_carries_the_samples_time():
    conn = _Conn()
    store = ExperimentStore(_pool(conn), fence_secret=SECRET)
    at = tms.datetime(2026, 12, 3, 12, 0, tzinfo=tms.UTC)
    assert await store.record(_sample(created_at=at)) is True
    ((sql, args),) = conn.calls
    assert args[-1] == at
    assert "COALESCE($" in sql and "created_at" in sql


@pytest.mark.parametrize(
    ("df", "value"),
    [(1, 12.706), (2, 4.303), (10, 2.228), (11, 2.228), (59, 2.021), (120, 1.980), (121, 1.96)],
)
def test_t_critical_values_err_wide_between_entries(df, value):
    assert t_critical_95(df) == value


def test_t_critical_needs_a_degree_of_freedom():
    with pytest.raises(ValueError):
        t_critical_95(0)


def test_an_interval_needs_two_samples():
    assert mean_interval(5.0, 1.0, 1) is None
    assert mean_interval(None, 1.0, 10) is None
    low, high = mean_interval(5.0, 2.0, 4)
    assert (low, high) == pytest.approx((5 - 3.182, 5 + 3.182))


def test_every_outcome_filter_is_listed_with_all():
    assert set(tms.OUTCOME_FILTERS) >= {"all", "both_ok", "shadow_failed", "declined"}
    assert tms.OUTCOME_FILTERS["all"] == "TRUE"


# -- writes -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_write_naming_accounts_locks_them_and_checks_the_fence():
    conn = _Conn()
    store = ExperimentStore(_pool(conn), fence_secret=SECRET)

    written = await store.record(_sample(user_id="u-1", credential_owner_id="u-2"))

    assert written is True
    (lock_sql, lock_args), (write_sql, write_args) = conn.calls
    digests = sorted(fence_account_digest(user, SECRET) for user in ("u-1", "u-2"))
    assert "pg_advisory_xact_lock_shared" in lock_sql
    assert lock_args == ([fence_account_advisory_key(d) for d in digests],)
    assert write_sql == tms._FENCED_UPSERT_SQL
    assert "WHERE NOT fence.hit" in write_sql
    assert write_args[-1] == digests
    # The columns, the row's time, then the fence keys.
    assert len(write_args) == len(COLUMNS) + 2
    assert conn.transactions == 1


@pytest.mark.asyncio
async def test_a_write_for_an_erased_account_reports_it_was_not_written():
    conn = _Conn(fenced=True)
    store = ExperimentStore(_pool(conn), fence_secret=SECRET)
    assert await store.record(_sample(user_id="u-erased")) is False


@pytest.mark.asyncio
async def test_a_write_naming_no_account_is_one_statement():
    conn = _Conn()
    store = ExperimentStore(_pool(conn), fence_secret=SECRET)

    assert await store.record(_sample()) is True

    ((sql, args),) = conn.calls
    assert sql == tms._UPSERT_SQL
    assert "ON CONFLICT (experiment_id, shadow_request_id) DO UPDATE" in sql
    assert len(args) == len(COLUMNS) + 1
    assert args[-1] is None
    assert conn.transactions == 0


def test_a_later_write_fills_in_only_what_is_empty():
    merge = tms._CONFLICT
    assert "primary_latency_ms = COALESCE(experiment_results.primary_latency_ms" in merge
    assert "metadata = experiment_results.metadata || EXCLUDED.metadata" in merge
    # The primary's request id is learned after the sample is taken: the write
    # that knows it fills it in.
    assert "primary_request_id = COALESCE(experiment_results.primary_request_id" in merge
    # The sample's identity is the first write's.
    for column in (
        "experiment_id",
        "experiment_version",
        "variant_kind",
        "shadow_request_id",
        "source_model",
        "stream",
        "target_mode",
    ):
        assert f" {column} = " not in merge


@pytest.mark.asyncio
async def test_a_failed_write_is_logged_once_a_minute_and_never_raises(caplog):
    clock = iter([100.0, 110.0, 120.0, 161.0])
    store = ExperimentStore(
        _pool(error=RuntimeError("database down")),
        fence_secret=SECRET,
        clock=lambda: next(clock),
    )

    with caplog.at_level(logging.WARNING, logger=tms.logger.name):
        results = [await store.record(_sample()) for _ in range(4)]

    assert results == [False] * 4
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "(2 earlier failures unlogged)" in warnings[1]


# -- retention ----------------------------------------------------------------


async def test_nothing_is_deleted_by_age_before_the_retention_setting_loads(monkeypatch, caplog):
    calls: list[tuple[str, Any]] = []

    async def purge_expired(pool, *, retention_days, batch=tms.PURGE_BATCH):
        calls.append(("expired", retention_days))
        return 0

    async def result_experiment_ids(pool):
        return {"gone"}

    async def purge_experiment(pool, experiment_id, *, created_before):
        calls.append(("orphaned", experiment_id))
        return 1, False

    async def live():
        return set()

    monkeypatch.setattr(tms, "purge_expired", purge_expired)
    monkeypatch.setattr(tms, "result_experiment_ids", result_experiment_ids)
    monkeypatch.setattr(tms, "purge_experiment", purge_experiment)

    with caplog.at_level(logging.WARNING, logger=tms.logger.name):
        await tms.retention_job(object(), lambda: None, live)
    # The default could delete rows a longer stored retention keeps; a deleted
    # experiment's rows go whatever the retention.
    assert calls == [("orphaned", "gone")]
    assert "has not loaded" in caplog.text

    calls.clear()
    await tms.retention_job(object(), lambda: 8, live)
    assert calls == [("expired", 8), ("orphaned", "gone")]
