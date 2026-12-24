r"""Backfill the public stats checkpoints from ``api_logs`` archives.

The all-time numbers on ``/stats`` add every retained day and checkpointed
week. Rows pruned from ``api_logs`` before those existed are counted nowhere,
but their archives (the CSV the prune uploads, or the weekly JSONL export) still
hold them. This tool reads such an archive, decompressed, on stdin and adds
what the snapshot job would have kept from it:

``daily``      requests and tokens per day and model (``api_log_retained_daily``)
``clients``    per week, account digest, declared agent and User-Agent
               (``api_log_retained_client``)
``languages``  the per-week language sample of each account digest
               (``api_log_retained_language`` and ``..._language_sample``)
``countries``  requests per week and country (``api_log_retained_country``)

Rows are counted once by id, so overlapping archives can be streamed together.
Only aggregates are written, as the snapshot job writes them: account ids
become digests, addresses become countries, and message text is read only to
detect its language.

Every write adds to what is there, so a range must never be counted twice.
The tool refuses a run that would:

* count a row still in ``api_logs`` (the snapshot reads it live);
* write ``daily`` for a day the prune already counted, other than the first and
  last day of the range, which may be split between the two;
* write ``clients`` or ``languages`` for a week ``api_logs`` still reaches, which
  the snapshot job may still rewrite;
* overlap, for any table, a range an earlier backfill recorded in
  ``api_log_retained_backfill``.

``countries`` rows of a week the country rollup fully holds are dropped: the
job checkpoints those weeks itself.

Usage, in the backend container (it has the GeoIP database and the settings)::

    aws s3 cp s3://.../api_logs_before_X.csv.zst - | zstd -dc |
      docker exec -i hybridinference-backend \
        python -m serving.analytics.public_stats_backfill --format csv --dry-run

``--until`` defaults to just after the newest row read; ``--from previous``
starts where the newest recorded backfill of the same tables ended.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import heapq
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from serving.analytics.language_id import detect_message, user_languages
from serving.analytics.public_stats import (
    stats_policy,
    STATEMENT_TIMEOUT_MS,
    account_key,
    largest_continent,
    week_start,
)
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

logger = get_logger(__name__)

TABLES = ("daily", "clients", "languages", "countries")
# The language sample reads at most this much of a message, as LANGUAGE_SAMPLE_SQL does.
MAX_MESSAGE_CHARS = 6000
# The text blocks LANGUAGE_SAMPLE_SQL reads from a list-valued message content.
_TEXT_BLOCKS = frozenset({"text", "input_text"})
_ONE_MICROSECOND = timedelta(microseconds=1)

LEDGER_OVERLAP_SQL = """
SELECT id, tables, range_from, range_until
FROM api_log_retained_backfill
WHERE tables && $1::text[]
  AND tstzrange(COALESCE(range_from, '-infinity'), range_until)
      && tstzrange(COALESCE($2::timestamptz, '-infinity'), $3::timestamptz)
"""
LEDGER_PREVIOUS_END_SQL = """
SELECT MAX(range_until) FROM api_log_retained_backfill WHERE tables && $1::text[]
"""
LEDGER_INSERT_SQL = """
INSERT INTO api_log_retained_backfill (tables, range_from, range_until, rows_counted, source)
VALUES ($1::text[], $2, $3, $4, $5)
"""
LOGS_IN_RANGE_SQL = """
SELECT MIN(timestamp) FROM api_logs
WHERE timestamp >= COALESCE($1::timestamptz, '-infinity') AND timestamp < $2
"""
FIRST_LOG_SQL = "SELECT MIN(timestamp) FROM api_logs"
RETAINED_DAYS_SQL = """
SELECT DISTINCT day FROM api_log_retained_daily WHERE day = ANY($1::date[])
"""
GEO_COVERED_FROM_SQL = "SELECT MIN(hour_bucket) FROM geo_hourly_coverage"
ACCOUNTS_SQL = "SELECT id FROM users"
CHECKPOINTED_WEEKS_SQL = """
SELECT week FROM api_log_retained_client WHERE week = ANY($1::date[])
UNION
SELECT week FROM api_log_retained_language_sample WHERE week = ANY($1::date[])
"""

UPSERT_DAILY_SQL = """
INSERT INTO api_log_retained_daily AS r
    (day, model, requests, input_tokens, output_tokens, cached_tokens)
SELECT * FROM unnest($1::date[], $2::text[], $3::bigint[], $4::bigint[], $5::bigint[], $6::bigint[])
ON CONFLICT (day, model) DO UPDATE SET
    requests = r.requests + EXCLUDED.requests,
    input_tokens = r.input_tokens + EXCLUDED.input_tokens,
    output_tokens = r.output_tokens + EXCLUDED.output_tokens,
    cached_tokens = r.cached_tokens + EXCLUDED.cached_tokens
"""
UPSERT_CLIENT_SQL = """
INSERT INTO api_log_retained_client AS r
    (week, account_key, agent, user_agent, requests, tokens)
SELECT * FROM unnest($1::date[], $2::text[], $3::text[], $4::text[], $5::bigint[], $6::bigint[])
ON CONFLICT (week, account_key, agent, user_agent) DO UPDATE SET
    requests = r.requests + EXCLUDED.requests,
    tokens = r.tokens + EXCLUDED.tokens
"""
UPSERT_LANGUAGE_SQL = """
INSERT INTO api_log_retained_language (week, account_key, language)
SELECT * FROM unnest($1::date[], $2::text[], $3::text[])
ON CONFLICT DO NOTHING
"""
UPSERT_LANGUAGE_SAMPLE_SQL = """
INSERT INTO api_log_retained_language_sample AS r (week, messages_sampled)
SELECT * FROM unnest($1::date[], $2::bigint[])
ON CONFLICT (week) DO UPDATE SET messages_sampled = r.messages_sampled + EXCLUDED.messages_sampled
"""
UPSERT_COUNTRY_SQL = """
INSERT INTO api_log_retained_country AS r (week, country_code, continent_code, requests)
SELECT * FROM unnest($1::date[], $2::text[], $3::text[], $4::bigint[])
ON CONFLICT (week, country_code) DO UPDATE SET requests = r.requests + EXCLUDED.requests
"""


class BackfillRefused(RuntimeError):
    """The run would count something twice; nothing was written."""


# --------------------------------------------------------------------------
# Reading archive rows
# --------------------------------------------------------------------------


def _null(value: Any) -> Any:
    """CSV writes NULL as an empty field; older JSONL exports wrote ``"None"``."""
    if value is None or value == "" or value == "None":
        return None
    return value


def _int(value: Any) -> int | None:
    value = _null(value)
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _timestamp(value: Any) -> datetime | None:
    value = _null(value)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _metadata(value: Any) -> dict[str, Any]:
    value = _null(value)
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class LogRow:
    """The columns of one ``api_logs`` row the checkpoints read."""

    id: int
    timestamp: datetime
    status_code: int | None
    model_id: str | None
    user_id: str | None
    prompt_tokens: int
    completion_tokens: int
    cache_read_tokens: int
    metadata: dict[str, Any]
    last_user_msg_hash: int | None
    last_user_msg_chars: int | None
    prompt: str | None


def parse_row(raw: Mapping[str, Any]) -> LogRow | None:
    """Normalise one archive record; ``None`` for a header or an unreadable row."""
    row_id = _int(raw.get("id"))
    timestamp = _timestamp(raw.get("timestamp"))
    if row_id is None or timestamp is None:
        return None
    prompt = _null(raw.get("prompt"))
    return LogRow(
        id=row_id,
        timestamp=timestamp,
        status_code=_int(raw.get("status_code")),
        model_id=_null(raw.get("model_id")),
        user_id=_null(raw.get("user_id")),
        prompt_tokens=_int(raw.get("prompt_tokens")) or 0,
        completion_tokens=_int(raw.get("completion_tokens")) or 0,
        cache_read_tokens=_int(raw.get("cache_read_tokens")) or 0,
        metadata=_metadata(raw.get("metadata")),
        last_user_msg_hash=_int(raw.get("last_user_msg_hash")),
        last_user_msg_chars=_int(raw.get("last_user_msg_chars")),
        prompt=prompt if isinstance(prompt, str) else None,
    )


def read_csv(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Records of one or more concatenated ``COPY ... CSV HEADER`` archives."""
    csv.field_size_limit(sys.maxsize)
    reader = csv.reader(lines)
    header: list[str] | None = None
    for values in reader:
        if values and values[0] == "id":
            header = values  # each concatenated archive starts with its own header
            continue
        if header is None:
            raise ValueError("the CSV stream does not start with a header row")
        yield dict(zip(header, values, strict=False))


def read_jsonl(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Records of the weekly JSONL export, one object per line."""
    for line in lines:
        line = line.strip()
        if line:
            yield json.loads(line)


def last_user_message(prompt: str | None) -> str | None:
    """The newest user message of a stored prompt, as LANGUAGE_SAMPLE_SQL reads it."""
    if not prompt or not prompt.startswith("["):
        return None
    try:
        messages = json.loads(prompt)
    except ValueError:
        return None
    if not isinstance(messages, list):
        return None
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text: str | None = content
        elif isinstance(content, list):
            parts = [
                str(block["text"])
                for block in content
                if isinstance(block, dict)
                and block.get("type") in _TEXT_BLOCKS
                and isinstance(block.get("text"), str)
            ]
            text = "\n".join(parts) if parts else None
        else:
            text = None
        return text[:MAX_MESSAGE_CHARS] if text is not None else None
    return None


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def _is_probe(metadata: Mapping[str, Any]) -> bool:
    return str(metadata.get("synthetic_probe", "false")).lower() == "true"


def _requested_model(row: LogRow) -> str:
    auto = row.metadata.get("auto")
    requested = auto.get("requested") if isinstance(auto, dict) else None
    # The prune stores a missing model as '' (the key cannot hold NULL).
    return str(requested or row.model_id or "")


@dataclass
class _Candidates:
    """The site-selected smallest message hashes of one account-week.

    A max-heap on the hash (stored negated) keeps the smallest ones; each hash
    keeps the text of its lowest-id row, the request that first carried it.
    """

    heap: list[tuple[int, int]] = field(default_factory=list)
    rows: dict[int, tuple[int, str | None]] = field(default_factory=dict)

    def offer(self, digest: int, row_id: int, prompt: str | None) -> None:
        if not stats_policy().language_sample_per_account:
            raise BackfillRefused("language sampling is disabled")
        held = self.rows.get(digest)
        if held is not None:
            if row_id < held[0]:
                self.rows[digest] = (row_id, last_user_message(prompt))
            return
        if len(self.heap) >= stats_policy().language_sample_per_account:
            largest = -self.heap[0][0]
            if digest >= largest:
                return
            heapq.heappop(self.heap)
            del self.rows[largest]
        heapq.heappush(self.heap, (-digest, digest))
        self.rows[digest] = (row_id, last_user_message(prompt))

    def texts(self) -> list[str]:
        return [text for _, text in self.rows.values() if text]


@dataclass
class Backfill:
    """Accumulates what the checkpoints keep from a stream of archive rows."""

    tables: frozenset[str]
    range_from: datetime | None
    range_until: datetime | None
    resolver: Any = None
    # Accounts that still exist. A deleted account's checkpoint rows were
    # purged with it, so its archived rows add nothing that names it.
    accounts: frozenset[str] | None = None
    rows_read: int = 0
    deleted_account_rows: int = 0
    rows_counted: int = 0
    duplicates: int = 0
    outside: int = 0
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    _seen: set[int] = field(default_factory=set)
    daily: defaultdict[tuple[date, str], list[int]] = field(
        default_factory=lambda: defaultdict(lambda: [0, 0, 0, 0])
    )
    clients: defaultdict[tuple[date, str, str, str], list[int]] = field(
        default_factory=lambda: defaultdict(lambda: [0, 0])
    )
    candidates: defaultdict[tuple[date, str], _Candidates] = field(
        default_factory=lambda: defaultdict(_Candidates)
    )
    countries: Counter[tuple[date, str, str]] = field(default_factory=Counter)

    def add(self, row: LogRow) -> None:
        """Count one row, once, if it falls in the range."""
        self.rows_read += 1
        if self.range_from is not None and row.timestamp < self.range_from:
            self.outside += 1
            return
        if self.range_until is not None and row.timestamp >= self.range_until:
            self.outside += 1
            return
        if row.id in self._seen:
            self.duplicates += 1
            return
        self._seen.add(row.id)
        self.rows_counted += 1
        if self.first_seen is None or row.timestamp < self.first_seen:
            self.first_seen = row.timestamp
        if self.last_seen is None or row.timestamp > self.last_seen:
            self.last_seen = row.timestamp
        if _is_probe(row.metadata):
            return
        week = week_start(row.timestamp.date())
        if "countries" in self.tables:
            # The country rollup counts every non-probe request, failed ones too.
            alpha3, _, continent = self.resolver.resolve(row.metadata.get("ip"))
            if not alpha3.startswith("?"):
                self.countries[(week, alpha3, continent)] += 1
        if row.status_code != 200:
            return
        named = True
        if row.user_id and self.accounts is not None and row.user_id not in self.accounts:
            self.deleted_account_rows += 1
            named = False
        if "daily" in self.tables:
            counts = self.daily[(row.timestamp.date(), _requested_model(row))]
            counts[0] += 1
            counts[1] += row.prompt_tokens
            counts[2] += row.completion_tokens
            counts[3] += row.cache_read_tokens
        if "clients" in self.tables and named:
            agent = str(row.metadata.get("agent") or "")[:200]
            user_agent = str(row.metadata.get("user_agent") or "")[:200]
            counts = self.clients[(week, account_key(row.user_id), agent, user_agent)]
            counts[0] += 1
            counts[1] += row.prompt_tokens + row.completion_tokens
        if (
            "languages" in self.tables
            and named
            and row.user_id
            and row.last_user_msg_hash is not None
            and row.last_user_msg_chars is not None
            and 8 <= row.last_user_msg_chars <= 8000
        ):
            self.candidates[(week, row.user_id)].offer(row.last_user_msg_hash, row.id, row.prompt)

    def effective_until(self) -> datetime | None:
        """The range's end: ``--until``, else just after the newest row counted."""
        if self.range_until is not None:
            return self.range_until
        return self.last_seen + _ONE_MICROSECOND if self.last_seen is not None else None

    def language_rows(self) -> tuple[list[tuple[date, str, str]], dict[date, int]]:
        """Detect each account-week's languages; return checkpoint rows and message counts."""
        rows: list[tuple[date, str, str]] = []
        messages: Counter[date] = Counter()
        for (week, user_id), found in self.candidates.items():
            texts = found.texts()
            messages[week] += len(texts)
            languages = user_languages(detect_message(text) for text in texts)
            key = account_key(user_id)
            rows.extend((week, key, language) for language in sorted(languages))
        return sorted(rows), dict(messages)


# --------------------------------------------------------------------------
# Writing, with the guards against counting a row twice
# --------------------------------------------------------------------------


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


async def check_and_write(conn: Any, backfill: Backfill, *, source: str, dry_run: bool) -> dict:
    """Refuse a run that would count something twice; otherwise write it and record it."""
    tables = sorted(backfill.tables)
    until = backfill.effective_until()
    if until is None:
        raise BackfillRefused("no row fell in the range; nothing to write")
    since = backfill.range_from

    overlap = await conn.fetch(LEDGER_OVERLAP_SQL, tables, since, until)
    if overlap:
        raise BackfillRefused(
            "an earlier backfill already covers part of this range: "
            + "; ".join(
                f"#{r['id']} {list(r['tables'])} {r['range_from']} to {r['range_until']}"
                for r in overlap
            )
        )
    live = await conn.fetchval(LOGS_IN_RANGE_SQL, since, until)
    if live is not None:
        raise BackfillRefused(
            f"api_logs still holds rows in the range (from {live}); the snapshot counts them"
        )

    daily_days = sorted({day for day, _ in backfill.daily})
    if daily_days:
        inner = _days(daily_days[0], daily_days[-1])[1:-1]
        counted = await conn.fetch(RETAINED_DAYS_SQL, inner) if inner else []
        if counted:
            raise BackfillRefused(
                "the prune already counted these days: "
                + ", ".join(sorted(str(r["day"]) for r in counted)[:10])
            )

    weeks_touched = sorted(
        {week for week, *_ in backfill.clients} | {week for week, _ in backfill.candidates}
    )
    if weeks_touched:
        first_log = await conn.fetchval(FIRST_LOG_SQL)
        if first_log is not None:
            first_week = week_start(first_log.astimezone(UTC).date())
            late = [w for w in weeks_touched if w >= first_week]
            if late:
                raise BackfillRefused(
                    f"api_logs still reaches week {late[0]}; the snapshot job keeps its checkpoint"
                )
        # As with days, only the first and last week may be split with a checkpoint.
        inner_weeks = [
            weeks_touched[0] + timedelta(weeks=i)
            for i in range(1, (weeks_touched[-1] - weeks_touched[0]).days // 7)
        ]
        checkpointed = await conn.fetch(CHECKPOINTED_WEEKS_SQL, inner_weeks) if inner_weeks else []
        if checkpointed:
            raise BackfillRefused(
                "these weeks already have a client or language checkpoint: "
                + ", ".join(sorted(str(r["week"]) for r in checkpointed)[:10])
            )

    geo_from = await conn.fetchval(GEO_COVERED_FROM_SQL)
    covered_from = date.max
    if geo_from is not None:
        first = geo_from.astimezone(UTC)
        covered_from = first.date() + timedelta(
            days=0 if first.time() == datetime.min.time() else 1
        )
    # One row per week and country, as the checkpoint keeps them.
    by_country: defaultdict[tuple[date, str], Counter[str]] = defaultdict(Counter)
    dropped = 0
    for (week, country, continent), n in backfill.countries.items():
        if week < covered_from:
            by_country[(week, country)][continent] += n
        else:
            dropped += 1
    countries = {
        (week, country, largest_continent(found)): sum(found.values())
        for (week, country), found in by_country.items()
    }

    language_rows, language_messages = backfill.language_rows()
    summary = {
        "tables": tables,
        "range_from": since.isoformat() if since else None,
        "range_until": until.isoformat(),
        "rows_read": backfill.rows_read,
        "rows_counted": backfill.rows_counted,
        "rows_outside_range": backfill.outside,
        "duplicates": backfill.duplicates,
        "deleted_account_rows": backfill.deleted_account_rows,
        "first_row": backfill.first_seen.isoformat() if backfill.first_seen else None,
        "last_row": backfill.last_seen.isoformat() if backfill.last_seen else None,
        "daily": {
            "days": len(daily_days),
            "requests": sum(c[0] for c in backfill.daily.values()),
            "tokens": sum(c[1] + c[2] for c in backfill.daily.values()),
        },
        "clients": {
            "rows": len(backfill.clients),
            "weeks": len({k[0] for k in backfill.clients}),
            "accounts": len({k[1] for k in backfill.clients if k[1]}),
        },
        "languages": {
            "rows": len(language_rows),
            "languages": len({r[2] for r in language_rows}),
            "messages_sampled": sum(language_messages.values()),
        },
        "countries": {
            "rows": len(countries),
            "countries": len({k[1] for k in countries}),
            "dropped_rows_the_rollup_holds": dropped,
        },
        "written": False,
    }
    if dry_run:
        return summary

    async with conn.transaction():
        if backfill.daily:
            keys = sorted(backfill.daily)
            await conn.execute(
                UPSERT_DAILY_SQL,
                [k[0] for k in keys],
                [k[1] for k in keys],
                *([backfill.daily[k][i] for k in keys] for i in range(4)),
            )
        if backfill.clients:
            client_keys = sorted(backfill.clients)
            await conn.execute(
                UPSERT_CLIENT_SQL,
                *([k[i] for k in client_keys] for i in range(4)),
                [backfill.clients[k][0] for k in client_keys],
                [backfill.clients[k][1] for k in client_keys],
            )
        if language_rows:
            await conn.execute(
                UPSERT_LANGUAGE_SQL, *(list(col) for col in zip(*language_rows, strict=True))
            )
        if language_messages:
            weeks = sorted(language_messages)
            await conn.execute(
                UPSERT_LANGUAGE_SAMPLE_SQL, weeks, [language_messages[w] for w in weeks]
            )
        if countries:
            country_keys = sorted(countries)
            await conn.execute(
                UPSERT_COUNTRY_SQL,
                *([k[i] for k in country_keys] for i in range(3)),
                [countries[k] for k in country_keys],
            )
        await conn.execute(LEDGER_INSERT_SQL, tables, since, until, backfill.rows_counted, source)
    summary["written"] = True
    return summary


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def _parse_bound(value: str | None) -> datetime | None | str:
    if value is None or value == "previous":
        return value
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


async def _main(args: argparse.Namespace) -> int:
    import asyncpg

    from serving.config.settings import get_settings
    from serving.utils.geo_resolver import GeoResolver

    from serving.extensions import load_backend_extensions
    from serving.analytics.site_reports import site_reports

    load_backend_extensions()
    policy = site_reports().public_stats
    if policy is None or ("languages" in args.tables and not policy.language_sample_per_account):
        logger.error("public_stats_backfill: requested statistics are disabled")
        return 2
    tables = frozenset(args.tables)
    settings = get_settings()
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        server_settings={
            "application_name": "public_stats_backfill",
            "statement_timeout": str(STATEMENT_TIMEOUT_MS),
        },
    )
    resolver = None
    try:
        range_from = args.range_from
        if range_from == "previous":
            range_from = await conn.fetchval(LEDGER_PREVIOUS_END_SQL, sorted(tables))
            if range_from is None:
                raise BackfillRefused("--from previous: no earlier backfill of these tables")
        if "countries" in tables:
            resolver = GeoResolver()
            if not resolver.country_enabled:
                raise BackfillRefused("the country GeoIP database is unavailable")
        accounts = frozenset(r["id"] for r in await conn.fetch(ACCOUNTS_SQL))
        backfill = Backfill(
            tables=tables,
            range_from=range_from,
            range_until=args.range_until,
            resolver=resolver,
            accounts=accounts,
        )
        reader = read_csv if args.format == "csv" else read_jsonl
        stream = open(sys.stdin.fileno(), encoding="utf-8", errors="replace", newline="")  # noqa: SIM115
        for record in reader(stream):
            row = parse_row(record)
            if row is not None:
                backfill.add(row)
            if backfill.rows_read and backfill.rows_read % 1_000_000 == 0:
                logger.info(
                    "public_stats_backfill: %s rows read, %s counted, newest %s",
                    backfill.rows_read,
                    backfill.rows_counted,
                    backfill.last_seen,
                )
        summary = await check_and_write(conn, backfill, source=args.source, dry_run=args.dry_run)
    except BackfillRefused as refused:
        logger.error("public_stats_backfill: refused: %s", refused)
        return 2
    finally:
        if resolver is not None:
            resolver.close()
        await conn.close()
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cli(argv: list[str] | None = None) -> int:
    """Add the public stats checkpoints of archived api_logs rows read from stdin."""
    parser = argparse.ArgumentParser(description=cli.__doc__)
    parser.add_argument("--format", choices=("csv", "jsonl"), required=True)
    parser.add_argument(
        "--tables",
        type=lambda v: [t.strip() for t in v.split(",") if t.strip()],
        default=list(TABLES),
        help=f"comma-separated subset of {','.join(TABLES)} (default: all)",
    )
    parser.add_argument(
        "--from",
        dest="range_from",
        type=_parse_bound,
        default=None,
        help="count rows at or after this time (ISO 8601, UTC if no offset), or 'previous'",
    )
    parser.add_argument(
        "--until",
        dest="range_until",
        type=_parse_bound,
        default=None,
        help="count rows before this time; default: just after the newest row read",
    )
    parser.add_argument("--source", default="", help="what was read, recorded with the run")
    parser.add_argument("--dry-run", action="store_true", help="check and summarise, write nothing")
    args = parser.parse_args(argv)
    unknown = set(args.tables) - set(TABLES)
    if unknown or not args.tables:
        parser.error(f"--tables must name some of {', '.join(TABLES)}")
    if args.range_until == "previous":
        parser.error("--until cannot be 'previous'")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(cli())
