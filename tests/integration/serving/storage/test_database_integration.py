"""Integration tests against a real PostgreSQL instance."""

from __future__ import annotations

import datetime as dt
import json
import os
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock

import asyncpg
import pytest
import pytest_asyncio
from fastapi import Request

from serving.servers.auth import hash_api_key, verify_api_key
from serving.servers.routers import completions_logging
from serving.servers.routers.completions_logging import CompletionsLogger
from serving.storage import postgres_log
from serving.storage.pools import DatabasePools
from serving.storage.postgres_log import PostgresLogStore
from serving.storage.postgres_operational import PostgresOperationalStore
from serving.storage.utils import calculate_cost
from tests.fixtures import postgres
from tests.fixtures.cost_increments import add_cost

pytestmark = [pytest.mark.integration, pytest.mark.dbtest]


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    return postgres.worker_dsn()


async def _truncate_tables(pool: asyncpg.pool.Pool) -> None:
    async with pool.acquire() as conn:
        for table in ("api_logs", "api_keys"):
            exists = await conn.fetchval("SELECT to_regclass($1)", f"public.{table}")
            if exists:
                await conn.execute(f"TRUNCATE TABLE {table}")
        await conn.execute("DELETE FROM users WHERE id = 'integration-user'")


@pytest_asyncio.fixture
async def log_store(pg_dsn: str):
    db_pools = DatabasePools({"dsn": pg_dsn})
    await db_pools.initialize()
    try:
        assert db_pools.pool is not None
        await _truncate_tables(db_pools.pool)
        try:
            yield PostgresLogStore(db_pools.pool, store_full_prompts=False)
        finally:
            await _truncate_tables(db_pools.pool)
    finally:
        await db_pools.cleanup()


@pytest.mark.asyncio
async def test_log_request_attributes_a_row_to_its_batch_and_project(log_store: PostgresLogStore):
    rows = {
        "req-batch-attr-store": {"batch_job_id": "batch_abc", "api_key_id": 42, "project_id": "p1"},
        "req-batch-attr-none": {},
    }
    for request_id, extra in rows.items():
        await log_store.log_request(
            request_id=request_id,
            model_id="integration-model",
            provider="openai",
            prompt=[{"role": "user", "content": "hi"}],
            response={"message": "ok"},
            usage={"prompt_tokens": 1, "completion_tokens": 1},
            latency_ms=10,
            status_code=200,
            params={},
            metadata={"user_id": "integration-user", **extra},
        )

    async with log_store.pool.acquire() as conn:
        stored = await conn.fetch(
            "SELECT request_id, batch_job_id, key_id, project_id FROM api_logs "
            "WHERE request_id = ANY($1::text[])",
            list(rows),
        )

    assert {row["request_id"]: tuple(row)[1:] for row in stored} == {
        "req-batch-attr-store": ("batch_abc", 42, "p1"),
        "req-batch-attr-none": (None, None, None),
    }


@pytest.mark.asyncio
async def test_log_request_stores_a_model_name_without_its_nul(log_store: PostgresLogStore):
    """A client-supplied NUL in the model name must not prevent logging the rejection."""
    await log_store.log_request(
        request_id="req-nul-model",
        model_id="integration\x00-model",
        provider="unknown",
        prompt=[{"role": "user", "content": "hi"}],
        response=None,
        usage=None,
        latency_ms=1,
        status_code=404,
        error="Model not found",
        params={},
        metadata={"user_id": "integration-user"},
    )

    async with log_store.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT model_id, served_model_id FROM api_logs WHERE request_id = $1",
            "req-nul-model",
        )

    assert row is not None
    assert tuple(row) == ("integration-model", "integration-model")


@pytest.mark.asyncio
async def test_numbers_past_32_bits_do_not_lose_the_row(log_store: PostgresLogStore):
    """An OpenAI-style 64-bit seed is left out; a limit or a count is held to the column's most."""
    most = 2**31 - 1
    for request_id, seed in (("req-int64", 2**53), ("req-int32", 42)):
        await log_store.log_request(
            request_id=request_id,
            model_id="integration-model",
            provider="openai",
            prompt=[{"role": "user", "content": "hi"}],
            response={"message": "ok"},
            usage={"prompt_tokens": 2**33, "completion_tokens": 7},
            latency_ms=1,
            status_code=200,
            params={"seed": seed, "max_tokens": 2**40},
            metadata={"user_id": "integration-user"},
        )

    async with log_store.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT request_id, seed, max_tokens, prompt_tokens, completion_tokens FROM api_logs"
        )

    assert {row["request_id"]: tuple(row)[1:] for row in rows} == {
        "req-int64": (None, most, most, 7),
        "req-int32": (42, most, most, 7),
    }


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.asyncio
async def test_sampling_parameters_are_stored_as_served(log_store: PostgresLogStore, batch):
    """A stream flag is stored as it was served, a number no FLOAT holds is left out."""
    sent = {
        "req-flag": {"stream": 1, "temperature": 0, "top_p": 1},
        "req-numbers": {"stream": False, "temperature": 10**309, "top_p": -(10**309)},
        "req-plain": {"stream": True, "temperature": 0.5, "top_p": 0.9},
    }
    rows = [
        {
            "request_id": request_id,
            "model_id": "integration-model",
            "provider": "openai",
            "prompt": [{"role": "user", "content": "hi"}],
            "response": {"message": "ok"},
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "latency_ms": 1,
            "status_code": 200,
            "params": params,
            "metadata": {"user_id": "integration-user"},
        }
        for request_id, params in sent.items()
    ]
    if batch:
        await log_store.log_requests(rows)
    else:
        for row in rows:
            await log_store.log_request(**row)

    async with log_store.pool.acquire() as conn:
        stored = await conn.fetch("SELECT request_id, stream, temperature, top_p FROM api_logs")

    assert {row["request_id"]: tuple(row)[1:] for row in stored} == {
        "req-flag": (True, 0.0, 1.0),
        "req-numbers": (False, None, None),
        "req-plain": (True, 0.5, 0.9),
    }


@pytest.mark.asyncio
async def test_a_batch_whose_second_write_fails_once_stores_every_row_once(
    log_store: PostgresLogStore, monkeypatch
):
    """Sent again whole, it finds the rows of its first write stored and adds the others."""
    monkeypatch.setattr(postgres_log, "_LOG_WRITE_MAX_CHARS", 1)  # a write per row
    monkeypatch.setattr(completions_logging, "_LOG_RETRY_DELAYS_S", (0.0,), raising=False)
    write = log_store._write_prepared
    writes: list[int] = []

    async def fail_the_second(prepared):
        writes.append(len(prepared))
        if len(writes) == 2:
            raise asyncpg.ConnectionDoesNotExistError("connection was closed")
        await write(prepared)

    monkeypatch.setattr(log_store, "_write_prepared", fail_the_second)
    logger = CompletionsLogger(log_store=log_store)
    request_ids = [f"req-split-{i}" for i in range(3)]
    for request_id in request_ids:
        logger.schedule_log(
            request_id,
            {
                "request_id": request_id,
                "model_id": "integration-model",
                "provider": "openai",
                "prompt": [{"role": "user", "content": "hi"}],
                "response": {"message": "ok"},
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                "latency_ms": 1,
                "status_code": 200,
                "params": {},
                "metadata": {"user_id": "integration-user"},
            },
        )
    await logger.stop()

    async with log_store.pool.acquire() as conn:
        stored = await conn.fetch("SELECT request_id FROM api_logs ORDER BY request_id")
    assert [row["request_id"] for row in stored] == request_ids
    assert logger.pending()["failed"] == 0


@pytest.mark.parametrize("as_text", [False, True], ids=["structured", "text"])
@pytest.mark.asyncio
async def test_an_unpaired_surrogate_does_not_lose_the_row(log_store: PostgresLogStore, as_text):
    """Text a provider cut inside a surrogate pair is stored with U+FFFD in its place."""
    cut, stored = "ok \ud83d", "ok \ufffd"
    store = PostgresLogStore(log_store.pool, store_full_prompts=True)
    await store.log_request(
        request_id="req-surrogate",
        model_id="integration-model",
        provider="openai",
        prompt=cut if as_text else [{"role": "user", "content": cut}],
        response=cut if as_text else {"message": cut},
        usage=None,
        latency_ms=1,
        status_code=502,
        error=cut,
        params={"tools": [{"name": cut}]},
        metadata={"user_id": "integration-user", "note": cut},
        request_payload={"system": cut, "emoji": "\U0001f600"},
    )

    async with store.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT prompt, response, error, metadata->>'note' AS note, tools->0->>'name' AS tool, "
            "request_payload->>'system' AS system, request_payload->>'emoji' AS emoji "
            "FROM api_logs WHERE request_id = 'req-surrogate'"
        )

    assert row is not None
    prompt, response = row["prompt"], row["response"]
    if not as_text:
        prompt, response = json.loads(prompt)[0]["content"], json.loads(response)["message"]
    assert [prompt, response, *tuple(row)[2:]] == [stored] * 6 + ["\U0001f600"]


@pytest.mark.asyncio
async def test_log_request_persists_cost_and_usage(log_store: PostgresLogStore):
    usage: dict[str, Any] = {
        "prompt_tokens": 1000,
        "completion_tokens": 400,
        "reasoning_tokens": 200,
        "cache_read_tokens": 500,
        "cache_write_tokens": 250,
    }
    pricing = {
        "prompt": "0.15",
        "completion": "1.25",
        "input_cache_reads": "0.05",
        "input_cache_writes": "0.10",
    }
    expected_cost = calculate_cost(usage, pricing)

    await log_store.log_request(
        request_id="req-integration-1",
        model_id="integration-model",
        provider="gemini",
        prompt=[{"role": "user", "content": "hi"}],
        response={"message": "ok"},
        usage=usage,
        latency_ms=123,
        status_code=200,
        params={},
        metadata={"user_id": "integration-user"},
        pricing=pricing,
    )

    async with log_store.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT prompt_tokens, cache_read_tokens, cache_write_tokens, cost_usd
            FROM api_logs WHERE request_id=$1
            """,
            "req-integration-1",
        )

    assert row is not None
    assert row["prompt_tokens"] == 1000
    assert row["cache_read_tokens"] == 500
    assert row["cache_write_tokens"] == 250
    assert float(row["cost_usd"]) == pytest.approx(expected_cost or 0.0)


@pytest.mark.asyncio
async def test_user_turn_averages(log_store: PostgresLogStore):
    """Per-user avg turns: detail + bulk average num_turns / num_user_turns.

    AVG ignores the NULL turn counts of non-chat (string-prompt) requests, so a
    user with only non-chat rows reports None, and a user with no rows at all is
    omitted from the bulk result.
    """
    usage: dict[str, Any] = {"prompt_tokens": 1, "completion_tokens": 1}
    pricing = {"prompt": "0", "completion": "0"}

    async def _log(rid: str, user_id: str, prompt: Any) -> None:
        await log_store.log_request(
            request_id=rid,
            model_id="m",
            provider="p",
            prompt=prompt,
            response={"message": "ok"},
            usage=usage,
            latency_ms=10,
            status_code=200,
            params={},
            metadata={"user_id": user_id},
            pricing=pricing,
        )

    # user A: turns 3 (2 user) then 1 (1 user) -> avg_turns 2.0, avg_user_turns 1.5
    await _log(
        "a1",
        "u-A",
        [
            {"role": "user", "content": "q1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "q2"},
        ],
    )
    await _log("a2", "u-A", [{"role": "user", "content": "q3"}])
    # user B: a single non-chat (raw string) request -> NULL turn counts
    await _log("b1", "u-B", "raw completion prompt")

    # Turn averages are gated behind include_activity_stats; omitting it (the
    # default) skips the full-history scan and returns None.
    default_a = await log_store.get_user_detail_usage("u-A")
    assert default_a["avg_turns"] is None
    assert default_a["avg_user_turns"] is None

    detail_a = await log_store.get_user_detail_usage("u-A", include_activity_stats=True)
    assert detail_a["avg_turns"] == pytest.approx(2.0)
    assert detail_a["avg_user_turns"] == pytest.approx(1.5)

    detail_b = await log_store.get_user_detail_usage("u-B", include_activity_stats=True)
    assert detail_b["avg_turns"] is None
    assert detail_b["avg_user_turns"] is None

    bulk = await log_store.get_bulk_user_turn_averages(["u-A", "u-B", "u-missing"])
    assert bulk["u-A"]["avg_turns"] == pytest.approx(2.0)
    assert bulk["u-A"]["avg_user_turns"] == pytest.approx(1.5)
    # u-B has a row, but only NULL turn counts -> averages are None.
    assert bulk["u-B"]["avg_turns"] is None
    # u-missing has no rows at all -> omitted entirely.
    assert "u-missing" not in bulk


@pytest.mark.asyncio
async def test_user_ask_question_fractions(log_store: PostgresLogStore):
    """Per-user share of early-conversation requests whose ``tools`` offer an ask tool.

    Only requests within the first few turns (``num_turns <= ASK_QUESTION_TURN_CAP``)
    count, so a deep-turn request is excluded even if it offers the tool, and a
    user with only deep-turn requests is omitted. Matching is case-insensitive
    and spans the OpenAI (``function.name``) and Anthropic (``name``) tool
    shapes; requests with no tools or only non-ask tools do not count.
    """
    usage: dict[str, Any] = {"prompt_tokens": 1, "completion_tokens": 1}
    pricing = {"prompt": "0", "completion": "0"}
    # A prompt whose message count exceeds ASK_QUESTION_TURN_CAP (num_turns = 7).
    deep = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"} for i in range(7)]

    async def _log(rid: str, user_id: str, tools: Any, prompt: Any = None) -> None:
        await log_store.log_request(
            request_id=rid,
            model_id="m",
            provider="p",
            prompt=prompt or [{"role": "user", "content": "hi"}],  # default num_turns = 1
            response={"message": "ok"},
            usage=usage,
            latency_ms=10,
            status_code=200,
            params={} if tools is None else {"tools": tools},
            metadata={"user_id": user_id},
            pricing=pricing,
        )

    # user A: 4 early-turn requests (num_turns = 1), 2 offering an ask tool -> 0.5
    #  - OpenAI shape, mixed-case name (exercises case-insensitive match)
    await _log("a1", "u-A", [{"type": "function", "function": {"name": "AskUserQuestion"}}])
    #  - Anthropic shape (name at top level)
    await _log("a2", "u-A", [{"name": "question", "input_schema": {}}])
    #  - a non-ask tool -> does not count
    await _log("a3", "u-A", [{"type": "function", "function": {"name": "shell_command"}}])
    #  - no tools at all -> does not count
    await _log("a4", "u-A", None)
    #  - a DEEP-turn request (num_turns = 7 > cap) that offers an ask tool: EXCLUDED,
    #    so A stays at 2/4 (proves the turn cap).
    await _log("a5", "u-A", [{"type": "function", "function": {"name": "question"}}], deep)
    # user B: one early-turn request with only a non-ask tool -> 0.0
    await _log("b1", "u-B", [{"type": "function", "function": {"name": "read_file"}}])
    # user C: ONLY a deep-turn request (num_turns > cap) -> no early-conversation
    #         rows, so C is omitted from the bulk map and its detail fraction is None.
    await _log("c1", "u-C", [{"type": "function", "function": {"name": "question"}}], deep)

    # Gated behind include_activity_stats: the default skips the scan.
    assert (await log_store.get_user_detail_usage("u-A"))["ask_question_fraction"] is None
    detail_a = await log_store.get_user_detail_usage("u-A", include_activity_stats=True)
    assert detail_a["ask_question_fraction"] == pytest.approx(0.5)
    detail_b = await log_store.get_user_detail_usage("u-B", include_activity_stats=True)
    assert detail_b["ask_question_fraction"] == pytest.approx(0.0)
    detail_c = await log_store.get_user_detail_usage("u-C", include_activity_stats=True)
    assert detail_c["ask_question_fraction"] is None  # no early-conversation requests

    bulk = await log_store.get_bulk_user_ask_question_fractions(["u-A", "u-B", "u-C", "u-missing"])
    assert bulk["u-A"]["ask_question_fraction"] == pytest.approx(0.5)
    assert bulk["u-A"]["n_requests"] == 4  # deep-turn a5 excluded by the cap
    assert bulk["u-A"]["n_ask_requests"] == 2
    assert bulk["u-B"]["ask_question_fraction"] == pytest.approx(0.0)
    assert bulk["u-B"]["n_ask_requests"] == 0
    # u-C has only a deep-turn request, u-missing has no rows -> both omitted.
    assert "u-C" not in bulk
    assert "u-missing" not in bulk


@pytest.mark.asyncio
async def test_postgres_log_store_normalizes_nested_cached_tokens(log_store: PostgresLogStore):
    usage: dict[str, Any] = {
        "prompt_tokens": 13528,
        "completion_tokens": 98,
        "total_tokens": 13626,
        "prompt_tokens_details": {"cached_tokens": 13520},
        "completion_tokens_details": {"reasoning_tokens": 17},
    }

    await log_store.log_request(
        request_id="req-postgres-log-store-minimax-cache",
        model_id="minimax-m2.1",
        provider="minimax",
        prompt=[{"role": "user", "content": "hi"}],
        response={"message": "ok"},
        usage=usage,
        latency_ms=123,
        status_code=200,
        params={},
        metadata={"user_id": "integration-user"},
        pricing={"prompt": "0.15", "completion": "1.25", "input_cache_reads": "0.05"},
    )

    async with log_store.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT prompt_tokens, completion_tokens, reasoning_tokens, cache_read_tokens
            FROM api_logs WHERE request_id=$1
            """,
            "req-postgres-log-store-minimax-cache",
        )

    assert row is not None
    assert row["prompt_tokens"] == 13528
    assert row["completion_tokens"] == 98
    assert row["reasoning_tokens"] == 17
    assert row["cache_read_tokens"] == 13520


@pytest.mark.asyncio
async def test_postgres_log_store_routewise_bootstrap_rows_are_normalized(
    log_store: PostgresLogStore,
):
    now = dt.datetime.now(dt.UTC)
    async with log_store.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO api_logs (
                timestamp, request_id, model_id, provider,
                ttft_ms, latency_ms, status_code, error,
                prompt_tokens, completion_tokens, metadata
            )
            VALUES
                ($1, 'rw-bootstrap-newer', 'm', 'provider-a',
                 200, 500, 200, NULL, 1000, 100,
                 $2::jsonb),
                ($3, 'rw-bootstrap-older', 'm', 'provider-b',
                 NULL, 700, 500, 'boom', 1000, 0,
                 $4::jsonb),
                ($5, 'rw-bootstrap-too-old-for-limit', 'm', 'provider-old',
                 900, 1000, 200, NULL, 1000, 100,
                 $6::jsonb),
                ($7, 'rw-bootstrap-synthetic', 'm', 'provider-synthetic',
                 150, 400, 200, NULL, 1000, 100,
                 $8::jsonb)
            """,
            now,
            json.dumps({"endpoint_id": "m:provider-a"}),
            now - dt.timedelta(seconds=10),
            json.dumps(
                {
                    "routewise": {"primary_provider": "m:provider-b"},
                    "failed_attempts": [
                        {
                            "endpoint_id": "m:provider-c",
                            "error_type": "timeout",
                            "error": "deadline",
                        }
                    ],
                }
            ),
            now - dt.timedelta(seconds=20),
            json.dumps({"endpoint_id": "m:provider-old"}),
            # Synthetic probe row: must be excluded from the bootstrap so it
            # cannot skew replayed latency profiles / cost envelope.
            now - dt.timedelta(seconds=5),
            json.dumps({"endpoint_id": "m:provider-synthetic", "synthetic_probe": True}),
        )

    rows = await log_store.get_routewise_bootstrap_rows(
        model_ids=["m"],
        since=now - dt.timedelta(minutes=1),
        limit=2,
    )

    assert [row["endpoint_id"] for row in rows] == ["m:provider-b", "m:provider-a"]
    assert rows[0]["failed_attempts"] == (
        {
            "endpoint_id": "m:provider-c",
            "error_type": "timeout",
            "error": "deadline",
        },
    )

    all_rows = await log_store.get_routewise_bootstrap_rows(
        model_ids=["m"],
        since=now - dt.timedelta(minutes=1),
        limit=None,
    )
    assert [row["endpoint_id"] for row in all_rows] == [
        "m:provider-old",
        "m:provider-b",
        "m:provider-a",
    ]

    # The envelope replay wants token counts only. It skips the metadata
    # column -- the widest on the table, and decoded per row -- so the
    # metadata-derived fields come back unset while the synthetic-probe
    # exclusion, ordering and token counts are unchanged.
    lean_rows = await log_store.get_routewise_bootstrap_rows(
        model_ids=["m"],
        since=now - dt.timedelta(minutes=1),
        limit=None,
        include_metadata=False,
    )
    assert len(lean_rows) == len(all_rows)
    assert [row["timestamp"] for row in lean_rows] == [row["timestamp"] for row in all_rows]
    assert [row["prompt_tokens"] for row in lean_rows] == [row["prompt_tokens"] for row in all_rows]
    assert [row["completion_tokens"] for row in lean_rows] == [
        row["completion_tokens"] for row in all_rows
    ]
    assert all(row["endpoint_id"] is None for row in lean_rows)
    assert all(row["failed_attempts"] == () for row in lean_rows)
    # The synthetic probe row is filtered out of the bootstrap entirely.
    assert "m:provider-synthetic" not in [row["endpoint_id"] for row in all_rows]


@pytest.mark.asyncio
async def test_routewise_replays_the_returned_messages_attempt_without_changing_billed_usage(
    log_store: PostgresLogStore,
):
    since = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
    for model, surface, summary, expected in (
        (
            "retry",
            "anthropic_messages",
            {"attempts": 2, "returned_usage": {"prompt_tokens": 100, "completion_tokens": 10}},
            (100, 10),
        ),
        ("legacy", "anthropic_messages", {"attempts": 2}, (None, None)),
        ("cancelled", "anthropic_messages", {"cancelled_retry": True}, (None, None)),
        ("single", "anthropic_messages", {"attempts": 1}, (200, 20)),
        ("chat", "chat", {"attempts": 2}, (200, 20)),
    ):
        await log_store.log_request(
            request_id=f"rw-{model}",
            model_id=model,
            provider="example",
            prompt=[],
            response=None,
            usage={"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220},
            latency_ms=250,
            status_code=200,
            metadata={"surface": surface, "structured_output": summary, "endpoint_id": "endpoint"},
        )
        for with_metadata in (True, False):
            for limit in (None, 1):
                [row] = await log_store.get_routewise_bootstrap_rows(
                    model_ids=[model],
                    since=since,
                    limit=limit,
                    include_metadata=with_metadata,
                )
                assert (row["prompt_tokens"], row["completion_tokens"]) == expected
                assert row["endpoint_id"] == ("endpoint" if with_metadata else None)
        async with log_store.pool.acquire() as conn:
            billed = await conn.fetchrow(
                "SELECT prompt_tokens, completion_tokens FROM api_logs WHERE request_id=$1",
                f"rw-{model}",
            )
        assert tuple(billed) == (200, 20)


@pytest.mark.asyncio
@pytest.mark.parametrize("store_full_content", [False, True])
async def test_postgres_log_store_accepts_routewise_metadata_with_nonfinite_values(
    log_store: PostgresLogStore,
    store_full_content: bool,
):
    store = PostgresLogStore(log_store.pool, store_full_prompts=store_full_content)
    await store.log_request(
        request_id="req-routewise-inf",
        model_id="minimax-fast",
        provider="minimax",
        prompt=[{"role": "user", "content": "hi"}],
        response={"message": "ok", "score": float("inf")},
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        latency_ms=123,
        status_code=200,
        params={"tools": [{"type": "function", "score": float("nan")}]},
        metadata={
            "user_id": "integration-user",
            "routewise": {
                "selected_provider_type": "on_demand",
                "v_t": 0.01,
                "gain_c": float("-inf"),
                "gain_q": float("-inf"),
                "gain_a": 0.0,
                "theta_q": None,
            },
        },
        pricing={"prompt": "0.15", "completion": "1.25"},
        request_payload={"threshold": float("inf")},
    )

    async with log_store.pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT user_id, metadata, response, request_payload, tools
            FROM api_logs WHERE request_id=$1
            """,
            "req-routewise-inf",
        )

    assert row is not None
    assert row["user_id"] == "integration-user"
    metadata = json.loads(row["metadata"])
    assert metadata["routewise"]["selected_provider_type"] == "on_demand"
    assert metadata["routewise"]["gain_c"] is None
    assert metadata["routewise"]["gain_q"] is None
    assert json.loads(row["tools"])[0]["score"] is None
    if store_full_content:
        assert json.loads(row["response"])["score"] is None
        assert json.loads(row["request_payload"])["threshold"] is None
    else:
        assert row["response"] is None
        assert row["request_payload"] is None


@pytest.mark.asyncio
async def test_verify_api_key_against_real_database(log_store: PostgresLogStore, monkeypatch):
    # CI exports both for its database job; supply them when it has not, so
    # `make test-db` runs this too. Values CI sets are left as they are.
    from serving.config.settings import get_settings

    for name, value in (("USER_AUTH_ENABLED", "1"), ("API_KEY_SECRET", "integration-secret")):
        if not os.environ.get(name):
            monkeypatch.setenv(name, value)
    get_settings.cache_clear()

    plaintext_key = "hyi-integration-key"
    key_hash = hash_api_key(plaintext_key)
    key_prefix = plaintext_key[:12]
    user_id = "integration-user"

    async with log_store.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (id, email, password_hash, status, email_verified)
            VALUES ($1, $2, $3, 'active', TRUE)
            ON CONFLICT (id) DO UPDATE SET status = 'active', email_verified = TRUE
            """,
            user_id,
            "integration-user@example.com",
            "test-password-hash",
        )
        await conn.execute(
            """
            INSERT INTO api_keys (
                key_hash, key_prefix, user_id, user_name, quota_daily_cost_usd
            ) VALUES ($1, $2, $3, $4, $5)
            """,
            key_hash,
            key_prefix,
            user_id,
            "Integration User",
            Decimal("1000.00"),
        )

    pricing = {"prompt": "0.15", "completion": "1.25"}
    usage = {"prompt_tokens": 400, "completion_tokens": 200}
    await log_store.log_request(
        request_id="req-integration-2",
        model_id="integration-model",
        provider="gemini",
        prompt=[{"role": "user", "content": "ping"}],
        response={"message": "pong"},
        usage=usage,
        latency_ms=45,
        status_code=200,
        params={},
        metadata={"user_id": user_id},
        pricing=pricing,
    )

    op_store = PostgresOperationalStore(log_store.pool)
    await op_store.initialize()

    # Increment the daily cost counter (verify_api_key reads from user_daily_cost,
    # not api_logs)
    cost = calculate_cost(usage, pricing) or 0.0
    await add_cost(op_store, user_id, cost)

    mock_request = MagicMock(spec=Request)
    result = await verify_api_key(
        request=mock_request,
        authorization=f"Bearer {plaintext_key}",
        op_store=op_store,
        log_store=log_store,
    )

    assert result["user_id"] == user_id
    assert result["authenticated"] is True
    assert result["quota_remaining_cost_usd"] < 1000
