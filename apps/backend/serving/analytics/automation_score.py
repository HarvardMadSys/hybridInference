"""Aggregate activity features without classifying or acting on accounts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    import asyncpg


def _scope(user_ids: Sequence[str] | None) -> tuple[str, tuple[Any, ...]]:
    """Return the shared WHERE clause and params for the window (+ optional users).

    The day count is cast to ``int`` so the ``make_interval(days => ...)``
    argument binds as int4 regardless of how the driver infers the type.
    """
    clause = "timestamp >= now() - make_interval(days => $1::int) AND user_id IS NOT NULL"
    if user_ids is None:
        return clause, ()
    return clause + " AND user_id = ANY($2::text[])", (list(user_ids),)


async def aggregate_user_activity(
    conn: asyncpg.Connection,
    *,
    days: int = 30,
    user_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return one set of raw features per active account, optionally scoped by ID."""
    if user_ids is not None and not list(user_ids):
        return []
    scope, extra = _scope(user_ids)
    args = (days, *extra)

    base = await conn.fetch(
        f"""
        SELECT user_id,
               count(*) AS n_req,
               count(*) FILTER (WHERE num_user_turns IS NOT NULL) AS n_chat,
               count(*) FILTER (WHERE num_user_turns = 1) AS n_oneshot,
               percentile_disc(0.9) WITHIN GROUP (ORDER BY num_user_turns) AS p90_depth,
               count(*) FILTER (WHERE num_tool_calls IS NOT NULL) AS n_toolrows,
               count(*) FILTER (WHERE num_tool_calls > 0) AS n_toolpos,
               count(*) FILTER (WHERE prompt_tokens > 0) AS n_sz,
               percentile_cont(0.25) WITHIN GROUP (ORDER BY nullif(prompt_tokens, 0)) AS p25_sz,
               percentile_cont(0.5)  WITHIN GROUP (ORDER BY nullif(prompt_tokens, 0)) AS p50_sz,
               percentile_cont(0.75) WITHIN GROUP (ORDER BY nullif(prompt_tokens, 0)) AS p75_sz,
               count(*) FILTER (WHERE metadata->>'agent' IS NOT NULL) AS n_agent,
               count(*) FILTER (WHERE last_user_msg_chars > 0) AS n_umsg_sz,
               percentile_cont(0.25) WITHIN GROUP (ORDER BY nullif(last_user_msg_chars, 0)) AS p25_umsg,
               percentile_cont(0.5)  WITHIN GROUP (ORDER BY nullif(last_user_msg_chars, 0)) AS p50_umsg,
               percentile_cont(0.75) WITHIN GROUP (ORDER BY nullif(last_user_msg_chars, 0)) AS p75_umsg,
               avg(last_user_msg_entropy) AS mean_umsg_entropy,
               count(*) FILTER (WHERE last_user_msg_entropy IS NOT NULL) AS n_umsg_ent,
               count(*) FILTER (WHERE last_user_msg_hash IS NOT NULL) AS n_umsg_hash,
               count(DISTINCT last_user_msg_hash) AS n_distinct_umsg,
               min(timestamp) AS first_seen,
               max(timestamp) AS last_seen,
               sum(total_tokens) AS total_tokens
        FROM api_logs
        WHERE {scope}
        GROUP BY user_id
        """,
        *args,
    )
    if not base:
        return []

    hour_rows = await conn.fetch(
        f"""
        SELECT user_id, extract(hour FROM timestamp AT TIME ZONE 'UTC')::int AS hour, count(*) AS n
        FROM api_logs WHERE {scope}
        GROUP BY user_id, hour
        """,
        *args,
    )
    hist_by_uid: dict[str, list[int]] = {}
    for row in hour_rows:
        hist = hist_by_uid.setdefault(row["user_id"], [0] * 24)
        hist[row["hour"]] = row["n"]

    gap_rows = await conn.fetch(
        f"""
        WITH gaps AS (
            SELECT user_id,
                   extract(epoch FROM timestamp)
                     - lag(extract(epoch FROM timestamp))
                         OVER (PARTITION BY user_id ORDER BY timestamp) AS gap
            FROM api_logs WHERE {scope}
        )
        SELECT user_id,
               percentile_cont(0.25) WITHIN GROUP (ORDER BY gap) AS gp25,
               percentile_cont(0.5)  WITHIN GROUP (ORDER BY gap) AS gp50,
               percentile_cont(0.75) WITHIN GROUP (ORDER BY gap) AS gp75,
               count(gap) AS n_gap
        FROM gaps WHERE gap > 0
        GROUP BY user_id
        """,
        *args,
    )
    gap_by_uid = {row["user_id"]: row for row in gap_rows}

    ua_rows = await conn.fetch(
        f"""
        SELECT user_id, metadata->>'user_agent' AS ua, count(*) AS n
        FROM api_logs WHERE {scope}
        GROUP BY user_id, ua
        """,
        *args,
    )
    ua_by_uid: dict[str, list[tuple[str | None, int]]] = {}
    for row in ua_rows:
        ua_by_uid.setdefault(row["user_id"], []).append((row["ua"], row["n"]))

    records: list[dict[str, Any]] = []
    for row in base:
        uid = row["user_id"]
        n_req = row["n_req"]
        gap = gap_by_uid.get(uid)
        stats = {
            "n_req": n_req,
            "n_chat": row["n_chat"],
            "n_oneshot": row["n_oneshot"],
            "p90_depth": row["p90_depth"],
            "n_toolrows": row["n_toolrows"],
            "n_toolpos": row["n_toolpos"],
            "n_sz": row["n_sz"],
            "p25_sz": row["p25_sz"],
            "p50_sz": row["p50_sz"],
            "p75_sz": row["p75_sz"],
            "hour_hist": hist_by_uid.get(uid, [0] * 24),
            "gap_p25": gap["gp25"] if gap else None,
            "gap_p50": gap["gp50"] if gap else None,
            "gap_p75": gap["gp75"] if gap else None,
            "n_gap": gap["n_gap"] if gap else 0,
            "user_agents": ua_by_uid.get(uid, []),
            "agent_share": row["n_agent"] / n_req if n_req else 0.0,
            "n_umsg_sz": row["n_umsg_sz"],
            "p25_umsg": row["p25_umsg"],
            "p50_umsg": row["p50_umsg"],
            "p75_umsg": row["p75_umsg"],
            "mean_umsg_entropy": row["mean_umsg_entropy"],
            "n_umsg_ent": row["n_umsg_ent"],
            "n_umsg_hash": row["n_umsg_hash"],
            "n_distinct_umsg": row["n_distinct_umsg"],
        }
        record = {
            "user_id": uid,
            "days": days,
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "total_tokens": int(row["total_tokens"]) if row["total_tokens"] else 0,
            "stats": stats,
        }
        records.append(record)
    return records
