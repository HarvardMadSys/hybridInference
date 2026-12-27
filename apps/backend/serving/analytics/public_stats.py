"""Daily public usage snapshot: accounts, tokens, models, countries, languages and agent clients.

An offline job (``python -m serving.analytics.public_stats``, run once a day by
the deployment's scheduler) reads ``api_logs``, the hourly country rollup,
account statuses and the model catalog, reduces them to aggregates, and stores
the result as one JSON document in ``public_stats_snapshots``.
``GET /public-stats`` serves the newest document when the distribution opts in
with ``features.public_stats``.

Only aggregates leave this module: no account ids, IP addresses, message text
or raw User-Agent strings. Per-item account counts below
the site minimum are withheld (``null``). Message text is read only to
detect its language and is never stored. A model is named only while the
catalog offers it to the configured public role; every other model's traffic is
counted together as "other", so an internal model's name never leaves.

Each run also checkpoints the language sample and the client totals for every
week still fully present in ``api_logs``. A later prune deletes the rows; the
next snapshot reads the checkpoint, so the language section, the agent
section and the account total do not fall. The checkpoint stores a digest of
the account id and the truncated User-Agent, never the message, and neither
value is published. Weeks removed before a checkpoint was written cannot be
reconstructed.

A week that had closed by the end of the previous stored run is settled: that
run wrote its checkpoint from the whole week, so this one reads the checkpoint
instead of scanning ``api_logs`` for it again. Only the open week, and weeks
that closed since or have no checkpoint, are read from the logs.

The hourly country rollup keeps 90 days. Each closed week the rollup fully
holds is checkpointed into ``api_log_retained_country``, and a week it no
longer fully holds is read from that checkpoint, so the window's country
counts (the weekly line, the top shares and the map) reach back as far as
the rollup or a checkpoint does; ``countries.since`` says from which day. A
week with neither also takes its weekly counts from the previous snapshot,
which counted it while the rollup still held it.

The window starts at the oldest log, so the charts cover everything recorded,
unless ``--weeks`` bounds them to the last weeks. The headline numbers in
``all_time`` add every checkpointed week and retained day from before a bounded
window too, and ``all_time.since`` is the oldest log's day.
``serving.analytics.public_stats_backfill`` fills the checkpoints of weeks
from before they existed out of the ``api_logs`` archives.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from routing.model_selection import (
    AUTO_MODEL_ID,
    AUTO_MODEL_PREFIX,
    AutoConfigError,
    parse_auto_config,
)
from serving.analytics import agent_catalog as catalog
from serving.analytics.language_id import detect_message, user_languages
from serving.analytics.site_reports import site_reports
from serving.config.settings import has_role
from serving.model_access import default_required_role_for_model
from serving.reserved_models import reserved_models
from serving.utils.geo_resolver import ALPHA2_TO_ALPHA3
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from serving.analytics.site_reports import StatsPolicy

logger = get_logger(__name__)

SCHEMA_VERSION = 1
# Weeks of history the charts cover; None, the default, charts everything
# since the oldest log. The all-time totals are never bound by it.
LOOKBACK_WEEKS: int | None = None
KEEP_SNAPSHOTS = 30
STATEMENT_TIMEOUT_MS = 600_000

LATEST_SNAPSHOT_SQL = """
SELECT payload FROM public_stats_snapshots
ORDER BY generated_at DESC, id DESC
LIMIT 1
"""

# What the previous run recorded about the weeks it covered, carried forward
# for weeks whose inputs have since been removed.
PREVIOUS_SNAPSHOT_SQL = """
SELECT payload->'window'->>'end' AS window_end,
       payload->'weeks' AS weeks,
       payload->'countries'->'weekly' AS country_weekly
FROM public_stats_snapshots
ORDER BY generated_at DESC, id DESC
LIMIT 1
"""

# The first hour the country rollup still holds; it keeps 90 days.
GEO_COVERED_FROM_SQL = "SELECT MIN(hour_bucket) FROM geo_hourly_coverage"

# Where the all-time reads start: before any deployment's first request.
ALL_TIME_START = datetime(2000, 1, 1, tzinfo=UTC)

_NOT_PROBE = "COALESCE(metadata->>'synthetic_probe', 'false') <> 'true'"

FIRST_LOG_SQL = "SELECT MIN(timestamp) FROM api_logs"

# One row per (day, model). The model is the one the caller named, as their own
# request history shows it: an auto model counts as itself, not as the model
# chosen to serve it.
DAILY_SQL = f"""
SELECT
  (date_trunc('day', timestamp AT TIME ZONE 'UTC'))::date AS day,
  COALESCE(metadata->'auto'->>'requested', model_id) AS model,
  COUNT(*)::BIGINT AS requests,
  COALESCE(SUM(prompt_tokens), 0)::BIGINT AS input_tokens,
  COALESCE(SUM(completion_tokens), 0)::BIGINT AS output_tokens,
  COALESCE(SUM(cache_read_tokens), 0)::BIGINT AS cached_tokens
FROM api_logs
WHERE timestamp >= $1 AND timestamp < $2
  AND status_code = 200
  AND {_NOT_PROBE}
GROUP BY 1, 2
"""

# Same day/model grain as DAILY_SQL, for rows the prune has already removed.
# ``$1`` is inclusive and ``$2`` is exclusive, both UTC dates.
RETAINED_DAILY_SQL = """
SELECT day, model, requests, input_tokens, output_tokens, cached_tokens
FROM api_log_retained_daily
WHERE day >= $1 AND day < $2
"""

RETAINED_FIRST_DAY_SQL = "SELECT MIN(day) FROM api_log_retained_daily"

# Week is inclusive at ``$1`` and exclusive at ``$2``.
RETAINED_LANGUAGE_SQL = """
SELECT week, account_key, language
FROM api_log_retained_language
WHERE week >= $1 AND week < $2
"""

RETAINED_LANGUAGE_SAMPLE_SQL = """
SELECT week, messages_sampled
FROM api_log_retained_language_sample
WHERE week >= $1 AND week < $2
"""

RETAINED_CLIENT_SQL = """
SELECT week, account_key, agent, user_agent, requests, tokens
FROM api_log_retained_client
WHERE week >= $1 AND week < $2
"""

# Totals of the days and the logs before the window, for ``all_time``.
RETAINED_TOTALS_BEFORE_SQL = """
SELECT
  COALESCE(SUM(requests), 0)::BIGINT AS requests,
  COALESCE(SUM(input_tokens), 0)::BIGINT AS input_tokens,
  COALESCE(SUM(output_tokens), 0)::BIGINT AS output_tokens
FROM api_log_retained_daily
WHERE day < $1
"""

LOG_TOTALS_BEFORE_SQL = f"""
SELECT
  COUNT(*)::BIGINT AS requests,
  COALESCE(SUM(prompt_tokens), 0)::BIGINT AS input_tokens,
  COALESCE(SUM(completion_tokens), 0)::BIGINT AS output_tokens
FROM api_logs
WHERE timestamp < $1
  AND status_code = 200
  AND {_NOT_PROBE}
"""

RETAINED_COUNTRY_SQL = """
SELECT week, country_code, continent_code, requests
FROM api_log_retained_country
"""

DELETE_RETAINED_COUNTRY_WEEKS_SQL = (
    "DELETE FROM api_log_retained_country WHERE week = ANY($1::date[])"
)
INSERT_RETAINED_COUNTRY_SQL = """
INSERT INTO api_log_retained_country (week, country_code, continent_code, requests)
SELECT * FROM unnest($1::date[], $2::text[], $3::text[], $4::bigint[])
"""

DELETE_RETAINED_LANGUAGE_WEEKS_SQL = (
    "DELETE FROM api_log_retained_language WHERE week = ANY($1::date[])"
)
DELETE_RETAINED_LANGUAGE_SAMPLE_WEEKS_SQL = (
    "DELETE FROM api_log_retained_language_sample WHERE week = ANY($1::date[])"
)
INSERT_RETAINED_LANGUAGE_SQL = """
INSERT INTO api_log_retained_language (week, account_key, language)
SELECT * FROM unnest($1::date[], $2::text[], $3::text[])
"""
INSERT_RETAINED_LANGUAGE_SAMPLE_SQL = """
INSERT INTO api_log_retained_language_sample (week, messages_sampled)
SELECT * FROM unnest($1::date[], $2::bigint[])
"""
DELETE_RETAINED_CLIENT_WEEKS_SQL = (
    "DELETE FROM api_log_retained_client WHERE week = ANY($1::date[])"
)
INSERT_RETAINED_CLIENT_SQL = """
INSERT INTO api_log_retained_client
    (week, account_key, agent, user_agent, requests, tokens)
SELECT * FROM unnest(
    $1::date[], $2::text[], $3::text[], $4::text[], $5::bigint[], $6::bigint[]
)
"""
DELETE_RETAINED_LANGUAGE_ACCOUNT_SQL = (
    "DELETE FROM api_log_retained_language WHERE account_key = $1"
)
DELETE_RETAINED_CLIENT_ACCOUNT_SQL = "DELETE FROM api_log_retained_client WHERE account_key = $1"

CLIENTS_SQL = f"""
SELECT
  (date_trunc('week', timestamp AT TIME ZONE 'UTC'))::date AS week,
  user_id,
  metadata->>'agent' AS agent,
  left(metadata->>'user_agent', 200) AS user_agent,
  COUNT(*)::BIGINT AS requests,
  COALESCE(SUM(COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)), 0)::BIGINT AS tokens
FROM api_logs
WHERE timestamp >= $1 AND timestamp < $2
  AND status_code = 200
  AND {_NOT_PROBE}
GROUP BY 1, 2, 3, 4
"""

COUNTRIES_SQL = """
SELECT
  (date_trunc('week', hour_bucket AT TIME ZONE 'UTC'))::date AS week,
  country_code,
  continent_code,
  SUM(request_count)::BIGINT AS requests
FROM geo_hourly_demand
WHERE hour_bucket >= $1 AND hour_bucket < $2
  AND country_code NOT LIKE '?%'
GROUP BY 1, 2, 3
"""

# Up to $3 distinct newest-user-message hashes per account in [$1, $2), each
# read from the first request that carried it (the shortest history), and the
# text of that message. ``{valid_json}`` guards the jsonb cast where the server
# can check it (PostgreSQL 16+), so one plain-text prompt that starts with "["
# cannot fail the week. The prompt is cast once, in the lateral subquery, and
# both the array check and the message search read that value; ``OFFSET 0``
# keeps the planner from folding the cast back into each of them.
LANGUAGE_SAMPLE_SQL = f"""
WITH candidates AS (
  SELECT user_id, last_user_msg_hash AS h, MIN(id) AS id
  FROM api_logs
  WHERE timestamp >= $1 AND timestamp < $2
    AND status_code = 200
    AND user_id IS NOT NULL
    AND last_user_msg_hash IS NOT NULL
    AND last_user_msg_chars BETWEEN 8 AND 8000
    AND {_NOT_PROBE}
  GROUP BY 1, 2
), picked AS (
  SELECT user_id, id
  FROM (SELECT *, row_number() OVER (PARTITION BY user_id ORDER BY h) AS rn FROM candidates) r
  WHERE rn <= $3
)
SELECT p.user_id, (
  SELECT left(
    CASE jsonb_typeof(m->'content')
      WHEN 'string' THEN m->>'content'
      ELSE (
        SELECT string_agg(b->>'text', E'\\n')
        FROM jsonb_array_elements(m->'content') b
        WHERE b->>'type' IN ('text', 'input_text')
      )
    END, 6000)
  FROM jsonb_array_elements(d.doc) WITH ORDINALITY e(m, i)
  WHERE m->>'role' = 'user'
  ORDER BY i DESC
  LIMIT 1
) AS text
FROM picked p
JOIN api_logs l ON l.id = p.id
CROSS JOIN LATERAL (
  SELECT CASE WHEN {{valid_json}} THEN l.prompt::jsonb END AS doc OFFSET 0
) d
WHERE l.prompt IS NOT NULL
  AND left(l.prompt, 1) = '['
  AND jsonb_typeof(d.doc) = 'array'
"""

# Accounts as of the run: approved (active) and waiting for review, whatever
# their role or email verification.
REGISTRATIONS_SQL = """
SELECT
  COUNT(*) FILTER (WHERE status = 'active')::BIGINT AS approved,
  COUNT(*) FILTER (WHERE status = 'pending_approval')::BIGINT AS waiting
FROM users
"""

# Runtime role overrides set from the admin console. The table is created by
# the gateway's operational store, so a database it has not run against lacks it.
VISIBILITY_OVERRIDES_TABLE_SQL = "SELECT to_regclass('model_visibility_overrides') IS NOT NULL"
VISIBILITY_OVERRIDES_SQL = "SELECT model_id, required_role FROM model_visibility_overrides"

INSERT_SNAPSHOT_SQL = "INSERT INTO public_stats_snapshots (payload) VALUES ($1::jsonb)"

PRUNE_SNAPSHOTS_SQL = """
DELETE FROM public_stats_snapshots
WHERE id NOT IN (
  SELECT id FROM public_stats_snapshots ORDER BY generated_at DESC, id DESC LIMIT $1
)
"""


_ALPHA3_TO_ALPHA2 = {alpha3: alpha2 for alpha2, alpha3 in ALPHA2_TO_ALPHA3.items()}


# --------------------------------------------------------------------------
# Pure aggregation. Each section takes plain rows so it can be tested alone.
# --------------------------------------------------------------------------


def week_start(day: date) -> date:
    """Return the Monday that starts ``day``'s week."""
    return day - timedelta(days=day.weekday())


def weeks_between(start: datetime, end: datetime) -> list[date]:
    """Return the Monday of every week that overlaps ``[start, end)``.

    A window that holds no time (``start >= end``) has the week ``start`` is
    in, so the list is never empty.
    """
    weeks = []
    w = week_start(start.date())
    last = max(w, week_start((end - timedelta(microseconds=1)).date()))
    while w <= last:
        weeks.append(w)
        w += timedelta(weeks=1)
    return weeks


def stats_policy() -> StatsPolicy:
    """Require an explicit site policy before gathering any publishable data."""
    policy = site_reports().public_stats
    if policy is None:
        raise RuntimeError("No public statistics policy is installed")
    return policy


def _public_count(n: int) -> int | None:
    return n if n >= stats_policy().min_public_accounts else None


def _share(part: float, whole: float) -> float:
    return round(part / whole, 6) if whole else 0.0


def retained_day_bounds(start: datetime, end: datetime) -> tuple[date, date]:
    """Return ``[start_day, end_day)`` covering every UTC day that overlaps the window.

    A midnight ``end`` is already the next day, so that date stays exclusive.
    An ``end`` later in the day still owns that calendar day.
    """
    start_utc = start.astimezone(UTC)
    end_utc = end.astimezone(UTC)
    until = end_utc.date()
    if end_utc.time() != datetime.min.time():
        until += timedelta(days=1)
    return start_utc.date(), until


def days_between(start: datetime, end: datetime) -> list[date]:
    """Return every UTC day that overlaps ``[start, end)``."""
    days = []
    day, last = start.date(), (end - timedelta(microseconds=1)).date()
    while day <= last:
        days.append(day)
        day += timedelta(days=1)
    return days


def build_daily(
    rows: Iterable[Mapping[str, Any]], start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Return one entry per UTC day in ``[start, end)``, zero-filled, summed over models."""
    by_day: defaultdict[date, Counter[str]] = defaultdict(Counter)
    for row in rows:
        for key in ("input_tokens", "output_tokens", "requests"):
            by_day[row["day"]][key] += int(row[key])
    return [
        {
            "date": day.isoformat(),
            "input_tokens": by_day[day]["input_tokens"],
            "output_tokens": by_day[day]["output_tokens"],
            "requests": by_day[day]["requests"],
        }
        for day in days_between(start, end)
    ]


def public_model_names(
    models_config: Mapping[str, Any], overrides: Mapping[str, str]
) -> dict[str, str]:
    """Map each model id and alias the page may name to the id it is shown under.

    A model is public when the configured public role meets its required role, after
    the runtime override. A role the entry names explicitly is read as written
    (unknown names never satisfy the public role); an omitted role reads as
    the same cost-derived default the registry's gate enforces (a paid or
    unknown-cost model publishes as pro; a provably free one stays free), and
    ``admin_only`` always hides. An auto model is public when its tier has a
    public candidate. A model reserved for an application
    (:mod:`serving.reserved_models`) is offered to that application's keys
    only, so it is not public whatever its role.

    Args:
        models_config: The parsed ``models.yaml``.
        overrides: Runtime required role by canonical model id.
    """
    reserved = reserved_models()
    names: dict[str, str] = {}
    for model in models_config.get("models") or []:
        if not isinstance(model, dict) or model.get("id") is None:
            continue
        model_id = str(model["id"])
        if model_id in reserved:
            continue
        # Same default the registry's gate derives (issue #1576): a paid or
        # unknown-cost model without an explicit required_role publishes as
        # pro, so the public page's visibility agrees with what the gate
        # enforces.
        try:
            role = overrides.get(model_id) or default_required_role_for_model(model)
        except Exception:
            continue
        if model.get("admin_only") or not has_role(stats_policy().public_model_role, role):
            continue
        names[model_id] = model_id
        raw_aliases = model.get("aliases")
        if isinstance(raw_aliases, list):
            for alias in raw_aliases:
                if isinstance(alias, str) and alias:
                    names.setdefault(alias, model_id)

    if models_config.get("auto") is None:
        return names
    try:
        auto = parse_auto_config(models_config["auto"])
    except AutoConfigError:
        return names
    public_tiers = {
        name
        for name, profile in auto.profiles.items()
        if any(candidate.model_id in names for candidate in profile.candidates)
    }
    for name in public_tiers:
        names[f"{AUTO_MODEL_PREFIX}{name}"] = f"{AUTO_MODEL_PREFIX}{name}"
    if auto.default_profile in public_tiers:
        names[AUTO_MODEL_ID] = AUTO_MODEL_ID
    return names


def build_models(
    rows: Iterable[Mapping[str, Any]], start: datetime, end: datetime, names: Mapping[str, str]
) -> dict[str, Any]:
    """Return requests and tokens per day for each public model, and for the rest together.

    Args:
        rows: Successful requests per (day, model).
        start: Start of the window.
        end: End of the window.
        names: From :func:`public_model_names`; a model not in it counts as other.
    """
    days = days_between(start, end)
    index = {day: i for i, day in enumerate(days)}
    requests: defaultdict[str | None, list[int]] = defaultdict(lambda: [0] * len(days))
    tokens: defaultdict[str | None, list[int]] = defaultdict(lambda: [0] * len(days))
    for row in rows:
        name = names.get(row["model"]) if row["model"] is not None else None
        i = index[row["day"]]
        requests[name][i] += int(row["requests"])
        tokens[name][i] += int(row["input_tokens"]) + int(row["output_tokens"])

    def series(name: str | None) -> dict[str, Any]:
        return {
            "requests": sum(requests[name]),
            "tokens": sum(tokens[name]),
            "daily_requests": requests[name],
            "daily_tokens": tokens[name],
        }

    named = sorted((n for n in requests if n is not None), key=lambda n: (-sum(tokens[n]), n))
    return {
        "items": [{"name": name, **series(name)} for name in named],
        "other": series(None) if None in requests else None,
    }


def build_countries(rows: Iterable[Mapping[str, Any]], weeks: list[date]) -> dict[str, Any]:
    """Summarise the weekly country rollup: counts, top shares, and every country seen."""
    totals: Counter[str] = Counter()
    continent: dict[str, str] = {}
    weekly_any: Counter[date] = Counter()
    weekly_min: Counter[date] = Counter()
    for row in rows:
        requests = int(row["requests"])
        if requests <= 0:
            continue
        code = row["country_code"]
        totals[code] += requests
        continent[code] = row["continent_code"]
        weekly_any[row["week"]] += 1
        if requests >= stats_policy().min_country_requests:
            weekly_min[row["week"]] += 1
    grand = sum(totals.values())
    top = max(totals.values(), default=0)
    seen = [
        {
            "code": code,
            "alpha2": _ALPHA3_TO_ALPHA2.get(code),
            "continent": continent[code],
            # 1-5 on a log scale of request volume, for shading only.
            "level": max(1, math.ceil(5 * math.log10(n + 1) / math.log10(top + 1))) if top else 1,
        }
        for code, n in totals.most_common()
    ]
    return {
        "total": len(totals),
        "total_min_requests": sum(
            1 for n in totals.values() if n >= stats_policy().min_country_requests
        ),
        "continents": len(set(continent.values())),
        "weekly": [{"any": weekly_any[w], "min_requests": weekly_min[w]} for w in weeks],
        "top": [
            {"code": code, "alpha2": _ALPHA3_TO_ALPHA2.get(code), "share": _share(n, grand)}
            for code, n in totals.most_common(stats_policy().top_countries)
        ],
        "all": seen,
    }


def settled_weeks(weeks: list[date], previous_end: datetime | None) -> frozenset[date]:
    """The weeks that had closed by ``previous_end``, the end of the previous stored run.

    That run read each of them whole and wrote its checkpoint from it, so a
    later run can read the checkpoint instead of the logs. Its own last week
    was still open then, so it is not among them, nor is any week since.
    """
    if previous_end is None:
        return frozenset()
    return frozenset(
        week
        for week in weeks
        if datetime.combine(week + timedelta(weeks=1), datetime.min.time(), UTC) <= previous_end
    )


def merge_country_weeks(
    weeks: list[date],
    live: list[dict[str, int]],
    *,
    covered_from: date,
    carried: Mapping[date, Mapping[str, int]],
) -> tuple[list[dict[str, int]], int]:
    """Fill in the weekly country counts of weeks the rollup no longer fully covers.

    ``live`` is :func:`build_countries`' weekly line. A week starting on or
    after ``covered_from``, the first day the rollup fully holds, keeps its
    live counts. An earlier week takes, per count, the larger of what is left
    of it and what the previous snapshot recorded: both undercount a week
    partly or wholly gone, and the recorded one was taken while more of it was
    there. Returns the line and how many weeks the record filled in.
    """
    merged: list[dict[str, int]] = []
    filled = 0
    for week, counts in zip(weeks, live, strict=True):
        recorded = carried.get(week)
        if recorded is None or _week_coverage(week, covered_from) == "full":
            merged.append(counts)
            continue
        merged.append({key: max(counts[key], int(recorded.get(key, 0))) for key in counts})
        filled += 1
    return merged, filled


@dataclass(frozen=True)
class PreviousSnapshot:
    """What the previous run recorded: the end of its window and its weekly country line."""

    window_end: datetime | None
    country_weekly: dict[date, dict[str, int]]


def _as_json(value: Any) -> Any:
    """A JSON value as asyncpg returns it: text unless a codec decoded it already."""
    return json.loads(value) if isinstance(value, str) else value


def previous_snapshot(row: Mapping[str, Any] | None) -> PreviousSnapshot | None:
    """Read the previous snapshot's record, or ``None`` when there is none to trust.

    A snapshot this version cannot read -- an older layout, a hand edit -- is
    treated as absent: every week is then computed from what is still there.
    """
    if row is None:
        return None
    try:
        end = row["window_end"]
        window_end = datetime.fromisoformat(end) if end else None
        weeks = [date.fromisoformat(week) for week in _as_json(row["weeks"]) or []]
        line = _as_json(row["country_weekly"]) or []
        weekly = {
            week: {"any": int(counts["any"]), "min_requests": int(counts["min_requests"])}
            for week, counts in zip(weeks, line, strict=True)
        }
    except (KeyError, TypeError, ValueError):
        logger.warning("public_stats: the previous snapshot is unreadable; not reusing it")
        return None
    if window_end is not None and window_end.tzinfo is None:
        window_end = window_end.replace(tzinfo=UTC)
    return PreviousSnapshot(window_end=window_end, country_weekly=weekly)


def _first_full_day(first_hour: datetime | None) -> date:
    """The first UTC day the country rollup fully holds; ``date.max`` when it holds none."""
    if first_hour is None:
        return date.max
    first = first_hour.astimezone(UTC)
    day = first.date()
    return day if first.time() == datetime.min.time() else day + timedelta(days=1)


@dataclass(frozen=True)
class ClientRow:
    """Successful requests for one (week, account, declared agent, User-Agent)."""

    week: date
    user_id: str | None
    agent: str | None
    user_agent: str | None
    requests: int
    tokens: int


def build_agents(rows: Iterable[ClientRow], weeks: list[date]) -> dict[str, Any]:
    """Count distinct clients (by User-Agent name) and known agent products."""
    client_requests: Counter[str] = Counter()
    client_accounts: defaultdict[str, set[str | None]] = defaultdict(set)
    client_weekly: defaultdict[date, Counter[str]] = defaultdict(Counter)
    product_requests: Counter[str] = Counter()
    product_tokens: Counter[str] = Counter()
    product_accounts: defaultdict[str, set[str | None]] = defaultdict(set)
    product_kind: dict[str, str] = {}
    product_weekly: defaultdict[date, Counter[str]] = defaultdict(Counter)
    kind_tokens: Counter[str] = Counter()
    kind_weekly: defaultdict[date, Counter[str]] = defaultdict(Counter)

    for row in rows:
        product, kind = catalog.classify(row.agent, row.user_agent)
        kind_tokens[kind] += row.tokens
        kind_weekly[row.week][kind] += row.tokens
        if product is not None:
            product_kind[product] = kind
            product_requests[product] += row.requests
            product_tokens[product] += row.tokens
            product_accounts[product].add(row.user_id)
            product_weekly[row.week][product] += row.requests
        if not catalog.is_generic_client(row.user_agent):
            name = catalog.client_name(row.user_agent)
            if name:
                client_requests[name] += row.requests
                client_accounts[name].add(row.user_id)
                client_weekly[row.week][name] += row.requests

    clients = [
        name for name, n in client_requests.items() if n >= stats_policy().min_client_requests
    ]
    products = [p for p, n in product_requests.items() if n >= stats_policy().min_client_requests]
    agent_products = [p for p in products if product_kind[p] in catalog.AGENT_KINDS]
    total_tokens = sum(kind_tokens.values())

    def active(counter: Counter[str], kinds: frozenset[str] | None = None) -> int:
        return sum(
            1
            for name, n in counter.items()
            if n >= stats_policy().min_client_requests
            and (kinds is None or product_kind.get(name) in kinds)
        )

    return {
        "clients_total": len(clients),
        "clients_multi_account": sum(1 for name in clients if len(client_accounts[name]) >= 2),
        "products_total": len(agent_products),
        "weekly": [
            {
                "clients": active(client_weekly[w]),
                "products": active(product_weekly[w], catalog.AGENT_KINDS),
            }
            for w in weeks
        ],
        "products": [
            {
                "name": p,
                "kind": product_kind[p],
                "tokens": product_tokens[p],
                "accounts": _public_count(len(product_accounts[p])),
            }
            for p in sorted(products, key=lambda p: (-product_tokens[p], p))
        ],
        "kinds": [
            {"kind": kind, "token_share": _share(kind_tokens[kind], total_tokens)}
            for kind in catalog.KINDS
        ],
        "kind_weekly": [
            {
                kind: _share(kind_weekly[w][kind], sum(kind_weekly[w].values()))
                for kind in catalog.KINDS
            }
            for w in weeks
        ],
    }


def build_languages(
    by_week: Mapping[date, Mapping[str, set[str]]], weeks: list[date], messages: int
) -> dict[str, Any]:
    """Summarise per-week, per-account language sets."""
    accounts_by_language: defaultdict[str, set[str]] = defaultdict(set)
    classified: set[str] = set()
    weekly = []
    for w in weeks:
        languages: set[str] = set()
        for account, langs in by_week.get(w, {}).items():
            if langs:
                classified.add(account)
            for language in langs:
                accounts_by_language[language].add(account)
            languages |= langs
        weekly.append(len(languages))
    non_english = {
        a
        for language, accounts in accounts_by_language.items()
        if language != "en"
        for a in accounts
    }
    items = sorted(accounts_by_language.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    return {
        "total": len(accounts_by_language),
        "weekly": weekly,
        "items": [
            {"code": code, "accounts": _public_count(len(accounts))} for code, accounts in items
        ],
        "accounts_classified": len(classified),
        "accounts_non_english": len(non_english),
        "messages_sampled": messages,
    }


def build_payload(
    *,
    generated_at: datetime,
    start: datetime,
    end: datetime,
    daily_rows: Iterable[Mapping[str, Any]],
    client_rows: list[ClientRow],
    country_rows: Iterable[Mapping[str, Any]],
    languages_by_week: Mapping[date, Mapping[str, set[str]]] | None,
    messages_sampled: int,
    registrations_row: Mapping[str, Any] | None = None,
    model_names: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble the public snapshot document.

    ``models`` is ``null`` when ``model_names`` is None (the catalog could not
    be read), rather than every model counted as other.
    """
    daily_rows = list(daily_rows)
    weeks = weeks_between(start, end)
    daily = build_daily(daily_rows, start, end)
    input_tokens = sum(d["input_tokens"] for d in daily)
    output_tokens = sum(d["output_tokens"] for d in daily)
    cached = sum(int(r["cached_tokens"]) for r in daily_rows)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at.isoformat(),
        "window": {"start": start.isoformat(), "end": end.isoformat(), "days": len(daily)},
        "weeks": [w.isoformat() for w in weeks],
        "first_week_partial": start > datetime.combine(weeks[0], datetime.min.time(), UTC),
        "last_week_partial": end
        < datetime.combine(weeks[-1] + timedelta(weeks=1), datetime.min.time(), UTC),
        "totals": {
            "tokens": input_tokens + output_tokens,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "requests": sum(d["requests"] for d in daily),
            "accounts": len({r.user_id for r in client_rows if r.user_id}),
            # Providers that never report cache reads count as uncached, so this is a floor.
            "cached_input_share": _share(cached, input_tokens),
        },
        "registrations": (
            {
                "approved": int(registrations_row["approved"]),
                "waiting": int(registrations_row["waiting"]),
            }
            if registrations_row is not None
            else None
        ),
        "daily": daily,
        "models": (
            build_models(daily_rows, start, end, model_names) if model_names is not None else None
        ),
        "countries": build_countries(country_rows, weeks),
        "languages": (
            build_languages(languages_by_week, weeks, messages_sampled)
            if languages_by_week is not None
            else None
        ),
        "agents": build_agents(client_rows, weeks),
        "thresholds": {
            "min_client_requests": stats_policy().min_client_requests,
            "min_country_requests": stats_policy().min_country_requests,
            "min_public_accounts": stats_policy().min_public_accounts,
        },
    }


# --------------------------------------------------------------------------
# Checkpoints for weeks the prune has removed from api_logs.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LanguageSample:
    """Languages still detectable from ``api_logs``, by week."""

    by_week: dict[date, dict[str, set[str]]]
    messages_by_week: dict[date, int]
    sampled_weeks: frozenset[date]


@dataclass(frozen=True)
class RetentionWrite:
    """Checkpoint rows to refresh for weeks that are still complete in ``api_logs``."""

    language_weeks: tuple[date, ...]
    language_rows: tuple[tuple[date, str, str], ...]
    language_messages: tuple[tuple[date, int], ...]
    client_weeks: tuple[date, ...]
    client_rows: tuple[tuple[date, str, str, str, int, int], ...]
    country_weeks: tuple[date, ...] = ()
    country_rows: tuple[tuple[date, str, str, int], ...] = ()
    # Weeks whose sample failed: their message count goes, so that the next run
    # does not take an earlier, partial checkpoint for the whole week's.
    language_unsampled_weeks: tuple[date, ...] = ()


def account_key(user_id: str | None) -> str:
    """Return a digest of an account id, or ``""`` when there is none.

    Retained rows store the digest so one account is counted once across a
    pruned week and a week still in the logs. The published snapshot never
    includes it.
    """
    if not user_id:
        return ""
    return hashlib.sha256(user_id.encode()).hexdigest()


def _as_date(value: date | datetime) -> date:
    """Return a UTC calendar date. ``datetime`` is a ``date``, so test it first."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC)
        return value.date()
    return value


def pruned_before_day(
    first_log: datetime | None, first_retained: date | datetime | None
) -> date | None:
    """Return the first day still in ``api_logs`` when older days were pruned.

    ``None`` means nothing in front of the remaining logs was removed, so
    every week in the window is still complete. ``date.max`` means the logs
    are gone and only the checkpoint remains.
    """
    retained = _as_date(first_retained) if first_retained is not None else None
    if first_log is None:
        return date.max if retained is not None else None
    start = _as_date(first_log)
    if retained is not None and retained < start:
        return start
    return None


def _week_coverage(week: date, pruned_before: date | None) -> str:
    """Return ``full``, ``partial`` or ``pruned`` for one Monday-start week."""
    if pruned_before is None:
        return "full"
    if week + timedelta(weeks=1) <= pruned_before:
        return "pruned"
    if week < pruned_before:
        return "partial"
    return "full"


def _hashed_languages(by_account: Mapping[str, set[str]]) -> dict[str, set[str]]:
    hashed: dict[str, set[str]] = {}
    for account, languages in by_account.items():
        if not languages:
            continue
        hashed.setdefault(account_key(account), set()).update(languages)
    return hashed


def _prefer_live_languages(
    coverage: str, sampled: bool, live_messages: int, has_retained: bool, prompts_stored: bool
) -> bool:
    """Return whether the live sample should replace this week's checkpoint."""
    if coverage != "full" or not sampled:
        return False
    if live_messages > 0:
        return True
    # No text in this week's logs. When no week had text, a stored checkpoint
    # is the last measurement; wiping it would drop the section.
    return prompts_stored or not has_retained


def merge_language_weeks(
    *,
    weeks: list[date],
    pruned_before: date | None,
    sample: LanguageSample,
    retained_by_week: Mapping[date, Mapping[str, set[str]]],
    retained_messages: Mapping[date, int],
    reused: frozenset[date] = frozenset(),
) -> tuple[dict[date, dict[str, set[str]]] | None, int, RetentionWrite, int]:
    """Combine the live language sample with the checkpoint.

    A week still fully in the logs is re-sampled, unless it is ``reused``: a
    settled week read from its checkpoint, as a re-sample would read it, its
    message count included when it found no language. A week the prune has
    already removed keeps its checkpoint, so a partial tail still in the
    logs is not added on top. Returns the sets ``build_languages`` consumes,
    the messages sampled, the checkpoint to write, and how many weeks came
    from the checkpoint.
    """
    prompts_stored = any(sample.messages_by_week.get(week, 0) > 0 for week in sample.sampled_weeks)
    merged: dict[date, dict[str, set[str]]] = {}
    total = 0
    replace: list[date] = []
    rows: list[tuple[date, str, str]] = []
    message_rows: list[tuple[date, int]] = []
    unsampled: list[date] = []
    from_checkpoint = 0

    def _take_live(week: date, *, checkpoint: bool) -> None:
        nonlocal total
        languages = _hashed_languages(sample.by_week.get(week, {}))
        count = sample.messages_by_week.get(week, 0)
        if languages:
            merged[week] = languages
        total += count
        if not checkpoint:
            return
        replace.append(week)
        message_rows.append((week, count))
        for key, langs in languages.items():
            rows.extend((week, key, language) for language in sorted(langs))

    for week in weeks:
        coverage = _week_coverage(week, pruned_before)
        retained = retained_by_week.get(week, {})
        sampled = week in sample.sampled_weeks
        if week in reused and not sampled:
            if retained:
                merged[week] = {key: set(languages) for key, languages in retained.items()}
            total += retained_messages.get(week, 0)
            from_checkpoint += 1
            continue
        if not sampled and coverage == "full" and week in retained_messages:
            unsampled.append(week)
        if _prefer_live_languages(
            coverage, sampled, sample.messages_by_week.get(week, 0), bool(retained), prompts_stored
        ):
            _take_live(week, checkpoint=True)
            continue
        if retained:
            merged[week] = {key: set(languages) for key, languages in retained.items()}
            total += retained_messages.get(week, 0)
            from_checkpoint += 1
            continue
        if coverage == "partial" and sampled:
            _take_live(week, checkpoint=True)

    has_language = any(languages for accounts in merged.values() for languages in accounts.values())
    if not has_language and total == 0:
        languages_by_week = None
        total = 0
    else:
        languages_by_week = merged
    write = RetentionWrite(
        language_weeks=tuple(replace),
        language_rows=tuple(rows),
        language_messages=tuple(message_rows),
        client_weeks=(),
        client_rows=(),
        language_unsampled_weeks=tuple(unsampled),
    )
    return languages_by_week, total, write, from_checkpoint


def _hashed_client(row: ClientRow) -> ClientRow:
    key = account_key(row.user_id)
    return ClientRow(
        week=_as_date(row.week),
        user_id=key or None,
        agent=(row.agent or "")[:200] or None,
        user_agent=(row.user_agent or "")[:200] or None,
        requests=row.requests,
        tokens=row.tokens,
    )


def _collapse_clients(rows: Iterable[ClientRow]) -> list[ClientRow]:
    """Sum rows that share a week, account, declared agent and User-Agent."""
    collapsed: dict[tuple[date, str | None, str | None, str | None], ClientRow] = {}
    for row in rows:
        identity = (row.week, row.user_id, row.agent, row.user_agent)
        previous = collapsed.get(identity)
        if previous is None:
            collapsed[identity] = row
            continue
        collapsed[identity] = ClientRow(
            week=row.week,
            user_id=row.user_id,
            agent=row.agent,
            user_agent=row.user_agent,
            requests=previous.requests + row.requests,
            tokens=previous.tokens + row.tokens,
        )
    return list(collapsed.values())


def merge_client_rows(
    *,
    weeks: list[date],
    pruned_before: date | None,
    live_rows: Iterable[ClientRow],
    retained_rows: Iterable[ClientRow],
    settled: frozenset[date] = frozenset(),
) -> tuple[list[ClientRow], tuple[date, ...], int]:
    """Combine live client rows with the checkpoint.

    A ``settled`` week (see :func:`settled_weeks`) that has a checkpoint is
    read from it, and not rewritten. Returns the rows ``build_agents`` consumes
    (account ids already digested), the full or newly checkpointed weeks to
    rewrite, and how many weeks came from the checkpoint.
    """
    live_by_week: dict[date, list[ClientRow]] = defaultdict(list)
    for row in live_rows:
        live_by_week[_as_date(row.week)].append(_hashed_client(row))
    retained_by_week: dict[date, list[ClientRow]] = defaultdict(list)
    for row in retained_rows:
        retained_by_week[_as_date(row.week)].append(row)

    merged: list[ClientRow] = []
    replace: list[date] = []
    from_checkpoint = 0
    for week in weeks:
        coverage = _week_coverage(week, pruned_before)
        retained = retained_by_week.get(week, [])
        if week in settled and retained:
            merged.extend(retained)
            from_checkpoint += 1
        elif coverage == "full":
            merged.extend(live_by_week.get(week, []))
            replace.append(week)
        elif retained:
            merged.extend(retained)
            from_checkpoint += 1
        elif coverage == "partial":
            merged.extend(live_by_week.get(week, []))
            replace.append(week)
    return _collapse_clients(merged), tuple(replace), from_checkpoint


def _client_write_row(row: ClientRow) -> tuple[date, str, str, str, int, int]:
    return (
        row.week,
        row.user_id or "",
        row.agent or "",
        row.user_agent or "",
        row.requests,
        row.tokens,
    )


def _retained_languages(
    rows: Iterable[Mapping[str, Any]], sample_rows: Iterable[Mapping[str, Any]]
) -> tuple[dict[date, dict[str, set[str]]], dict[date, int]]:
    """Group checkpoint language rows by week and account digest."""
    by_week: dict[date, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in rows:
        by_week[_as_date(row["week"])][row["account_key"]].add(row["language"])
    counts = {_as_date(row["week"]): int(row["messages_sampled"]) for row in sample_rows}
    return {week: dict(accounts) for week, accounts in by_week.items()}, counts


def _retained_client(row: Mapping[str, Any]) -> ClientRow:
    """Build a client row from a checkpoint. The digest stays in ``user_id``."""
    return ClientRow(
        week=_as_date(row["week"]),
        user_id=row["account_key"] or None,
        agent=row["agent"] or None,
        user_agent=row["user_agent"] or None,
        requests=int(row["requests"]),
        tokens=int(row["tokens"]),
    )


def largest_continent(requests_by_continent: Mapping[str, int]) -> str:
    """The continent to keep for a country seen under several: a known one, then the most requests.

    A GeoIP file can place a country on another continent than the one before it
    did, while a checkpoint has one row per week and country.
    """
    return max(
        requests_by_continent, key=lambda code: (code != "?", requests_by_continent[code], code)
    )


def _one_row_per_country(week: date, rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Sum the rows of one week that name the same country under different continents."""
    by_country: dict[str, Counter[str]] = defaultdict(Counter)
    for row in rows:
        by_country[row["country_code"]][row["continent_code"]] += int(row["requests"])
    return [
        {
            "week": week,
            "country_code": country,
            "continent_code": largest_continent(continents),
            "requests": sum(continents.values()),
        }
        for country, continents in by_country.items()
    ]


def merge_country_checkpoint(
    live_rows: Iterable[Mapping[str, Any]],
    retained_rows: Iterable[Mapping[str, Any]],
    *,
    covered_from: date,
    end: datetime,
) -> tuple[list[dict[str, Any]], tuple[date, ...], tuple[tuple[date, str, str, int], ...]]:
    """Combine the weekly country rollup with its checkpoint, for every week there is.

    ``live_rows`` are :data:`COUNTRIES_SQL` rows over all the rollup holds. A
    week starting on or after ``covered_from``, the first day the rollup fully
    holds, is read from the rollup; when it has also closed by ``end`` it is
    (re)written to the checkpoint. An earlier week, partly or wholly aged out
    of the rollup, is read from its checkpoint, or from what is left of it
    when it has none. Returns the rows, the weeks to rewrite and their rows.
    """
    live: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in live_rows:
        live[_as_date(row["week"])].append(dict(row))
    live = {week: _one_row_per_country(week, found) for week, found in live.items()}
    retained: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for row in retained_rows:
        retained[_as_date(row["week"])].append(dict(row, week=_as_date(row["week"])))

    rows: list[dict[str, Any]] = []
    weeks: list[date] = []
    write: list[tuple[date, str, str, int]] = []
    for week in sorted(live.keys() | retained.keys()):
        if week >= covered_from:
            rows.extend(live.get(week, []))
            closed = datetime.combine(week + timedelta(weeks=1), datetime.min.time(), UTC) <= end
            if closed:
                weeks.append(week)
                write.extend(
                    (week, r["country_code"], r["continent_code"], int(r["requests"]))
                    for r in live.get(week, [])
                    if int(r["requests"]) > 0
                )
        elif week in retained:
            rows.extend(retained[week])
        else:
            rows.extend(live.get(week, []))
    return rows, tuple(weeks), tuple(write)


def build_all_time(
    *,
    since: date,
    totals: Mapping[str, Any],
    before: Iterable[Mapping[str, Any]],
    client_rows: Iterable[ClientRow],
    languages_by_week: Mapping[date, Mapping[str, set[str]]] | None,
    country_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """The headline numbers over everything recorded, not only the window.

    ``totals`` are the window's; ``before`` the request and token sums of the
    retained days and the logs ahead of it. ``client_rows``,
    ``languages_by_week`` and ``country_rows`` already cover every week.
    """
    before = list(before)
    input_tokens = int(totals["input_tokens"]) + sum(int(b["input_tokens"]) for b in before)
    output_tokens = int(totals["output_tokens"]) + sum(int(b["output_tokens"]) for b in before)
    client_rows = list(client_rows)
    agents = build_agents(client_rows, [])
    countries = build_countries(country_rows, [])
    languages = (
        build_languages(languages_by_week, sorted(languages_by_week), 0)
        if languages_by_week is not None
        else None
    )
    return {
        "since": since.isoformat(),
        "tokens": input_tokens + output_tokens,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "requests": int(totals["requests"]) + sum(int(b["requests"]) for b in before),
        "accounts": len({r.user_id for r in client_rows if r.user_id}),
        "countries": {
            "total": countries["total"],
            "total_min_requests": countries["total_min_requests"],
            "continents": countries["continents"],
        },
        "languages": (
            {
                "total": languages["total"],
                "accounts_classified": languages["accounts_classified"],
                "accounts_non_english": languages["accounts_non_english"],
            }
            if languages is not None
            else None
        ),
        "agents": {
            "clients_total": agents["clients_total"],
            "clients_multi_account": agents["clients_multi_account"],
            "products_total": agents["products_total"],
        },
    }


def _command_count(status: str) -> int:
    try:
        return int(str(status).rsplit(" ", 1)[-1])
    except (ValueError, IndexError):
        return 0


async def write_retained_facts(conn: Any, retention: RetentionWrite) -> None:
    """Replace checkpoint rows for the weeks ``retention`` refreshes."""
    if retention.language_weeks:
        weeks = list(retention.language_weeks)
        await conn.execute(DELETE_RETAINED_LANGUAGE_WEEKS_SQL, weeks)
        await conn.execute(DELETE_RETAINED_LANGUAGE_SAMPLE_WEEKS_SQL, weeks)
        if retention.language_rows:
            week_col, key_col, language_col = zip(*retention.language_rows, strict=True)
            await conn.execute(
                INSERT_RETAINED_LANGUAGE_SQL, list(week_col), list(key_col), list(language_col)
            )
        if retention.language_messages:
            message_weeks, message_counts = zip(*retention.language_messages, strict=True)
            await conn.execute(
                INSERT_RETAINED_LANGUAGE_SAMPLE_SQL, list(message_weeks), list(message_counts)
            )
    if retention.language_unsampled_weeks:
        await conn.execute(
            DELETE_RETAINED_LANGUAGE_SAMPLE_WEEKS_SQL, list(retention.language_unsampled_weeks)
        )
    if retention.client_weeks:
        await conn.execute(DELETE_RETAINED_CLIENT_WEEKS_SQL, list(retention.client_weeks))
        if retention.client_rows:
            columns = [list(column) for column in zip(*retention.client_rows, strict=True)]
            await conn.execute(INSERT_RETAINED_CLIENT_SQL, *columns)
    if retention.country_weeks:
        await conn.execute(DELETE_RETAINED_COUNTRY_WEEKS_SQL, list(retention.country_weeks))
        if retention.country_rows:
            columns = [list(column) for column in zip(*retention.country_rows, strict=True)]
            await conn.execute(INSERT_RETAINED_COUNTRY_SQL, *columns)


async def purge_retained_account(conn: Any, user_id: str) -> int:
    """Delete retained language and client rows for one account."""
    key = account_key(user_id)
    if not key:
        return 0
    removed = 0
    for statement in (DELETE_RETAINED_LANGUAGE_ACCOUNT_SQL, DELETE_RETAINED_CLIENT_ACCOUNT_SQL):
        removed += _command_count(await conn.execute(statement, key))
    return removed


# --------------------------------------------------------------------------
# Database I/O
# --------------------------------------------------------------------------


async def _sample_languages(
    conn: Any, weeks: list[date], start: datetime, end: datetime
) -> LanguageSample:
    """Detect each account's languages per week.

    A week whose query fails is left out of ``sampled_weeks`` so its
    checkpoint is kept. A week that succeeds with no text is included, which
    is what an empty week and a deployment that stores no message text look
    like.
    """
    if not weeks or not stats_policy().language_sample_per_account:
        return LanguageSample({}, {}, frozenset())
    version = await conn.fetchval("SHOW server_version_num")
    valid_json = "pg_input_is_valid(l.prompt, 'jsonb')" if int(version) >= 160000 else "TRUE"
    sql = LANGUAGE_SAMPLE_SQL.format(valid_json=valid_json)
    by_week: dict[date, dict[str, set[str]]] = {}
    messages_by_week: dict[date, int] = {}
    sampled: set[date] = set()
    for w in weeks:
        lo = max(start, datetime.combine(w, datetime.min.time(), UTC))
        hi = min(end, datetime.combine(w + timedelta(weeks=1), datetime.min.time(), UTC))
        try:
            rows = await conn.fetch(sql, lo, hi, stats_policy().language_sample_per_account)
        except Exception:
            logger.warning(
                "public_stats: language sample failed for week %s; skipping it", w, exc_info=True
            )
            continue
        sampled.add(w)
        per_account: defaultdict[str, list[Any]] = defaultdict(list)
        count = 0
        for row in rows:
            if row["text"]:
                per_account[row["user_id"]].append(detect_message(row["text"]))
                count += 1
        messages_by_week[w] = count
        by_week[w] = {account: user_languages(found) for account, found in per_account.items()}
    return LanguageSample(by_week, messages_by_week, frozenset(sampled))


async def _visibility_overrides(conn: Any) -> dict[str, str]:
    """Return the runtime required role by canonical model id."""
    if not await conn.fetchval(VISIBILITY_OVERRIDES_TABLE_SQL):
        return {}
    rows = await conn.fetch(VISIBILITY_OVERRIDES_SQL)
    return {row["model_id"]: row["required_role"] for row in rows}


async def compute_snapshot(
    conn: Any,
    *,
    now: datetime | None = None,
    lookback_weeks: int | None = LOOKBACK_WEEKS,
    models_config: Mapping[str, Any] | None = None,
    retention_out: list[RetentionWrite] | None = None,
) -> dict[str, Any]:
    """Read the logs, the country rollup and account statuses and build the snapshot.

    The window starts at the oldest log, or, with ``lookback_weeks``, at most
    that many weeks back. ``models_config`` is the parsed ``models.yaml``;
    without it the snapshot has no per-model section. Request and token totals
    include ``api_log_retained_daily``. Language, agent and account totals
    include the checkpoint of weeks no longer in ``api_logs``. When
    ``retention_out`` is given, the checkpoint to refresh is appended to it.
    """
    include_languages = stats_policy().language_sample_per_account > 0
    now = now or datetime.now(UTC)
    end = now.replace(minute=0, second=0, microsecond=0)
    first_log = await conn.fetchval(FIRST_LOG_SQL)
    first_retained = await conn.fetchval(RETAINED_FIRST_DAY_SQL)
    this_week = datetime.combine(week_start(end.date()), datetime.min.time(), UTC)
    earliest = (
        this_week - timedelta(weeks=lookback_weeks - 1) if lookback_weeks is not None else None
    )
    candidates: list[datetime] = []
    if first_log is not None:
        candidates.append(first_log)
    if first_retained is not None:
        if isinstance(first_retained, datetime):
            first_retained = first_retained.date()
        candidates.append(datetime.combine(first_retained, datetime.min.time(), UTC))
    if not candidates:
        start = earliest or this_week
    elif earliest is None:
        start = min(candidates)
    else:
        start = max(earliest, min(candidates))

    retained_from, retained_until = retained_day_bounds(start, end)
    retained_rows = []
    for row in await conn.fetch(RETAINED_DAILY_SQL, retained_from, retained_until):
        item = dict(row)
        # DATE columns can come back as a midnight datetime. build_daily keys
        # days by datetime.date, so a datetime would miss the chart and the totals.
        day = item["day"]
        if isinstance(day, datetime):
            item["day"] = day.date()
        # The prune stores a missing model as '' because the primary key
        # cannot hold NULL. That traffic is not a named model.
        if item["model"] == "":
            item["model"] = None
        retained_rows.append(item)
    daily_rows = [*await conn.fetch(DAILY_SQL, start, end), *retained_rows]
    geo_from = await conn.fetchval(GEO_COVERED_FROM_SQL)
    # Every week the rollup or its checkpoint holds: the window's country
    # counts take the weeks from its first one on, the all-time count all of them.
    retained_countries = await conn.fetch(RETAINED_COUNTRY_SQL)
    all_countries, country_weeks, country_write = merge_country_checkpoint(
        await conn.fetch(COUNTRIES_SQL, ALL_TIME_START, end),
        retained_countries,
        covered_from=_first_full_day(geo_from),
        end=end,
    )
    first_week = week_start(start.date())
    country_rows = [row for row in all_countries if row["week"] >= first_week]
    previous = previous_snapshot(await conn.fetchrow(PREVIOUS_SNAPSHOT_SQL))
    registrations_row = await conn.fetchrow(REGISTRATIONS_SQL)
    model_names = (
        public_model_names(models_config, await _visibility_overrides(conn))
        if models_config is not None
        else None
    )
    # In the first hour of a week the window can hold no time: it ends at the
    # Monday's midnight and starts there when nothing was logged before that
    # hour or ``lookback_weeks`` is 1, or after it at a request of the hour
    # under way. It then has the open week, the one the next hour's shows.
    weeks = weeks_between(start, end)
    pruned_before = pruned_before_day(first_log, first_retained)
    week_from, week_until = weeks[0], weeks[-1] + timedelta(weeks=1)
    settled = settled_weeks(weeks, previous.window_end if previous is not None else None)
    if include_languages:
        retained_languages, retained_language_counts = _retained_languages(
            await conn.fetch(RETAINED_LANGUAGE_SQL, week_from, week_until),
            await conn.fetch(RETAINED_LANGUAGE_SAMPLE_SQL, week_from, week_until),
        )
        # A settled week with a checkpoint is read from it, not sampled again.
        reused_languages = frozenset(w for w in settled if w in retained_language_counts)
        sample = await _sample_languages(
            conn, [w for w in weeks if w not in reused_languages], start, end
        )
        languages, messages, language_write, language_weeks = merge_language_weeks(
            weeks=weeks,
            pruned_before=pruned_before,
            sample=sample,
            retained_by_week=retained_languages,
            retained_messages=retained_language_counts,
            reused=reused_languages,
        )
    else:
        languages, messages, language_weeks = None, 0, 0
        language_write = RetentionWrite((), (), (), (), ())
    retained_clients = [
        _retained_client(row)
        for row in await conn.fetch(RETAINED_CLIENT_SQL, week_from, week_until)
    ]
    client_checkpoints = {row.week for row in retained_clients}
    client_scan = [w for w in weeks if w not in settled or w not in client_checkpoints]
    live_clients = []
    if client_scan:
        scan_from = max(start, datetime.combine(client_scan[0], datetime.min.time(), UTC))
        live_clients = [
            ClientRow(
                week=row["week"],
                user_id=row["user_id"],
                agent=row["agent"],
                user_agent=row["user_agent"],
                requests=int(row["requests"]),
                tokens=int(row["tokens"]),
            )
            for row in await conn.fetch(CLIENTS_SQL, scan_from, end)
        ]
    client_rows, client_weeks, client_checkpoint_weeks = merge_client_rows(
        weeks=weeks,
        pruned_before=pruned_before,
        live_rows=live_clients,
        retained_rows=retained_clients,
        settled=frozenset(settled & client_checkpoints),
    )
    if language_weeks or client_checkpoint_weeks:
        logger.info(
            "public_stats: read %s language week(s) and %s client week(s) from the checkpoint",
            language_weeks,
            client_checkpoint_weeks,
        )
    if retention_out is not None:
        client_write = [
            _client_write_row(row) for row in client_rows if row.week in set(client_weeks)
        ]
        retention_out.append(
            RetentionWrite(
                language_weeks=language_write.language_weeks,
                language_rows=language_write.language_rows,
                language_messages=language_write.language_messages,
                client_weeks=client_weeks,
                client_rows=tuple(client_write),
                country_weeks=country_weeks,
                country_rows=country_write,
                language_unsampled_weeks=language_write.language_unsampled_weeks,
            )
        )
    payload = build_payload(
        generated_at=now,
        start=start,
        end=end,
        daily_rows=daily_rows,
        client_rows=client_rows,
        country_rows=country_rows,
        languages_by_week=languages,
        messages_sampled=messages,
        registrations_row=registrations_row,
        model_names=model_names,
    )
    countries = payload["countries"]
    countries["weekly"], filled = merge_country_weeks(
        weeks,
        countries["weekly"],
        covered_from=_first_full_day(geo_from),
        carried=previous.country_weekly if previous is not None else {},
    )
    # The counts reach back as far as the rollup holds, or a checkpoint of a
    # week in the window does.
    held_from = [geo_from.astimezone(UTC).date()] if geo_from is not None else []
    held_from += [
        week for week in {_as_date(row["week"]) for row in retained_countries} if week >= first_week
    ]
    if held_from:
        countries["since"] = max(start.date(), min(held_from)).isoformat()
    if filled:
        logger.info(
            "public_stats: kept %s week(s) of country counts from the previous snapshot",
            filled,
        )

    # The weeks before the window come from their checkpoints only.
    earlier_clients = [
        _retained_client(row)
        for row in await conn.fetch(RETAINED_CLIENT_SQL, ALL_TIME_START.date(), week_from)
        if _as_date(row["week"]) < week_from
    ]
    earlier_languages: dict[date, dict[str, set[str]]] = {}
    if include_languages:
        earlier_languages, _ = _retained_languages(
            [
                row
                for row in await conn.fetch(RETAINED_LANGUAGE_SQL, ALL_TIME_START.date(), week_from)
                if _as_date(row["week"]) < week_from
            ],
            [],
        )
    all_languages: dict[date, dict[str, set[str]]] | None = None
    if languages is not None or earlier_languages:
        all_languages = {**earlier_languages, **(languages or {})}
    # The oldest log's day. A checkpoint is kept by week, and its Monday can come
    # before any log; a week moves the day back only when it ended before it.
    oldest = min(_as_date(day) for day in (start, first_log, first_retained) if day is not None)
    weekly = [
        *(row.week for row in earlier_clients),
        *earlier_languages,
        *(_as_date(row["week"]) for row in all_countries),
    ]
    since = min([oldest, *(week for week in weekly if week + timedelta(weeks=1) <= oldest)])
    payload["all_time"] = build_all_time(
        since=since,
        totals=payload["totals"],
        before=[
            await conn.fetchrow(RETAINED_TOTALS_BEFORE_SQL, retained_from),
            await conn.fetchrow(LOG_TOTALS_BEFORE_SQL, start),
        ],
        client_rows=_collapse_clients([*earlier_clients, *client_rows]),
        languages_by_week=all_languages,
        country_rows=all_countries,
    )
    return payload


async def load_models_config(conn: Any) -> dict[str, Any] | None:
    """Return the model catalog the gateway serves, read on the job's connection.

    The job runs in a process of its own, which has read no configuration:
    load it first, extensions included (their adapter kinds are part of a
    valid catalog), as a command-line tool does, or every model counts as
    "other". ``None`` when nothing could be read or no catalog is stored; the
    snapshot then has no per-model section, as before a catalog existed.
    """
    from serving.config import app_config
    from serving.config.app_config_store import AppConfigStore
    from serving.config.documents import get
    from serving.extensions import load_backend_extensions

    try:
        load_backend_extensions()
        await app_config.load(AppConfigStore(conn), bootstrap=False)
        models = get("models")
    except Exception:
        logger.warning(
            "public_stats: cannot read the model catalog; leaving out models", exc_info=True
        )
        return None
    return models or None


async def store_snapshot(
    conn: Any, payload: dict[str, Any], retention: RetentionWrite | None = None
) -> None:
    """Insert the snapshot and keep only the newest ``KEEP_SNAPSHOTS``.

    ``retention`` refreshes language and client checkpoints in the same
    transaction, so a failed snapshot does not leave a half-written week.
    """
    document = stats_policy().project(payload)
    if document is None:
        raise ValueError("The site withheld this public snapshot")
    async with conn.transaction():
        if retention is not None:
            await write_retained_facts(conn, retention)
        await conn.execute(INSERT_SNAPSHOT_SQL, json.dumps(document, separators=(",", ":")))
        await conn.execute(PRUNE_SNAPSHOTS_SQL, KEEP_SNAPSHOTS)


async def _main(args: argparse.Namespace) -> int:
    import asyncpg

    from serving.config.settings import get_settings
    from serving.extensions import load_backend_extensions

    load_backend_extensions()
    if site_reports().public_stats is None:
        logger.error("public_stats: no statistics policy installed")
        return 2
    settings = get_settings()
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        server_settings={
            "application_name": "public_stats",
            "statement_timeout": str(STATEMENT_TIMEOUT_MS),
        },
    )
    try:
        retained: list[RetentionWrite] = []
        payload = await compute_snapshot(
            conn,
            lookback_weeks=args.weeks,
            models_config=await load_models_config(conn),
            retention_out=None if args.dry_run else retained,
        )
        if args.dry_run:
            document = stats_policy().project(payload)
            if document is None:
                logger.error("public_stats: the site withheld this snapshot")
                return 2
            json.dump(document, sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            await store_snapshot(conn, payload, retained[0] if retained else None)
        totals = payload["totals"]
        models = payload["models"]
        languages = payload["languages"]
        registrations = payload["registrations"]
        logger.info(
            "public_stats: %s snapshot for %s days: %s tokens, %s named models, %s countries, "
            "%s languages, %s clients; %s approved accounts, %s waiting",
            "computed" if args.dry_run else "stored",
            payload["window"]["days"],
            totals["tokens"],
            len(models["items"]) if models else "no",
            payload["countries"]["total"],
            languages["total"] if languages else "no",
            payload["agents"]["clients_total"],
            registrations["approved"],
            registrations["waiting"],
        )
    finally:
        await conn.close()
    return 0


def cli(argv: list[str] | None = None) -> int:
    """Compute today's public stats snapshot and store it (or print it with --dry-run)."""
    parser = argparse.ArgumentParser(description=cli.__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="print the snapshot instead of storing it"
    )
    parser.add_argument(
        "--weeks",
        type=int,
        default=LOOKBACK_WEEKS,
        help="chart only the last WEEKS weeks (default: everything since the oldest log)",
    )
    args = parser.parse_args(argv)
    if args.weeks is not None and args.weeks < 1:
        parser.error("--weeks must be at least 1")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(cli())
