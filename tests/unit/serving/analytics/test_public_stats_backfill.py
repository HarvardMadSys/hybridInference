"""Backfilling the public stats checkpoints from api_logs archives."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.analytics import public_stats as ps, public_stats_backfill as bf
from tests.fixtures.site_reports import ExampleStats, install_stats


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    install_stats(monkeypatch)


T0 = datetime(2026, 7, 8, 5, 38, tzinfo=UTC)  # a Wednesday
W = date(2026, 7, 6)

CSV_HEADER = (
    "id,timestamp,model_id,prompt_tokens,completion_tokens,cache_read_tokens,prompt,"
    "status_code,user_id,metadata,last_user_msg_chars,last_user_msg_hash\n"
)


def _csv_line(row_id, ts, *, prompt="", status=200, user="u1", metadata="{}", h=""):
    out = io.StringIO()
    csv.writer(out).writerow(
        [row_id, ts, "glm-5.1", 100, 10, 80, prompt, status, user, metadata, 30, h]
    )
    return out.getvalue()


class _Resolver:
    def resolve(self, ip):
        return {"1.1.1.1": ("FRA", "FR", "EU"), "2.2.2.2": ("KEN", "KE", "AF")}.get(
            ip, ("?", "?", "?")
        )


def _row(row_id, ts=T0, **overrides):
    fields = {
        "id": row_id,
        "timestamp": ts,
        "status_code": 200,
        "model_id": "glm-5.1",
        "user_id": "u1",
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "cache_read_tokens": 80,
        "metadata": {"ip": "1.1.1.1", "user_agent": "claude-cli/2.1"},
        "last_user_msg_hash": None,
        "last_user_msg_chars": None,
        "prompt": None,
    }
    fields.update(overrides)
    return bf.LogRow(**fields)


def _backfill(tables=bf.TABLES, **kwargs):
    return bf.Backfill(
        tables=frozenset(tables),
        range_from=kwargs.pop("range_from", None),
        range_until=kwargs.pop("range_until", None),
        resolver=_Resolver(),
        **kwargs,
    )


# --- reading ---------------------------------------------------------------------


def test_csv_reads_concatenated_archives_and_their_nulls():
    stream = (
        CSV_HEADER
        + _csv_line(1, "2026-07-08 05:38:06.239056+00", prompt='[{"role": "user"}]')
        + CSV_HEADER
        + _csv_line(2, "2026-07-08 06:00:00+00", user="", metadata='{"agent": "x"}')
    )
    rows = [bf.parse_row(r) for r in bf.read_csv(io.StringIO(stream, newline=""))]
    assert [r.id for r in rows] == [1, 2]
    assert rows[0].timestamp == datetime(2026, 7, 8, 5, 38, 6, 239056, tzinfo=UTC)
    assert rows[0].cache_read_tokens == 80
    assert rows[1].user_id is None
    assert rows[1].metadata == {"agent": "x"}
    assert rows[1].last_user_msg_hash is None


def test_csv_without_a_header_is_refused():
    with pytest.raises(ValueError, match="header"):
        list(bf.read_csv(io.StringIO(_csv_line(1, "2026-07-08 05:38:06+00"))))


def test_jsonl_reads_stringified_and_native_values():
    old = {
        "id": "20597008",
        "timestamp": "2026-11-27T22:19:28.918578+00:00",
        "status_code": "200",
        "prompt_tokens": "112395",
        "completion_tokens": "8",
        "cache_read_tokens": "None",
        "user_id": "None",
        "metadata": '{"ip": "1.1.1.1"}',
        "last_user_msg_hash": "-5654398088510103259",
    }
    new = {"id": 3, "timestamp": "2026-11-27T22:19:29+00:00", "metadata": {"ip": "2.2.2.2"}}
    lines = io.StringIO(json.dumps(old) + "\n\n" + json.dumps(new) + "\n")
    first, second = (bf.parse_row(r) for r in bf.read_jsonl(lines))
    assert first.id == 20597008
    assert first.user_id is None
    assert first.cache_read_tokens == 0
    assert first.metadata == {"ip": "1.1.1.1"}
    assert first.last_user_msg_hash == -5654398088510103259
    assert second.metadata == {"ip": "2.2.2.2"}
    assert second.status_code is None


def test_unreadable_rows_are_skipped():
    assert bf.parse_row({"id": "id", "timestamp": "timestamp"}) is None
    assert bf.parse_row({"id": "1", "timestamp": ""}) is None


@pytest.mark.parametrize(
    ("prompt", "text"),
    [
        (
            json.dumps([{"role": "user", "content": "first"}, {"role": "user", "content": "x"}]),
            "x",
        ),
        (
            json.dumps(
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "a"},
                            {"type": "image_url"},
                            {"type": "input_text", "text": "b"},
                        ],
                    },
                    {"role": "assistant", "content": "ignored"},
                ]
            ),
            "a\nb",
        ),
        (json.dumps([{"role": "user", "content": "y" * 7000}]), "y" * bf.MAX_MESSAGE_CHARS),
        ("plain text", None),
        ("[not json", None),
        (json.dumps([{"role": "system", "content": "s"}]), None),
        (None, None),
    ],
)
def test_last_user_message_reads_as_the_sample_query(prompt, text):
    assert bf.last_user_message(prompt) == text


# --- aggregation -----------------------------------------------------------------


def test_counts_each_row_once_in_range_and_skips_probes():
    backfill = _backfill(range_from=T0, range_until=T0 + timedelta(days=1))
    backfill.add(_row(1))
    backfill.add(_row(1))  # the same row from an overlapping archive
    backfill.add(_row(2, ts=T0 - timedelta(seconds=1)))
    backfill.add(_row(3, ts=T0 + timedelta(days=1)))
    backfill.add(_row(4, metadata={"synthetic_probe": True, "ip": "1.1.1.1"}))
    backfill.add(_row(5, status_code=500, metadata={"ip": "2.2.2.2"}))
    backfill.add(_row(6, metadata={"auto": {"requested": "auto"}, "ip": "9.9.9.9"}))
    assert backfill.rows_read == 7
    assert backfill.rows_counted == 4
    assert backfill.duplicates == 1
    assert backfill.outside == 2
    day = T0.date()
    assert backfill.daily == {(day, "glm-5.1"): [1, 100, 10, 80], (day, "auto"): [1, 100, 10, 80]}
    key = ps.account_key("u1")
    assert backfill.clients == {
        (W, key, "", "claude-cli/2.1"): [1, 110],
        (W, key, "", ""): [1, 110],
    }
    # Failed requests count toward countries, as the rollup counts them; an
    # unresolved address does not.
    assert backfill.countries == {(W, "FRA", "EU"): 1, (W, "KEN", "AF"): 1}
    assert backfill.effective_until() == T0 + timedelta(days=1)


def test_deleted_accounts_are_not_named_but_still_counted():
    backfill = _backfill(accounts=frozenset({"u1"}))
    backfill.add(_row(1, user_id="gone", last_user_msg_hash=1, last_user_msg_chars=20))
    backfill.add(_row(2, user_id=None))
    assert backfill.deleted_account_rows == 1
    assert sum(c[0] for c in backfill.daily.values()) == 2
    assert [k[1] for k in backfill.clients] == [""]
    assert not backfill.candidates


def test_language_sample_keeps_the_smallest_hashes_from_their_first_rows():
    backfill = _backfill(tables=["languages"])
    german = json.dumps(
        [
            {
                "role": "user",
                "content": "Guten Tag, können Sie mir bitte erklären, warum der Server "
                "nach dem Update abstürzt und wie ich das Limit richtig einstelle?",
            }
        ]
    )
    for i in range(ps.stats_policy().language_sample_per_account + 3):
        backfill.add(
            _row(100 + i, last_user_msg_hash=50 - i, last_user_msg_chars=90, prompt=german)
        )
    # A later copy of a held hash with a lower id replaces its text.
    backfill.add(_row(1, last_user_msg_hash=40, last_user_msg_chars=90, prompt="[]"))
    # Out of the sample's bounds: too short, too long.
    backfill.add(_row(500, last_user_msg_hash=-9, last_user_msg_chars=7, prompt=german))
    backfill.add(_row(501, last_user_msg_hash=-8, last_user_msg_chars=8001, prompt=german))
    held = backfill.candidates[(W, "u1")]
    assert sorted(held.rows) == list(range(40, 48))
    assert held.rows[40] == (1, None)
    rows, messages = backfill.language_rows()
    assert messages == {W: ps.stats_policy().language_sample_per_account - 1}
    assert rows == [(W, ps.account_key("u1"), "de")]


# --- guarded writes --------------------------------------------------------------


def _conn(
    *,
    overlap=(),
    live=None,
    retained_days=(),
    first_log=None,
    checkpointed=(),
    geo_from=None,
):
    async def fetch(sql, *args):
        if sql is bf.LEDGER_OVERLAP_SQL:
            return list(overlap)
        if sql is bf.RETAINED_DAYS_SQL:
            return [{"day": d} for d in retained_days if d in args[0]]
        if sql is bf.CHECKPOINTED_WEEKS_SQL:
            return [{"week": w} for w in checkpointed if w in args[0]]
        raise AssertionError(sql)

    async def fetchval(sql, *args):
        if sql is bf.LOGS_IN_RANGE_SQL:
            return live
        if sql is bf.FIRST_LOG_SQL:
            return first_log
        if sql is bf.GEO_COVERED_FROM_SQL:
            return geo_from
        raise AssertionError(sql)

    conn = MagicMock()
    conn.fetch = AsyncMock(side_effect=fetch)
    conn.fetchval = AsyncMock(side_effect=fetchval)
    conn.execute = AsyncMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    return conn


def _three_weeks():
    backfill = _backfill(accounts=frozenset({"u1"}))
    for i in range(3):
        backfill.add(_row(i + 1, ts=T0 + timedelta(weeks=i)))
    return backfill


@pytest.mark.asyncio
async def test_writes_every_table_and_records_the_range():
    conn = _conn(geo_from=datetime(2026, 9, 1, tzinfo=UTC))
    summary = await bf.check_and_write(conn, _three_weeks(), source="a.csv", dry_run=False)
    assert summary["written"] is True
    assert summary["daily"] == {"days": 3, "requests": 3, "tokens": 330}
    assert summary["countries"]["countries"] == 1
    statements = [c.args[0] for c in conn.execute.await_args_list]
    assert statements == [
        bf.UPSERT_DAILY_SQL,
        bf.UPSERT_CLIENT_SQL,
        bf.UPSERT_COUNTRY_SQL,
        bf.LEDGER_INSERT_SQL,
    ]
    ledger = conn.execute.await_args_list[-1].args
    assert ledger[1:] == (
        sorted(bf.TABLES),
        None,
        T0 + timedelta(weeks=2, microseconds=1),
        3,
        "a.csv",
    )
    daily = conn.execute.await_args_list[0].args
    assert daily[1] == [T0.date() + timedelta(weeks=i) for i in range(3)]
    assert daily[3:] == ([1, 1, 1], [100] * 3, [10] * 3, [80] * 3)


@pytest.mark.asyncio
async def test_dry_run_checks_but_writes_nothing():
    conn = _conn()
    summary = await bf.check_and_write(conn, _three_weeks(), source="", dry_run=True)
    assert summary["written"] is False
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("conn_kwargs", "reason"),
    [
        (
            {"overlap": [{"id": 7, "tables": ["daily"], "range_from": None, "range_until": T0}]},
            "earlier backfill",
        ),
        ({"live": T0}, "api_logs still holds"),
        # A day inside the range was already counted by the prune.
        ({"retained_days": [T0.date() + timedelta(weeks=1)]}, "already counted"),
        ({"first_log": T0 + timedelta(weeks=2, days=1)}, "still reaches week"),
        ({"checkpointed": [W + timedelta(weeks=1)]}, "already have a client"),
    ],
)
async def test_refuses_to_count_anything_twice(conn_kwargs, reason):
    conn = _conn(**conn_kwargs)
    with pytest.raises(bf.BackfillRefused, match=reason):
        await bf.check_and_write(conn, _three_weeks(), source="", dry_run=False)
    conn.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_first_and_last_day_and_week_may_be_split():
    first, last = T0.date(), T0.date() + timedelta(weeks=2)
    conn = _conn(
        retained_days=[first, last],
        checkpointed=[W, W + timedelta(weeks=2)],
        first_log=T0 + timedelta(weeks=3),
    )
    summary = await bf.check_and_write(conn, _three_weeks(), source="", dry_run=False)
    assert summary["written"] is True


@pytest.mark.asyncio
async def test_nothing_in_range_is_refused():
    with pytest.raises(bf.BackfillRefused, match="no row"):
        await bf.check_and_write(_conn(), _backfill(), source="", dry_run=True)


def test_cli_rejects_unknown_tables():
    with pytest.raises(SystemExit):
        bf.cli(["--format", "csv", "--tables", "daily,bogus"])


@pytest.mark.asyncio
async def test_a_country_under_two_continents_is_written_as_one_row():
    backfill = _backfill(tables=frozenset({"countries"}))
    backfill.add(_row(1))
    [(week, country, continent)] = backfill.countries
    backfill.countries[(week, country, "?")] = 5
    conn = _conn()
    summary = await bf.check_and_write(conn, backfill, source="", dry_run=False)
    [upsert] = [c.args for c in conn.execute.await_args_list if c.args[0] is bf.UPSERT_COUNTRY_SQL]
    assert upsert[1:] == ([week], [country], [continent], [6])
    assert summary["countries"]["rows"] == 1


async def test_disabled_language_backfill_refuses_before_connect_or_read(monkeypatch):
    import asyncpg

    install_stats(monkeypatch, ExampleStats(language_sample_per_account=0))
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    assert await bf._main(MagicMock(tables=["languages"])) == 2
    connect.assert_not_awaited()
    with pytest.raises(bf.BackfillRefused, match="disabled"):
        bf._Candidates().offer(1, 1, "not to be read")
