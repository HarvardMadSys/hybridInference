"""Public usage snapshot: aggregation, privacy thresholds and storage."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.analytics import public_stats as ps
from serving.analytics.public_stats import ClientRow
from tests.fixtures.site_reports import ExampleStats, install_stats


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    install_stats(monkeypatch)


START = datetime(2026, 7, 31, 7, 33, tzinfo=UTC)  # a Friday
END = datetime(2026, 8, 12, 14, 0, tzinfo=UTC)  # a Wednesday
W1, W2, W3 = date(2026, 7, 27), date(2026, 8, 3), date(2026, 8, 10)


def _client(week, user, agent=None, ua=None, requests=20, tokens=1000):
    return ClientRow(
        week=week, user_id=user, agent=agent, user_agent=ua, requests=requests, tokens=tokens
    )


def test_weeks_cover_partial_first_and_last_weeks():
    assert ps.weeks_between(START, END) == [W1, W2, W3]
    assert ps.week_start(date(2026, 8, 9)) == W2  # Sunday belongs to the Monday before


def test_a_window_with_no_time_in_it_has_the_week_it_starts_in():
    """A snapshot in the first hour of a week, with nothing logged before that hour."""
    monday = datetime(2026, 8, 10, tzinfo=UTC)
    assert ps.weeks_between(monday, monday) == [W3]
    # A request of the hour under way starts the window after it ends.
    assert ps.weeks_between(monday + timedelta(minutes=10), monday) == [W3]
    assert ps.build_daily([], monday, monday) == []


def test_daily_rows_are_zero_filled_across_the_window():
    rows = [{"day": date(2026, 8, 2), "input_tokens": 100, "output_tokens": 5, "requests": 3}]
    daily = ps.build_daily(rows, START, END)
    assert daily[0]["date"] == "2026-07-31"
    assert daily[-1]["date"] == "2026-08-12"
    assert len(daily) == 13
    assert daily[2] == {
        "date": "2026-08-02",
        "input_tokens": 100,
        "output_tokens": 5,
        "requests": 3,
    }
    assert daily[0]["requests"] == 0


def test_daily_sums_every_model_of_a_day():
    day = date(2026, 8, 2)
    rows = [
        {"day": day, "model": "a", "input_tokens": 100, "output_tokens": 5, "requests": 3},
        {"day": day, "model": "b", "input_tokens": 20, "output_tokens": 1, "requests": 2},
    ]
    daily = ps.build_daily(rows, START, END)
    assert daily[2] == {
        "date": "2026-08-02",
        "input_tokens": 120,
        "output_tokens": 6,
        "requests": 5,
    }


CATALOG = {
    "models": [
        {"id": "open-model", "aliases": ["open-alias"]},
        {"id": "pro-model", "required_role": "pro"},
        {"id": "internal-model", "required_role": "internal", "aliases": ["internal-alias"]},
        {"id": "admin-model", "required_role": "admin"},
        {"id": "flagged-model", "admin_only": True},
        {"id": "typo-model", "required_role": "everyone"},
        {"id": "hidden-at-runtime"},
        {"id": "opened-at-runtime", "required_role": "internal"},
    ],
    "auto": {
        "default_profile": "coding",
        "profiles": {
            "coding": {"candidates": [{"model": "internal-model"}, {"model": "open-model"}]},
            "lab": {"candidates": [{"model": "internal-model"}]},
        },
    },
}


def test_public_model_names_follow_the_role_a_pro_account_has():
    names = ps.public_model_names(
        CATALOG, {"hidden-at-runtime": "internal", "opened-at-runtime": "free"}
    )
    assert names == {
        "open-model": "open-model",
        "open-alias": "open-model",
        "pro-model": "pro-model",
        "opened-at-runtime": "opened-at-runtime",
        # A tier is named when any of its candidates is; bare auto is its default tier.
        "auto-coding": "auto-coding",
        "auto": "auto",
    }


def test_a_model_reserved_for_an_application_is_not_public(monkeypatch):
    """Its traffic is the application's, whatever role the model asks for."""
    monkeypatch.setenv(
        "API_KEY_AUTHORIZATION_RESERVED_MODELS",
        "agent.example.org=open-model, agent.example.org=internal-model",
    )

    names = ps.public_model_names(CATALOG, {})

    assert "open-model" not in names and "open-alias" not in names
    assert names["pro-model"] == "pro-model"
    # Neither tier has a public candidate left.
    assert not any(name.startswith("auto") for name in names)


def test_public_model_names_ignore_an_unusable_auto_section():
    names = ps.public_model_names({**CATALOG, "auto": {"profiles": "nope"}}, {})
    assert not any(name.startswith("auto") for name in names)
    assert names["open-model"] == "open-model"


def test_models_name_public_models_and_pool_the_rest():
    d1, d2 = date(2026, 7, 31), date(2026, 8, 12)
    rows = [
        {"day": d1, "model": "open-alias", "input_tokens": 90, "output_tokens": 10, "requests": 2},
        {"day": d2, "model": "open-model", "input_tokens": 9, "output_tokens": 1, "requests": 1},
        {"day": d1, "model": "pro-model", "input_tokens": 500, "output_tokens": 0, "requests": 1},
        {
            "day": d1,
            "model": "internal-model",
            "input_tokens": 7,
            "output_tokens": 0,
            "requests": 1,
        },
        {"day": d2, "model": "retired-model", "input_tokens": 3, "output_tokens": 0, "requests": 4},
        {"day": d2, "model": None, "input_tokens": 1, "output_tokens": 0, "requests": 1},
    ]
    out = ps.build_models(rows, START, END, ps.public_model_names(CATALOG, {}))
    assert [m["name"] for m in out["items"]] == ["pro-model", "open-model"]
    open_model = out["items"][1]
    assert open_model["requests"] == 3
    assert open_model["tokens"] == 110
    assert len(open_model["daily_tokens"]) == 13
    assert open_model["daily_tokens"][0] == 100
    assert open_model["daily_tokens"][-1] == 10
    assert open_model["daily_requests"][1:-1] == [0] * 11
    assert out["other"]["requests"] == 6
    assert out["other"]["tokens"] == 11
    assert out["other"]["daily_requests"][0] == 1
    assert out["other"]["daily_requests"][-1] == 5
    assert "internal-model" not in json.dumps(out)
    assert "retired-model" not in json.dumps(out)


def test_models_without_other_traffic_publish_null_other():
    rows = [
        {
            "day": date(2026, 8, 1),
            "model": "open-model",
            "input_tokens": 1,
            "output_tokens": 1,
            "requests": 1,
        }
    ]
    out = ps.build_models(rows, START, END, {"open-model": "open-model"})
    assert out["other"] is None
    assert ps.build_models([], START, END, {}) == {"items": [], "other": None}


def test_countries_count_weekly_activity_and_hide_exact_volumes():
    rows = [
        {"week": W2, "country_code": "USA", "continent_code": "NA", "requests": 900},
        {"week": W2, "country_code": "DEU", "continent_code": "EU", "requests": 100},
        {"week": W3, "country_code": "DEU", "continent_code": "EU", "requests": 99},
        {"week": W3, "country_code": "KEN", "continent_code": "AF", "requests": 1},
        {"week": W3, "country_code": "NZL", "continent_code": "OC", "requests": 0},
    ]
    out = ps.build_countries(rows, [W1, W2, W3])
    assert out["total"] == 3
    assert out["total_min_requests"] == 2  # USA 900, DEU 199
    assert out["continents"] == 3
    assert out["weekly"] == [
        {"any": 0, "min_requests": 0},
        {"any": 2, "min_requests": 2},
        {"any": 2, "min_requests": 0},
    ]
    assert out["top"][0] == {"code": "USA", "alpha2": "US", "share": 0.818182}
    by_code = {c["code"]: c for c in out["all"]}
    assert by_code["USA"]["level"] == 5
    assert by_code["KEN"]["level"] == 1
    assert by_code["KEN"]["alpha2"] == "KE"
    assert all(set(c) == {"code", "alpha2", "continent", "level"} for c in out["all"])


def test_agents_count_clients_and_products_with_thresholds():
    rows = [
        # Claude Code from three accounts, across two User-Agent versions.
        _client(W2, "a", "Claude", "claude-cli/2.1.289 (external, cli)"),
        _client(W2, "b", None, "claude-cli/2.1.292 (external, cli)"),
        _client(W3, "c", None, "claude-cli/2.1.292 (external, cli)", tokens=5000),
        # pi from one account: the product counts, its account count is withheld.
        _client(W3, "a", "pi", "OpenAI/JS 6.35.0", requests=12),
        # A custom client under the request threshold, and a generic SDK.
        _client(W3, "d", None, "my-bot/1.0", requests=9),
        _client(W3, "e", None, "python-requests/2.32.5", requests=500, tokens=3000),
        # A chat app is a client but not an agent product.
        _client(W3, "f", None, "doc_assistant", requests=10, tokens=10),
    ]
    out = ps.build_agents(rows, [W1, W2, W3])
    assert out["clients_total"] == 2  # claude-cli, doc_assistant; my-bot is under 10
    assert out["clients_multi_account"] == 1
    assert out["products_total"] == 2  # Claude Code, pi
    assert out["weekly"] == [
        {"clients": 0, "products": 0},
        {"clients": 1, "products": 1},
        {"clients": 2, "products": 2},
    ]
    products = {p["name"]: p for p in out["products"]}
    assert products["Claude Code"] == {
        "name": "Claude Code",
        "kind": "coding",
        "tokens": 7000,
        "accounts": 3,
    }
    assert products["pi"]["accounts"] is None
    assert products["Docs assistant"]["kind"] == "chat"
    shares = {k["kind"]: k["token_share"] for k in out["kinds"]}
    assert [k["kind"] for k in out["kinds"]] == list(ps.catalog.KINDS)
    assert shares["direct"] == pytest.approx(3000 / 12010, abs=1e-6)
    assert out["kind_weekly"][0] == dict.fromkeys(ps.catalog.KINDS, 0.0)


def test_languages_withhold_small_counts():
    by_week = {
        W2: {"a": {"en"}, "b": {"en", "zh"}, "c": {"en", "zh"}, "d": set()},
        W3: {"a": {"en"}, "e": {"zh"}, "f": {"lt"}},
    }
    out = ps.build_languages(by_week, [W1, W2, W3], messages=40)
    assert out["total"] == 3
    assert out["weekly"] == [0, 2, 3]
    assert out["items"] == [
        {"code": "en", "accounts": 3},
        {"code": "zh", "accounts": 3},
        {"code": "lt", "accounts": None},
    ]
    assert out["accounts_classified"] == 5
    assert out["accounts_non_english"] == 4
    assert out["messages_sampled"] == 40


def test_payload_is_aggregate_only():
    payload = ps.build_payload(
        generated_at=END,
        start=START,
        end=END,
        daily_rows=[
            {
                "day": date(2026, 8, 3),
                "input_tokens": 1000,
                "output_tokens": 10,
                "requests": 4,
                "cached_tokens": 900,
            }
        ],
        client_rows=[_client(W2, "secret-user-id", "Claude", "claude-cli/2.1.289 (secret-host)")],
        country_rows=[{"week": W2, "country_code": "USA", "continent_code": "NA", "requests": 4}],
        languages_by_week=None,
        messages_sampled=0,
        registrations_row={"approved": 12, "waiting": 7},
    )
    assert payload["schema_version"] == 1
    assert payload["weeks"] == ["2026-07-27", "2026-08-03", "2026-08-10"]
    assert payload["first_week_partial"] is True
    assert payload["last_week_partial"] is True
    assert payload["totals"] == {
        "tokens": 1010,
        "input_tokens": 1000,
        "output_tokens": 10,
        "requests": 4,
        "accounts": 1,
        "cached_input_share": 0.9,
    }
    assert payload["registrations"] == {"approved": 12, "waiting": 7}
    assert payload["languages"] is None
    assert payload["models"] is None
    text = json.dumps(payload)
    assert "secret-user-id" not in text
    assert "secret-host" not in text


def test_registrations_count_every_active_and_pending_account():
    sql = " ".join(ps.REGISTRATIONS_SQL.split())
    assert "status = 'active'" in sql
    assert "status = 'pending_approval'" in sql
    # No role or email-verification filter: every account counts.
    assert sql.endswith("FROM users")


def test_retained_day_bounds_keep_a_partial_last_day():
    assert ps.retained_day_bounds(START, END) == (date(2026, 7, 31), date(2026, 8, 13))
    midnight = datetime(2026, 8, 12, tzinfo=UTC)
    assert ps.retained_day_bounds(START, midnight) == (date(2026, 7, 31), date(2026, 8, 12))


@pytest.mark.asyncio
async def test_pruned_rows_still_count_in_request_and_token_totals():
    conn = _fake_conn(
        first_retained=date(2026, 7, 20),
        retained_rows=[
            {
                "day": date(2026, 7, 20),
                "model": "glm-4.6",
                "input_tokens": 80,
                "output_tokens": 20,
                "requests": 10,
                "cached_tokens": 8,
            }
        ],
    )
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["window"]["start"] == "2026-07-20T00:00:00+00:00"
    assert payload["totals"]["requests"] == 12
    assert payload["totals"]["tokens"] == 155
    assert payload["totals"]["cached_input_share"] == round(8 / 130, 6)
    retained_call = next(
        c for c in conn.fetch.await_args_list if c.args[0] is ps.RETAINED_DAILY_SQL
    )
    assert retained_call.args[1:] == (date(2026, 7, 20), date(2026, 8, 13))


@pytest.mark.asyncio
async def test_retained_blank_model_and_datetime_day_still_count():
    conn = _fake_conn(
        first_retained=datetime(2026, 7, 20, 15, tzinfo=UTC),
        retained_rows=[
            {
                "day": datetime(2026, 7, 20, tzinfo=UTC),
                "model": "",
                "input_tokens": 4,
                "output_tokens": 1,
                "requests": 1,
                "cached_tokens": 0,
            }
        ],
    )
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["window"]["start"] == "2026-07-20T00:00:00+00:00"
    # Live fixture is 2 requests / 55 tokens; the blank model still adds.
    assert payload["totals"]["requests"] == 3
    assert payload["totals"]["tokens"] == 60
    assert payload["daily"][0] == {
        "date": "2026-07-20",
        "input_tokens": 4,
        "output_tokens": 1,
        "requests": 1,
    }


def test_payload_without_registrations_publishes_null():
    payload = ps.build_payload(
        generated_at=END,
        start=START,
        end=END,
        daily_rows=[],
        client_rows=[],
        country_rows=[],
        languages_by_week=None,
        messages_sampled=0,
    )
    assert payload["registrations"] is None


def _fake_conn(
    *,
    server_version="160004",
    sample_texts=None,
    sample_by_week=None,
    overrides_table=True,
    retained_rows=None,
    first_retained=None,
    first_log=START,
    live_clients=None,
    retained_languages=None,
    retained_language_samples=None,
    retained_clients=None,
    geo_from=None,
    previous=None,
    retained_countries=None,
    live_countries=None,
    before_retained=None,
    before_logs=None,
):
    sample_texts = sample_texts or []

    def in_weeks(rows, lo, hi):
        return [r for r in rows or [] if lo <= ps._as_date(r["week"]) < hi]

    async def fetch(sql, *args):
        if sql is ps.DAILY_SQL:
            return [
                {
                    "day": date(2026, 8, 3),
                    "model": "internal-model",
                    "input_tokens": 50,
                    "output_tokens": 5,
                    "requests": 2,
                    "cached_tokens": 0,
                }
            ]
        if sql is ps.RETAINED_DAILY_SQL:
            return retained_rows or []
        if sql is ps.RETAINED_LANGUAGE_SQL:
            return in_weeks(retained_languages, *args)
        if sql is ps.RETAINED_LANGUAGE_SAMPLE_SQL:
            return in_weeks(retained_language_samples, *args)
        if sql is ps.RETAINED_CLIENT_SQL:
            return in_weeks(retained_clients, *args)
        if sql is ps.RETAINED_COUNTRY_SQL:
            return retained_countries or []
        if sql is ps.CLIENTS_SQL:
            if live_clients is not None:
                return live_clients
            return [
                {
                    "week": W2,
                    "user_id": "u1",
                    "agent": "Claude",
                    "user_agent": "claude-cli/2.1",
                    "requests": 20,
                    "tokens": 55,
                }
            ]
        if sql is ps.COUNTRIES_SQL:
            if live_countries is not None:
                return live_countries
            return [{"week": W2, "country_code": "FRA", "continent_code": "EU", "requests": 2}]
        if sql is ps.VISIBILITY_OVERRIDES_SQL:
            return [{"model_id": "internal-model", "required_role": "free"}]
        assert "jsonb_array_elements" in sql
        texts = sample_texts
        if sample_by_week is not None:
            texts = sample_by_week.get(ps.week_start(args[0].date()), [])
        return [{"user_id": "u1", "text": t} for t in texts]

    async def fetchval(sql, *args):
        if sql == "SHOW server_version_num":
            return server_version
        if sql is ps.VISIBILITY_OVERRIDES_TABLE_SQL:
            return overrides_table
        if sql is ps.RETAINED_FIRST_DAY_SQL:
            return first_retained
        if sql is ps.GEO_COVERED_FROM_SQL:
            return geo_from
        assert sql is ps.FIRST_LOG_SQL
        return first_log

    async def fetchrow(sql, *args):
        if sql is ps.PREVIOUS_SNAPSHOT_SQL:
            return previous
        zero = {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        if sql is ps.RETAINED_TOTALS_BEFORE_SQL:
            return before_retained or zero
        if sql is ps.LOG_TOTALS_BEFORE_SQL:
            return before_logs or zero
        assert sql is ps.REGISTRATIONS_SQL
        return {"approved": 40, "waiting": 9}

    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetch = AsyncMock(side_effect=fetch)
    conn.fetchval = AsyncMock(side_effect=fetchval)
    conn.fetchrow = AsyncMock(side_effect=fetchrow)
    return conn


@pytest.mark.asyncio
async def test_compute_snapshot_reads_from_the_first_log_to_the_hour():
    texts = [
        "Bonjour, pouvez-vous m'expliquer pourquoi le serveur renvoie une erreur après le déploiement ?",
        "Merci, et comment puis-je configurer la limite de requêtes pour chaque utilisateur ?",
    ]
    conn = _fake_conn(sample_texts=texts)
    now = datetime(2026, 8, 12, 14, 27, tzinfo=UTC)
    payload = await ps.compute_snapshot(conn, now=now)
    assert payload["window"]["start"] == START.isoformat()
    assert payload["window"]["end"] == "2026-08-12T14:00:00+00:00"
    assert payload["countries"]["total"] == 1
    assert payload["registrations"] == {"approved": 40, "waiting": 9}
    assert payload["agents"]["products"][0]["name"] == "Claude Code"
    assert payload["languages"]["items"] == [{"code": "fr", "accounts": None}]
    sample_calls = [c for c in conn.fetch.await_args_list if "jsonb_array_elements" in c.args[0]]
    assert len(sample_calls) == 3  # one per week in the window
    assert "pg_input_is_valid" in sample_calls[0].args[0]
    assert sample_calls[0].args[3] == ps.stats_policy().language_sample_per_account
    # Without the catalog there is no per-model section.
    assert payload["models"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("overrides_table", "named"), [(True, True), (False, False)])
async def test_compute_snapshot_names_models_after_runtime_overrides(overrides_table, named):
    conn = _fake_conn(overrides_table=overrides_table)
    payload = await ps.compute_snapshot(
        conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC), models_config=CATALOG
    )
    models = payload["models"]
    if named:
        # The override opens internal-model, so it is named.
        assert [m["name"] for m in models["items"]] == ["internal-model"]
        assert models["other"] is None
    else:
        assert models["items"] == []
        assert models["other"]["tokens"] == 55
    queried = [c.args[0] for c in conn.fetch.await_args_list]
    assert (ps.VISIBILITY_OVERRIDES_SQL in queried) is overrides_table


@pytest.mark.asyncio
async def test_languages_are_omitted_when_prompts_are_not_stored():
    conn = _fake_conn(server_version="150008", sample_texts=[])
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["languages"] is None
    sample_sql = next(
        c.args[0] for c in conn.fetch.await_args_list if "jsonb_array_elements" in c.args[0]
    )
    assert "pg_input_is_valid" not in sample_sql


@pytest.mark.asyncio
async def test_store_snapshot_inserts_and_prunes_in_one_transaction():
    conn = MagicMock()
    conn.execute = AsyncMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    await ps.store_snapshot(conn, {"schema_version": 1})
    calls = [c.args for c in conn.execute.await_args_list]
    assert calls[-2] == (ps.INSERT_SNAPSHOT_SQL, '{"schema_version":1}')
    assert calls[-1] == (ps.PRUNE_SNAPSHOTS_SQL, ps.KEEP_SNAPSHOTS)


_FRENCH = [
    "Bonjour, pouvez-vous m'expliquer pourquoi le serveur renvoie une erreur après le déploiement ?",
    "Merci, et comment puis-je configurer la limite de requêtes pour chaque utilisateur ?",
]


@pytest.mark.asyncio
async def test_missing_prompt_text_does_not_wipe_a_language_checkpoint():
    conn = _fake_conn(
        sample_texts=[],
        retained_languages=[{"week": W2, "account_key": ps.account_key("old"), "language": "de"}],
        retained_language_samples=[{"week": W2, "messages_sampled": 6}],
    )
    held: list[ps.RetentionWrite] = []
    payload = await ps.compute_snapshot(
        conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC), retention_out=held
    )
    assert [item["code"] for item in payload["languages"]["items"]] == ["de"]
    assert payload["languages"]["messages_sampled"] == 6
    assert W2 not in held[0].language_weeks


def test_account_key_is_stable_and_not_the_account_id():
    assert ps.account_key("same-account") == ps.account_key("same-account")
    assert ps.account_key("same-account") != "same-account"
    assert ps.account_key(None) == ""
    assert ps.account_key("") == ""


@pytest.mark.asyncio
async def test_pruned_weeks_keep_languages_agents_and_accounts():
    # Regression: a prune used to drop every public stat that is not a token
    # or request total. Languages, agents and the account total come back
    # from the checkpoint, and the same account is not counted twice.
    now = datetime(2026, 8, 12, 14, 27, tzinfo=UTC)
    conn = _fake_conn(
        first_log=datetime(2026, 8, 3, tzinfo=UTC),
        first_retained=date(2026, 7, 20),
        retained_languages=[
            {
                "week": datetime(2026, 7, 27, tzinfo=UTC),
                "account_key": ps.account_key("same-account"),
                "language": "de",
            },
            {
                "week": W1,
                "account_key": ps.account_key("only-old"),
                "language": "ja",
            },
        ],
        retained_language_samples=[{"week": W1, "messages_sampled": 8}],
        retained_clients=[
            {
                "week": W1,
                "account_key": ps.account_key("same-account"),
                "agent": "Claude",
                "user_agent": "claude-cli/1.0",
                "requests": 30,
                "tokens": 400,
            }
        ],
        live_clients=[
            {
                "week": W2,
                "user_id": "same-account",
                "agent": "Claude",
                "user_agent": "claude-cli/2.1",
                "requests": 20,
                "tokens": 55,
            }
        ],
        sample_by_week={W1: _FRENCH, W2: _FRENCH},
    )
    held: list[ps.RetentionWrite] = []
    payload = await ps.compute_snapshot(conn, now=now, retention_out=held)
    languages = payload["languages"]
    assert [item["code"] for item in languages["items"]] == ["de", "fr", "ja"]
    assert languages["weekly"] == [0, 2, 1, 0]
    assert languages["messages_sampled"] == 10
    # de and ja are checkpointed accounts; fr is the account still in the logs.
    assert languages["accounts_classified"] == 3
    assert payload["totals"]["accounts"] == 1
    claude = payload["agents"]["products"][0]
    assert claude["name"] == "Claude Code"
    assert claude["tokens"] == 455
    assert payload["agents"]["clients_total"] == 1
    assert [week["products"] for week in payload["agents"]["weekly"]] == [0, 1, 1, 0]
    text = json.dumps(payload)
    assert "same-account" not in text
    assert "only-old" not in text
    assert "claude-cli/1.0" not in text
    assert ps.account_key("same-account") not in text

    write = held[0]
    assert W1 not in write.language_weeks
    assert W1 not in write.client_weeks
    assert W2 in write.language_weeks
    assert (W2, ps.account_key("u1"), "fr") in write.language_rows
    assert (
        W2,
        ps.account_key("same-account"),
        "Claude",
        "claude-cli/2.1",
        20,
        55,
    ) in write.client_rows


@pytest.mark.asyncio
async def test_partial_week_does_not_add_the_remaining_tail_twice():
    # The checkpoint for a week the cutoff splits was taken while the week
    # was complete. Adding the tail still in the logs would count it twice.
    conn = _fake_conn(
        first_log=START,
        first_retained=date(2026, 7, 20),
        retained_languages=[{"week": W1, "account_key": ps.account_key("old"), "language": "de"}],
        retained_language_samples=[{"week": W1, "messages_sampled": 4}],
        retained_clients=[
            {
                "week": W1,
                "account_key": ps.account_key("old"),
                "agent": "Claude",
                "user_agent": "claude-cli/1.0",
                "requests": 100,
                "tokens": 1000,
            }
        ],
        live_clients=[
            {
                "week": W1,
                "user_id": "other",
                "agent": "codex",
                "user_agent": "codex-tui/1.0",
                "requests": 40,
                "tokens": 400,
            },
            {
                "week": W2,
                "user_id": "u1",
                "agent": "Claude",
                "user_agent": "claude-cli/2.1",
                "requests": 20,
                "tokens": 55,
            },
        ],
        sample_by_week={W1: _FRENCH},
    )
    held: list[ps.RetentionWrite] = []
    payload = await ps.compute_snapshot(
        conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC), retention_out=held
    )
    assert [item["code"] for item in payload["languages"]["items"]] == ["de"]
    assert payload["languages"]["messages_sampled"] == 4
    names = [product["name"] for product in payload["agents"]["products"]]
    assert names == ["Claude Code"]
    assert payload["agents"]["products"][0]["tokens"] == 1055
    assert [week["products"] for week in payload["agents"]["weekly"]] == [0, 1, 1, 0]
    assert W1 not in held[0].language_weeks
    assert W1 not in held[0].client_weeks


@pytest.mark.asyncio
async def test_store_snapshot_refreshes_language_and_client_checkpoints():
    conn = MagicMock()
    conn.execute = AsyncMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    retention = ps.RetentionWrite(
        language_weeks=(W2,),
        language_rows=((W2, "digest", "fr"),),
        language_messages=((W2, 2),),
        client_weeks=(W2, W3),
        client_rows=((W2, "digest", "Claude", "claude-cli/2.1", 20, 55),),
    )
    await ps.store_snapshot(conn, {"schema_version": 1}, retention)
    statements = [call.args[0] for call in conn.execute.await_args_list]
    assert ps.DELETE_RETAINED_LANGUAGE_WEEKS_SQL in statements
    assert ps.INSERT_RETAINED_LANGUAGE_SQL in statements
    assert ps.INSERT_RETAINED_CLIENT_SQL in statements
    delete_clients = next(
        call
        for call in conn.execute.await_args_list
        if call.args[0] is ps.DELETE_RETAINED_CLIENT_WEEKS_SQL
    )
    assert delete_clients.args[1] == [W2, W3]
    assert statements[-2] == ps.INSERT_SNAPSHOT_SQL


@pytest.mark.asyncio
async def test_purge_retained_account_deletes_language_and_client_rows():
    conn = MagicMock()
    conn.execute = AsyncMock(side_effect=["DELETE 2", "DELETE 1"])
    removed = await ps.purge_retained_account(conn, "same-account")
    assert removed == 3
    statements = [call.args for call in conn.execute.await_args_list]
    assert statements[0][0] is ps.DELETE_RETAINED_LANGUAGE_ACCOUNT_SQL
    assert statements[1][0] is ps.DELETE_RETAINED_CLIENT_ACCOUNT_SQL
    assert statements[0][1] == ps.account_key("same-account")
    assert "user_id" not in statements[0][0]


# --- country weeks older than the country rollup ----------------------------------


def _previous(weeks: list[date], weekly: list[dict], end: str = "2026-08-11T00:00:00+00:00"):
    """A previous snapshot row as asyncpg returns it: jsonb as text."""
    return {
        "window_end": end,
        "weeks": json.dumps([w.isoformat() for w in weeks]),
        "country_weekly": json.dumps(weekly),
    }


def test_weeks_the_rollup_still_covers_keep_their_live_counts():
    live = [{"any": 0, "min_requests": 0}, {"any": 2, "min_requests": 1}]
    carried = {W1: {"any": 9, "min_requests": 4}, W2: {"any": 9, "min_requests": 4}}

    merged, filled = ps.merge_country_weeks([W1, W2], live, covered_from=W1, carried=carried)

    assert merged == live
    assert filled == 0


def test_a_week_the_rollup_dropped_takes_the_previous_snapshots_counts():
    live = [
        {"any": 0, "min_requests": 0},
        {"any": 1, "min_requests": 0},
        {"any": 2, "min_requests": 1},
    ]
    carried = {W1: {"any": 7, "min_requests": 3}, W2: {"any": 5, "min_requests": 2}}

    # The rollup holds from the Wednesday of W2: W1 is gone, W2 partly.
    merged, filled = ps.merge_country_weeks(
        [W1, W2, W3], live, covered_from=date(2026, 8, 5), carried=carried
    )

    assert merged == [
        {"any": 7, "min_requests": 3},
        {"any": 5, "min_requests": 2},
        {"any": 2, "min_requests": 1},
    ]
    assert filled == 2


def test_what_is_left_of_a_week_wins_over_a_smaller_record():
    live = [{"any": 4, "min_requests": 1}]
    merged, _ = ps.merge_country_weeks(
        [W2], live, covered_from=date(2026, 8, 5), carried={W2: {"any": 3, "min_requests": 2}}
    )
    assert merged == [{"any": 4, "min_requests": 2}]


def test_the_previous_snapshot_is_read_from_text_or_decoded_json():
    row = _previous([W1, W2], [{"any": 3, "min_requests": 1}, {"any": 4, "min_requests": 2}])
    decoded = {
        **row,
        "weeks": json.loads(row["weeks"]),
        "country_weekly": json.loads(row["country_weekly"]),
    }
    for candidate in (row, decoded):
        previous = ps.previous_snapshot(candidate)
        assert previous is not None
        assert previous.window_end == datetime(2026, 8, 11, tzinfo=UTC)
        assert previous.country_weekly == {
            W1: {"any": 3, "min_requests": 1},
            W2: {"any": 4, "min_requests": 2},
        }


@pytest.mark.parametrize(
    "row",
    [
        None,
        {"window_end": "not a date", "weeks": "[]", "country_weekly": "[]"},
        {"window_end": None, "weeks": '["2026-07-27"]', "country_weekly": "[]"},
        {"window_end": None, "weeks": '["2026-07-27"]', "country_weekly": '[{"any": 1}]'},
    ],
)
def test_an_unreadable_previous_snapshot_is_not_reused(row):
    assert ps.previous_snapshot(row) is None


@pytest.mark.asyncio
async def test_the_country_line_keeps_weeks_the_rollup_has_dropped():
    # The rollup now holds only from W2: W1's countries come from the record.
    conn = _fake_conn(
        geo_from=datetime(2026, 8, 3, tzinfo=UTC),
        previous=_previous(
            [W1, W2], [{"any": 6, "min_requests": 2}, {"any": 1, "min_requests": 0}]
        ),
    )
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))

    countries = payload["countries"]
    assert countries["weekly"] == [
        {"any": 6, "min_requests": 2},  # carried
        {"any": 1, "min_requests": 0},  # covered: live
        {"any": 0, "min_requests": 0},
    ]
    # The totals are what the rollup holds, and say from when.
    assert countries["since"] == "2026-08-03"
    assert countries["total"] == 1


@pytest.mark.asyncio
async def test_without_a_previous_snapshot_or_rollup_nothing_is_carried():
    payload = await ps.compute_snapshot(_fake_conn(), now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["countries"]["weekly"] == [
        {"any": 0, "min_requests": 0},
        {"any": 1, "min_requests": 0},
        {"any": 0, "min_requests": 0},
    ]
    assert "since" not in payload["countries"]


# --- closed weeks the previous run already checkpointed ---------------------------


def test_a_week_is_settled_once_the_previous_run_saw_it_whole():
    weeks = [W1, W2, W3]
    assert ps.settled_weeks(weeks, None) == frozenset()
    assert ps.settled_weeks(weeks, datetime(2026, 8, 10, tzinfo=UTC)) == {W1, W2}
    # The previous run ended inside W2: W2 was still open then.
    assert ps.settled_weeks(weeks, datetime(2026, 8, 6, 9, tzinfo=UTC)) == {W1}


def test_a_settled_week_reads_its_client_checkpoint_not_the_logs():
    retained = [_client(W2, ps.account_key("old"), "Claude", "claude-cli/1.0", 30, 400)]
    live = [_client(W2, "someone", "codex", "codex-tui/1.0", 5, 50)]

    rows, rewrite, from_checkpoint = ps.merge_client_rows(
        weeks=[W2],
        pruned_before=None,
        live_rows=live,
        retained_rows=retained,
        settled=frozenset({W2}),
    )

    assert rows == retained
    assert rewrite == ()
    assert from_checkpoint == 1


def _checkpointed_conn(**overrides):
    """W1 and W2 closed before the previous run ended, and were checkpointed then."""
    overrides.setdefault("previous", _previous([W1, W2, W3], [{"any": 0, "min_requests": 0}] * 3))
    return _fake_conn(
        retained_languages=[
            {"week": W1, "account_key": ps.account_key("u1"), "language": "de"},
            {"week": W2, "account_key": ps.account_key("u1"), "language": "fr"},
        ],
        retained_language_samples=[
            {"week": W1, "messages_sampled": 2},
            {"week": W2, "messages_sampled": 3},
        ],
        retained_clients=[
            {
                "week": W2,
                "account_key": ps.account_key("u1"),
                "agent": "Claude",
                "user_agent": "claude-cli/2.1",
                "requests": 20,
                "tokens": 55,
            }
        ],
        live_clients=[],
        sample_by_week={W1: _FRENCH, W2: _FRENCH, W3: _FRENCH},
        **overrides,
    )


@pytest.mark.asyncio
async def test_only_weeks_not_yet_settled_are_read_from_the_logs():
    conn = _checkpointed_conn()
    held: list[ps.RetentionWrite] = []

    payload = await ps.compute_snapshot(
        conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC), retention_out=held
    )

    samples = [c.args for c in conn.fetch.await_args_list if "jsonb_array_elements" in c.args[0]]
    assert [ps.week_start(args[1].date()) for args in samples] == [W3]
    [clients] = [c.args for c in conn.fetch.await_args_list if c.args[0] is ps.CLIENTS_SQL]
    # W1 has no client checkpoint, so the scan starts there; W2 is read from its own.
    assert clients[1] == START
    # The settled weeks still count, from their checkpoints.
    assert [item["code"] for item in payload["languages"]["items"]] == ["de", "fr"]
    assert payload["languages"]["messages_sampled"] == 2 + 3 + 2
    assert payload["agents"]["products"][0]["tokens"] == 55
    # And are not rewritten.
    assert held[0].language_weeks == (W3,)
    assert W2 not in held[0].client_weeks


@pytest.mark.asyncio
async def test_without_a_stored_run_every_week_is_read_from_the_logs():
    conn = _checkpointed_conn(previous=None)
    await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    samples = [c.args for c in conn.fetch.await_args_list if "jsonb_array_elements" in c.args[0]]
    assert len(samples) == 3


def test_the_language_query_parses_each_prompt_once():
    sql = ps.LANGUAGE_SAMPLE_SQL.format(valid_json="pg_input_is_valid(l.prompt, 'jsonb')")
    # One cast, in a lateral subquery the planner cannot fold back into each use.
    assert sql.count("l.prompt::jsonb") == 1
    assert "OFFSET 0" in sql
    assert "jsonb_array_elements(d.doc)" in sql
    assert "jsonb_typeof(d.doc) = 'array'" in sql


# --------------------------------------------------------------------------
# All-time headline numbers and the weekly country checkpoint.
# --------------------------------------------------------------------------

W0 = date(2026, 6, 1)  # a week before the window


def _country(week, code, continent, requests):
    return {"week": week, "country_code": code, "continent_code": continent, "requests": requests}


def test_country_checkpoint_reads_aged_weeks_and_rewrites_closed_covered_ones():
    live = [
        _country(W1, "FRA", "EU", 5),
        _country(W2, "FRA", "EU", 3),
        _country(W2, "DEU", "EU", 200),
        _country(W3, "USA", "NA", 1),
    ]
    retained = [
        _country(W0, "JPN", "AS", 4),
        _country(W1, "FRA", "EU", 9),
        _country(W1, "ITA", "EU", 1),
        _country(W2, "FRA", "EU", 2),
    ]
    rows, weeks, write = ps.merge_country_checkpoint(live, retained, covered_from=W2, end=END)
    by_week = {(r["week"], r["country_code"]): r["requests"] for r in rows}
    assert by_week == {
        (W0, "JPN"): 4,  # only the checkpoint holds it
        (W1, "FRA"): 9,  # partly aged out: the checkpoint, not what is left
        (W1, "ITA"): 1,
        (W2, "FRA"): 3,  # fully held: the rollup replaces the checkpoint
        (W2, "DEU"): 200,
        (W3, "USA"): 1,
    }
    # W3 is still open, so only W2 is (re)written.
    assert weeks == (W2,)
    assert write == ((W2, "FRA", "EU", 3), (W2, "DEU", "EU", 200))


def test_country_checkpoint_keeps_a_partial_week_without_one():
    rows, weeks, write = ps.merge_country_checkpoint(
        [_country(W1, "FRA", "EU", 5)], [], covered_from=W2, end=END
    )
    assert [r["requests"] for r in rows] == [5]
    assert weeks == ()
    assert write == ()


@pytest.mark.asyncio
async def test_all_time_counts_checkpoints_and_days_before_the_window():
    old = ps.account_key("u-old")
    conn = _fake_conn(
        geo_from=datetime(2026, 8, 3, tzinfo=UTC),
        retained_clients=[
            {
                "week": W0,
                "account_key": old,
                "agent": "",
                "user_agent": "claude-cli/2.0",
                "requests": 50,
                "tokens": 900,
            }
        ],
        retained_languages=[{"week": W0, "account_key": old, "language": "de"}],
        retained_countries=[_country(W0, "DEU", "EU", 500)],
        before_retained={"requests": 100, "input_tokens": 1000, "output_tokens": 10},
        before_logs={"requests": 1, "input_tokens": 3, "output_tokens": 2},
    )
    held: list[ps.RetentionWrite] = []
    payload = await ps.compute_snapshot(
        conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC), retention_out=held
    )
    # The window is unchanged by what came before it.
    assert payload["totals"]["requests"] == 2
    assert payload["totals"]["accounts"] == 1
    assert payload["countries"]["total"] == 1
    all_time = payload["all_time"]
    assert all_time["since"] == "2026-06-01"
    assert all_time["requests"] == 2 + 100 + 1
    assert all_time["tokens"] == 55 + 1010 + 5
    assert all_time["input_tokens"] == 50 + 1000 + 3
    assert all_time["accounts"] == 2
    assert all_time["countries"] == {"total": 2, "total_min_requests": 1, "continents": 1}
    assert all_time["languages"]["total"] == 1
    assert all_time["agents"]["clients_total"] >= 1
    # The before-window sums are taken up to the window's first retained day and log.
    retained_before = next(
        c for c in conn.fetchrow.await_args_list if c.args[0] is ps.RETAINED_TOTALS_BEFORE_SQL
    )
    assert retained_before.args[1] == date(2026, 7, 31)
    logs_before = next(
        c for c in conn.fetchrow.await_args_list if c.args[0] is ps.LOG_TOTALS_BEFORE_SQL
    )
    assert logs_before.args[1] == START
    # W2 is closed and fully held by the rollup, so it is checkpointed.
    assert held[0].country_weeks == (W2,)
    assert held[0].country_rows == ((W2, "FRA", "EU", 2),)


@pytest.mark.asyncio
async def test_all_time_has_no_languages_when_none_were_ever_measured():
    conn = _fake_conn(sample_texts=[])
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["all_time"]["languages"] is None
    assert payload["all_time"]["since"] == "2026-07-31"


@pytest.mark.asyncio
async def test_store_snapshot_refreshes_country_checkpoint():
    conn = MagicMock()
    conn.execute = AsyncMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    retention = ps.RetentionWrite(
        language_weeks=(),
        language_rows=(),
        language_messages=(),
        client_weeks=(),
        client_rows=(),
        country_weeks=(W2,),
        country_rows=((W2, "FRA", "EU", 3),),
    )
    await ps.store_snapshot(conn, {"schema_version": 1}, retention)
    calls = [call.args for call in conn.execute.await_args_list]
    assert calls[0] == (ps.DELETE_RETAINED_COUNTRY_WEEKS_SQL, [W2])
    assert calls[1] == (ps.INSERT_RETAINED_COUNTRY_SQL, [W2], ["FRA"], ["EU"], [3])


@pytest.mark.asyncio
async def test_the_window_starts_at_the_oldest_log_unless_bounded():
    now = datetime(2026, 8, 12, 14, 27, tzinfo=UTC)
    # The retained days reach back to a Thursday months before the last weeks.
    payload = await ps.compute_snapshot(_fake_conn(first_retained=date(2026, 3, 5)), now=now)
    assert payload["window"]["start"] == "2026-03-05T00:00:00+00:00"
    assert payload["weeks"][0] == "2026-03-02"
    assert payload["first_week_partial"] is True
    # --weeks bounds the charts to the last weeks.
    bounded = await ps.compute_snapshot(
        _fake_conn(first_retained=date(2026, 3, 5)), now=now, lookback_weeks=2
    )
    assert bounded["weeks"] == ["2026-08-03", "2026-08-10"]


@pytest.mark.asyncio
async def test_all_time_since_is_the_oldest_logs_day_not_its_weeks_monday():
    # The oldest retained day is a Thursday. Its week's checkpoints are keyed
    # by that Monday, which holds nothing from before the Thursday.
    monday = date(2026, 7, 6)
    conn = _fake_conn(
        first_retained=date(2026, 7, 9),
        retained_clients=[
            {
                "week": monday,
                "account_key": ps.account_key("u-old"),
                "agent": "",
                "user_agent": "claude-cli/2.0",
                "requests": 50,
                "tokens": 900,
            }
        ],
        retained_countries=[_country(monday, "DEU", "EU", 500)],
    )
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    assert payload["window"]["start"] == "2026-07-09T00:00:00+00:00"
    assert payload["all_time"]["since"] == "2026-07-09"
    assert payload["countries"]["since"] == "2026-07-09"


@pytest.mark.asyncio
async def test_window_countries_reach_back_through_the_checkpoint():
    # The rollup holds from W2 on; W1 is only in its checkpoint.
    conn = _fake_conn(
        first_retained=W1,
        geo_from=datetime(2026, 8, 3, tzinfo=UTC),
        retained_countries=[_country(W1, "DEU", "EU", 500)],
        live_countries=[_country(W2, "FRA", "EU", 200)],
    )
    payload = await ps.compute_snapshot(conn, now=datetime(2026, 8, 12, 14, 27, tzinfo=UTC))
    countries = payload["countries"]
    assert payload["weeks"][:2] == [W1.isoformat(), W2.isoformat()]
    assert countries["since"] == W1.isoformat()
    # DEU from the checkpoint, FRA from the rollup.
    assert countries["total"] == 2
    assert countries["weekly"][0]["any"] == 1


def test_a_country_under_two_continents_is_one_row_of_a_known_one():
    live = [
        _country(W2, "TUR", "?", 9),
        _country(W2, "TUR", "AS", 3),
        _country(W2, "TUR", "EU", 4),
    ]
    rows, _, write = ps.merge_country_checkpoint(live, [], covered_from=W2, end=END)
    assert rows == [_country(W2, "TUR", "EU", 16)]
    assert write == ((W2, "TUR", "EU", 16),)


async def test_disabled_collection_never_opens_a_connection_or_reads_logs(monkeypatch):
    import asyncpg

    install_stats(monkeypatch, None)
    conn = _fake_conn()
    with pytest.raises(RuntimeError, match="No public statistics policy"):
        await ps.compute_snapshot(conn)
    conn.fetchval.assert_not_awaited()
    connect = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", connect)
    assert await ps._main(MagicMock()) == 2
    connect.assert_not_awaited()


async def test_no_sampling_reads_neither_text_nor_retained_languages(monkeypatch):
    install_stats(monkeypatch, ExampleStats(language_sample_per_account=0))
    conn = _fake_conn(sample_texts=["not to be read"])
    writes = []
    data = await ps.compute_snapshot(conn, now=END, retention_out=writes)
    assert data["languages"] is None
    assert data["all_time"]["languages"] is None
    assert data["window"]["end"] == END.isoformat()
    for call in conn.fetch.await_args_list:
        assert "jsonb_array_elements" not in call.args[0]
        assert "api_log_retained_language" not in call.args[0]
    assert writes[0].language_weeks == writes[0].language_unsampled_weeks == ()
    assert writes[0].client_weeks
