"""Fixed-arrival request benchmark. Run on Linux with a private disposable PG15.

Example: uv run python -m benchmark.throughput.run --output reports --block /sys/block/vda/stat --cpus 2,4,6,8,10,12,14
CPU order: gateway, mock pair, generator pair, PostgreSQL pair. Use distinct physical cores.
"""

import argparse
import asyncio
import json
import math
import os
import secrets
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

import asyncpg

from benchmark.common import harness as base


def distribution(values):
    """Nearest rank in milliseconds from integer microseconds."""
    ordered = sorted(values)
    return {
        "n": len(ordered),
        **{
            k: round(ordered[math.ceil(q * len(ordered)) - 1] / 1000, 4) if ordered else None
            for k, q in [("p50", 0.5), ("p95", 0.95), ("p99", 0.99), ("p999", 0.999), ("max", 1)]
        },
    }


def load_stats(rows, mock, seconds, deadline):
    """Summarize dispatch, completion and latency for one scheduled cohort."""
    sent = [r for r in rows if r["Sent"]]
    ok = [r for r in sent if r["Result"] == "ok"]
    window = seconds * 1000000
    timings = mock["timings_us"]
    return {
        "scheduled_rps": len(rows) / seconds,
        "sent_rps": sum(r["Sent"] <= window for r in sent) / seconds,
        "complete_rps": sum(r["End"] <= window for r in ok) / seconds,
        "cohort_rps": len(ok) / seconds,
        "goodput": sum(r["End"] - r["Plan"] <= deadline * 1000 for r in ok) / seconds,
        "scheduled": len(rows),
        "sent": len(sent),
        "ok": len(ok),
        "dropped": sum(r["Result"] == "dropped" for r in rows),
        "outcomes": Counter(f"{r['Status']}/{r['Result']}" for r in rows),
        "peak": max(r["Active"] for r in rows),
        "late_writes": sum(r["Sent"] > window for r in sent),
        "scheduler_ms": distribution(r["Dispatch"] - r["Plan"] for r in rows if r["Dispatch"]),
        "client_queue_ms": distribution(r["Sent"] - r["Dispatch"] for r in sent),
        "e2e_ms": distribution(r["End"] - r["Plan"] for r in ok),
        "all_sent_ms": distribution(r["End"] - r["Plan"] for r in sent),
        "added_ms": distribution(
            r["End"] - r["Sent"] - timings[r["ID"]] for r in ok if r["ID"] in timings
        ),
        "tail_ms": max(0, max(r["End"] for r in rows) - window) / 1000,
        "mock": {k: v for k, v in mock.items() if k != "timings_us"},
    }


def docker(*args):
    """Run the Docker CLI and return its output."""
    return subprocess.check_output(["docker", *args], text=True).strip()


@contextmanager
def private_db(args):
    """No reuse, even on error. Only stop the container ID returned by our own run."""
    base.BENCH_DB_PASSWORD = secrets.token_hex(24)
    os.environ["POSTGRES_PASSWORD"] = base.BENCH_DB_PASSWORD
    cid = docker(
        "run",
        "--rm",
        "-d",
        "--cpuset-cpus",
        args.pg_cpu,
        "-e",
        "POSTGRES_PASSWORD",
        "-p",
        "127.0.0.1::5432",
        *([] if args.disk else ["--tmpfs", "/var/lib/postgresql/data:rw,size=4g"]),
        "postgres:15",
        "-c",
        "shared_preload_libraries=pg_stat_statements",
        "-c",
        "track_io_timing=on",
        "-c",
        "shared_buffers=512MB",
    )
    try:
        if args.disk:
            # Docker volumes often live on a different device from the checkout.
            root = docker("info", "--format", "{{.DockerRootDir}}")
            device = subprocess.check_output(
                ["findmnt", "-no", "SOURCE", "-T", root], text=True
            ).strip()
            stat = Path("/sys/class/block") / Path(device).name / "stat"
            if stat.is_file():
                args.block = stat
        args.sampled_device = args.block.parent.name
        base.BENCH_DB_PORT = int(docker("port", cid, "5432/tcp").rsplit(":", 1)[1])
        for _ in range(100):
            if (
                subprocess.run(
                    ["docker", "exec", cid, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres"]
                ).returncode
                == 0
            ):
                break
            time.sleep(0.2)
        else:
            raise TimeoutError("private postgres")
        name = base.default_bench_db_name()
        base._migrate_db(name)
        yield name
    finally:
        docker("stop", "-t", "8", cid)


async def connect(name):
    """Connect to the private benchmark database."""
    return await asyncpg.connect(
        user=base.BENCH_DB_USER,
        password=base.BENCH_DB_PASSWORD,
        host=base.BENCH_DB_HOST,
        port=base.BENCH_DB_PORT,
        database=name,
    )


async def inspect_auth(name, db):
    """Run the actual store lookup; export only plan structure, never predicates or args."""
    from serving.storage.postgres_operational import PostgresOperationalStore
    from tests.fixtures.postgres import FENCE_SECRET

    events = []

    async def init(conn):
        conn.add_query_logger(events.append)

    async with asyncpg.create_pool(
        host=base.BENCH_DB_HOST,
        port=base.BENCH_DB_PORT,
        user=base.BENCH_DB_USER,
        password=base.BENCH_DB_PASSWORD,
        database=name,
        min_size=1,
        max_size=1,
        init=init,
    ) as pool:
        store = PostgresOperationalStore(pool, fence_secret=FENCE_SECRET)
        await store.get_auth_context_with_spend(
            await db.fetchval("SELECT key_hash FROM api_keys ORDER BY id LIMIT 1")
        )
        await asyncio.sleep(0)
    lookup = next(e for e in events if "FROM api_keys k" in e.query)
    plan = json.loads(
        await db.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + lookup.query, *lookup.args)
    )[0]

    def trim(node):
        return {
            k: node[k]
            for k in (
                "Node Type",
                "Relation Name",
                "Index Name",
                "Actual Rows",
                "Actual Loops",
                "Shared Hit Blocks",
                "Shared Read Blocks",
                "Actual Total Time",
            )
            if k in node
        } | {"children": [trim(c) for c in node.get("Plans", [])]}

    return {
        "plan": trim(plan["Plan"]),
        "planning_ms": plan["Planning Time"],
        "execution_ms": plan["Execution Time"],
        "log_indexes": await db.fetchval(
            "SELECT count(*) FROM pg_indexes WHERE tablename='api_logs'"
        ),
    }


async def snapshot(mon, name):
    """Read PostgreSQL counters at a trial boundary."""
    stats = dict(
        await mon.fetchrow(
            """SELECT xact_commit,xact_rollback,tup_inserted,tup_updated,tup_deleted,
          blks_hit,blks_read,deadlocks,blk_read_time,blk_write_time,
          pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'0/0')::bigint AS wal
          FROM pg_stat_database WHERE datname=$1""",
            name,
        )
    )
    sql = await mon.fetch(
        """SELECT queryid,query,calls,total_exec_time,rows,wal_bytes::bigint AS wal
        FROM pg_stat_statements WHERE dbid=(SELECT oid FROM pg_database WHERE datname=$1)""",
        name,
    )
    return stats, {r["queryid"]: r for r in sql}


def _disk_sample(block):
    return list(map(int, block.read_text().split())), time.monotonic()


def db_stats(before, after, seconds):
    """Calculate database and disk deltas for a trial."""
    a, b, x = before
    c, d, y = after
    delta = {k: c[k] - v for k, v in a.items()}
    delta["hit_ratio"] = delta["blks_hit"] / max(1, delta["blks_hit"] + delta["blks_read"])
    queries = []
    for key, row in d.items():
        diff = {
            k: row[k] - b.get(key, {}).get(k, 0)
            for k in ("calls", "total_exec_time", "rows", "wal")
        }
        if diff["calls"] > 0:
            # Never export raw statements (including SET values and comments).
            words = " ".join(row["query"].lower().split())
            label = next(
                (
                    t
                    for t in (
                        "from api_keys k",
                        "insert into api_logs",
                        "insert into user_daily_cost",
                        "update api_keys",
                        "insert into spend_reservations",
                        "delete from spend_reservations",
                        "spend_settlements",
                        "spend_settlement_members",
                        "pg_advisory_xact",
                        "spend_reservations",
                        "reset all",
                        "pg_advisory_unlock_all",
                        "unlisten",
                        "close all",
                        "set local",
                        "begin",
                        "commit",
                        "rollback",
                    )
                    if t in words
                ),
                "other",
            )
            queries.append(dict(label=label, id=str(key), **diff))
    io = {}
    for i, op in ((0, "read"), (4, "write")):
        count = y[i] - x[i]
        io[op] = {
            "iops": count / seconds,
            "bytes_s": (y[i + 2] - x[i + 2]) * 512 / seconds,
            "await_ms": (y[i + 3] - x[i + 3]) / count if count else None,
        }
    return dict(**delta, host_disk=io, sql=sorted(queries, key=lambda q: -q["total_exec_time"]))


async def counters(db):
    """Read per-owner request and cost totals for reconciliation."""
    return {
        (r[0], r[1]): (int(r[2]), int(r[3]))
        for r in await db.fetch("""
        SELECT 'user', user_id, sum(requests), sum(cost_usd)*1000000 FROM user_daily_cost GROUP BY 2
        UNION ALL SELECT 'key',key_id::text,sum(requests),sum(cost_usd)*1000000 FROM api_key_daily_cost GROUP BY 2
        UNION ALL SELECT 'scope', scope_id||left(period,2),sum(requests),sum(cost_usd)*1000000 FROM spend_counters GROUP BY 2""")
    }


def _estimated_usage(uid, args, chars):
    # Reconstruct the Go driver's exact ASCII payload and the mock's relayed
    # prefix. Never derive the expected price from the observed database charge.
    from serving.utils.tokens import (
        INLINE_ESTIMATE_MAX_CHARS,
        estimate_prompt_tokens_bounded,
        estimate_texts_tokens_bounded,
    )

    tag = f"[bench_id:{uid}]"
    content = tag + ("bench text " * (args.size // 11 + 1))[: args.size - len(tag)]
    prompt = estimate_prompt_tokens_bounded([{"role": "user", "content": content}])
    frames = "".join(f"[{i:06d}]" for i in range(args.frames))
    output = estimate_texts_tokens_bounded([frames[:chars]], max_chars=INLINE_ESTIMATE_MAX_CHARS)
    return prompt, output


def reconcile(rows, logs, samples, owners, before, after, args, *, upstream=None):
    """Audit settlement independently of whether the client received the reply."""
    expected = Counter()
    amounts = Counter()
    issues = Counter()
    upstream = upstream or {}
    busy = set(samples.get("busy", ()))
    persisted = defaultdict(list)
    lag = []
    for log in logs:
        uid = log["client"]
        if uid in persisted:
            issues["duplicate"] += 1
        persisted[uid].append(log)

    for r in rows:
        uid = r["ID"]
        matches = persisted.pop(uid, ())
        owner, key, project = owners[r["Account"]]
        success = r["Result"] == "ok"
        interrupted = r["Result"] in {"timeout", "read", "transport"}
        cancellation = samples.get("cancelled", {}).get(uid)
        observed = samples["charges"].get(uid, [])
        status = r["Status"]
        usage = None
        estimated = False
        if success:
            if cancellation:
                issues["unexpected_cancellation"] += 1
            usage = (16, max(1, args.frames))
        elif cancellation and (interrupted or status in (499, 504)):
            if not interrupted and status != cancellation["status"]:
                issues["status"] += 1
            status = cancellation["status"]
            estimated = cancellation["estimated"]
            if estimated:
                chars = cancellation["chars"]
                if chars > args.frames * 8 or chars % 8:
                    issues["invalid_prefix"] += 1
                if not cancellation["usage"]:
                    issues["missing_usage"] += 1
                usage = _estimated_usage(uid, args, chars)
            elif cancellation["usage"]:
                # The mock already reported its final usage before the client left.
                usage = (16, max(1, args.frames))
                if uid not in upstream:
                    issues["missing_upstream"] += 1
            elif uid in upstream:
                issues["missing_usage"] += 1
        elif interrupted:
            # No client status is authoritative here, even a 200 from SSE headers.
            # A later successful completion still needs the full mock charge.
            status = matches[0]["status_code"] if matches else None
            if status == 200 or (status is None and uid in upstream):
                usage = (16, max(1, args.frames))
                if uid not in upstream:
                    issues["missing_upstream"] += 1
            elif status in (499, 504):
                issues["missing_cancellation"] += 1

        amount = sum(usage) if usage else 0
        for log in matches:
            if log["user_id"] != owner or log["kid"] != str(key):
                issues["identity"] += 1
            if log["status_code"] != status:
                issues["status"] += 1
            if usage:
                if (
                    log["amount"] != amount
                    or (log["prompt_tokens"], log["completion_tokens"]) != usage
                    or bool(log.get("estimated")) != estimated
                ):
                    issues["usage_or_cost"] += 1
            elif log["amount"]:
                issues["error_cost"] += 1
            if success:
                if log["has_content"] != args.store_full_content:
                    issues["content_mode"] += 1
                if log["request_id"] in samples["writes"]:
                    lag.append(samples["writes"][log["request_id"]] - r["Finish"])
        if not matches and args.request_probe != "no-log":
            if usage or cancellation or observed:
                issues["missing"] += 1
            elif r["Status"] >= 500 and not (
                r["Status"] == 503 and uid in busy and uid not in upstream
            ):
                issues["unlogged_5xx"] += 1

        if usage:
            for scope in (
                ("user", owner),
                ("key", str(key)),
                ("scope", project + "d:"),
                ("scope", project + "m:"),
            ):
                expected[scope] += 1
                amounts[scope] += amount
        if args.request_probe != "light" and observed != ([[key, amount]] if usage else []):
            issues["charge"] += 1
    if persisted:
        issues["unexpected"] += len(persisted)
    for k in before.keys() | after.keys() | expected.keys():
        n, c = after.get(k, (0, 0))
        n0, c0 = before.get(k, (0, 0))
        if (n - n0, c - c0) != (expected[k], amounts[k]):
            issues[k[0] + "_counter"] += 1

    def total(snapshot):
        return sum(c for (kind, _), (n, c) in snapshot.items() if kind == "user")

    return {
        "issues": issues,
        "rows": len(logs),
        "expected_micro_usd": sum(amounts.values()) // 4,
        "charged_micro_usd": total(after) - total(before),
        "client_end_to_commit_ack_ms": distribution(lag),
    }


async def get(url, method="GET"):
    """Call a local benchmark endpoint without blocking the event loop."""
    return await asyncio.to_thread(base._http_json, url, method=method, timeout=30)


async def trial(args, engine, mock, rate, seconds, prefix, gw=None, db=None, mon=None, owners=None):
    """Run one fixed-rate trial and save its report."""
    report = {"target": rate, "seconds": seconds, "prefix": prefix}
    if gw:
        prior = await counters(db)
        last_id = await db.fetchval("SELECT coalesce(max(id), 0) FROM api_logs")
        probe = gw + "/__bench__/"
        await get(probe + "reset", "POST")
        if (await get(probe + "begin", "POST"))["mode"] != args.mode:
            raise RuntimeError("accounting mode mismatch")
        before = await snapshot(mon, args.db)
        rss = base._RssPoller(args.pid)
        rss.start()
    await get(mock + "/__mock__/drain")
    cmd = [
        "taskset",
        "-c",
        args.load_cpu,
        str(engine),
        "requests",
        "--url",
        gw or mock,
        "--model",
        base.BENCH_MODEL_ID if gw else base.BENCH_UPSTREAM_MODEL,
        "--prefix",
        prefix,
        "--rate",
        str(rate),
        "--seconds",
        str(seconds),
        "--size",
        str(args.size),
        "--frames",
        str(args.frames),
        "--limit",
        str(args.limit),
    ]
    if gw:
        cmd.extend(["--keys", str(args.keys)])
    if gw:
        disk_start, start = _disk_sample(args.block)
    pg = []
    analytics = []
    with tempfile.TemporaryFile() as output:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=output)
        try:
            if gw:
                while proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), 0.5)
                    except TimeoutError:
                        pg.append(
                            dict(
                                await mon.fetchrow(
                                    """SELECT count(*) connections,
                           count(*) FILTER (WHERE state='active') active,
                           count(*) FILTER (WHERE wait_event_type='Lock') locks,
                           count(*) FILTER (WHERE wait_event='advisory') advisory,
                           count(*) FILTER (WHERE wait_event='transactionid') row_locks
                           FROM pg_stat_activity WHERE datname=$1""",
                                    args.db,
                                )
                            )
                        )
                        if len(pg) % 2 == 0:
                            await get(probe + "progress")
                            if args.analytics:
                                t = time.monotonic()
                                await db.fetch("""SELECT provider, sum(cost_usd) FROM api_logs
                                    WHERE timestamp>=now()-interval '1 hour' GROUP BY provider""")
                                analytics.append((time.monotonic() - t) * 1e6)
            if await proc.wait():
                raise RuntimeError("load failed")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if gw:
            until = time.monotonic() + 45
            while True:
                progress = await get(probe + "progress")
                if (
                    progress["logs"]["finished"]
                    and not progress["reserved"]
                    and all(ledger["finished"] for ledger in progress["ledgers"])
                ):
                    break
                if time.monotonic() > until:
                    raise TimeoutError("writes did not drain")
                await asyncio.sleep(0.05)
            disk_end, stop = _disk_sample(args.block)
            elapsed = stop - start
            report.update(
                analytics_ms=distribution(analytics),
                drain_s=max(0, elapsed - seconds),
                disk_sample_s=elapsed,
                pg_samples=pg,
                rss=rss.stop(),
                gateway=await get(probe + "telemetry"),
                final=progress,
            )
            await asyncio.sleep(1.1)  # PG15 cumulative stats flush, outside the load window
            after = await snapshot(mon, args.db)
            report["db"] = db_stats((*before, disk_start), (*after, disk_end), elapsed)
            samples = await get(probe + "samples")
            report.update(
                timeline=samples["timeline"],
                timings_ms={k: distribution(v) for k, v in samples["us"].items()},
            )
        output.seek(0)
        rows = json.load(output)
    drained = await get(mock + "/__mock__/drain")
    report["load"] = load_stats(rows, drained, seconds, args.slo_ms)
    if gw:
        logs = await db.fetch(
            """SELECT request_id,user_id,metadata->>'api_key_id' kid,
             coalesce(metadata->>'client_request_id',metadata->>'user_agent') client,
             status_code, (cost_usd*1000000)::bigint amount,prompt_tokens,completion_tokens,
             coalesce((metadata->>'usage_estimated')::boolean,false) AS estimated,
             prompt IS NOT NULL has_content FROM api_logs
             WHERE id > $2 AND coalesce(metadata->>'client_request_id',metadata->>'user_agent') LIKE $1""",
            prefix + "-%",
            last_id,
        )
        report["audit"] = reconcile(
            rows,
            logs,
            samples,
            owners,
            prior,
            await counters(db),
            args,
            upstream=drained["timings_us"],
        )
        report["reservations"] = await db.fetchval("SELECT count(*) FROM spend_reservations")
        report["relations"] = [
            dict(r)
            for r in await db.fetch("""SELECT relname,n_live_tup,n_dead_tup,
            autovacuum_count,autoanalyze_count,pg_table_size(relid) heap_bytes,pg_indexes_size(relid) index_bytes
            FROM pg_stat_user_tables WHERE relname IN ('api_logs','user_daily_cost','api_key_daily_cost','spend_counters','spend_reservations')""")
        ]
        report["rates"] = {
            k: report["db"][k] / seconds
            for k in ("xact_commit", "tup_inserted", "tup_updated", "wal")
        }
        points = [p for p in samples["timeline"] if p["elapsed_ms"] <= seconds * 1000]
        report["rates"].update(
            enqueue=progress["scheduled"] / seconds if args.request_probe != "light" else None,
            persisted=len(logs) / seconds,
            queue_growth=(points[-1]["logs"]["queued"] * 1000 / points[-1]["elapsed_ms"])
            if points
            else None,
        )
        report["rates"]["persisted_in_window"] = (
            points[-1]["persisted"] * 1000 / points[-1]["elapsed_ms"]
            if points and args.request_probe != "light"
            else None
        )
        report["db"]["wal_per_success"] = (
            report["db"]["wal"] / report["load"]["ok"] if report["load"]["ok"] else None
        )
        report["accounted"] = (
            not report["audit"]["issues"]
            and not report["reservations"]
            and all(x["confirmed"] and x["finished"] for x in progress["ledgers"])
            and not report["gateway"]["log_queue"]["failed_window"]
            and not report["gateway"]["log_queue"]["dropped_window"]
        )
        report["complete"] = (
            report["accounted"]
            and args.request_probe != "no-log"
            and report["load"]["ok"] == report["load"]["scheduled"]
            and report["load"]["ok"] == report["audit"]["rows"]
            and report["load"]["added_ms"]["n"] == report["load"]["ok"]
        )
    (args.output / f"{prefix}.json").write_text(json.dumps(report, indent=1))
    print(
        prefix,
        report["load"]["outcomes"],
        report["load"]["e2e_ms"],
        report.get("audit", ""),
        flush=True,
    )
    return report


async def run(args, tmp):
    """Measure the direct baseline and gateway trials with isolated resources."""
    engine = base.compile_go_engine(tmp)
    mock_proc, mock = base._start_mock(engine, tmp, args)
    try:
        # Set affinity on all Go threads (the runtime creates them at startup).
        subprocess.run(
            ["taskset", "-apc", args.mock_cpu, str(mock_proc.pid)],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        rate = max(args.direct_rate, math.ceil(max(args.rates) * 1.25))
        await trial(args, engine, mock, rate, min(args.warm, args.direct_seconds), "preheat")
        direct = await trial(
            args, engine, mock, rate, min(args.seconds, args.direct_seconds), "direct"
        )
        load = direct["load"]
        if (
            load["ok"] != load["scheduled"]
            or load["sent_rps"] < rate * 0.995
            or load["scheduler_ms"]["p99"] > 5
        ):
            raise RuntimeError("insufficient direct headroom")
        if args.cases:
            await _gateway_trials(args, tmp, engine, mock, faults=True)
        await _gateway_trials(args, tmp, engine, mock, faults=False)
    finally:
        base._terminate(mock_proc)


async def _gateway_trials(args, tmp, engine, mock, *, faults):
    # A separate disposable database keeps the fault-only timeout, model
    # catalog, quota edits and request history out of the measured workload.
    with private_db(args) as name:
        args.db = name
        args.keys = tmp / "synthetic"
        api, jwt = secrets.token_hex(32), secrets.token_hex(32)
        await base._seed_db(
            db_name=name,
            mock_url=mock,
            num_accounts=args.accounts,
            api_key_secret=api,
            jwt_secret=jwt,
            keys_path=args.keys,
            price_per_million="1",
            fault_models=faults,
            stream_usage=bool(args.frames),
            single_project=args.single_project,
        )
        db, mon = await connect(name), await connect("postgres")
        try:
            await mon.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
            await db.execute("UPDATE spend_accounting SET mode=$1 WHERE id", args.mode)
            settings = dict(
                await db.fetch(
                    "SELECT name,setting FROM pg_settings WHERE name=ANY($1)",
                    [
                        "fsync",
                        "full_page_writes",
                        "synchronous_commit",
                        "server_version",
                        "shared_buffers",
                        "max_connections",
                    ],
                )
            )
            if any(
                settings[k] != "on" for k in ("fsync", "full_page_writes", "synchronous_commit")
            ):
                raise RuntimeError("durability disabled")
            owners = await db.fetch("SELECT user_id,id,project_id FROM api_keys ORDER BY id")
            if len(owners) != args.accounts:
                raise RuntimeError("seed mismatch")
            if args.prefill and not faults:
                await db.execute(
                    """INSERT INTO api_logs (request_id,model_id,provider,user_id,status_code,cost_usd,prompt_tokens,completion_tokens)
                    SELECT 'synthetic-'||i,'bench-chat','mock','user-'||(i%1000),200,0.000017,16,1
                    FROM generate_series(1,$1::int) i""",
                    args.prefill,
                )
                await db.execute("ANALYZE api_logs")
            gw_proc, gw, runtime = base._start_gateway(tmp, name, api, jwt, args)
            try:
                args.pid = gw_proc.pid
                subprocess.run(
                    ["taskset", "-apc", args.gateway_cpu, str(args.pid)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                if faults:
                    from benchmark.throughput.cases import exercise

                    cases = await exercise(
                        db,
                        gw,
                        mock,
                        args.keys.read_text().splitlines(),
                        list(owners),
                        gw_proc,
                        get,
                        counters,
                    )
                    (args.output / "cases.json").write_text(json.dumps(cases, indent=1))
                    return
                (args.output / "config.json").write_text(
                    json.dumps(
                        dict(
                            settings=settings,
                            runtime=runtime,
                            **{
                                k: v
                                for k, v in vars(args).items()
                                if k not in {"keys", "output", "pid", "db", "block"}
                            },
                        ),
                        indent=1,
                    )
                )
                for i, rate in enumerate(args.rates):
                    for phase, sec in [("warm", args.warm), ("run", args.seconds)]:
                        await trial(
                            args, engine, mock, rate, sec, f"{phase}{i}", gw, db, mon, owners
                        )
                (args.output / "auth-plan.json").write_text(
                    json.dumps(await inspect_auth(name, db), indent=1)
                )
            finally:
                base._terminate(gw_proc)
        finally:
            await db.close()
            await mon.close()


def main():
    """Validate the workload and CPU placement before starting any services."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--rates",
        type=lambda x: list(map(int, x.split(","))),
        default="10,25,50,100,200,500,1000,2000",
    )
    p.add_argument("--cpus", required=True)
    p.add_argument("--block", type=Path, required=True, help="host device /sys/block/.../stat")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--mode", choices=["local", "shared"], default="local")
    p.add_argument("--request-probe", choices=["detail", "light", "no-log"], default="detail")
    p.add_argument("--disk", action="store_true")
    p.add_argument("--prefill", type=int, choices=[0, 1000000, 10000000], default=0)
    p.add_argument(
        "--analytics", action="store_true", help="run a provider spend aggregation once per second"
    )
    p.add_argument("--single-project", action="store_true")
    p.add_argument(
        "--cases",
        action="store_true",
        help="exercise synthetic failures, graceful stop and restart",
    )
    p.add_argument("--direct-rate", type=int, default=2500)
    p.add_argument("--direct-seconds", type=int, default=60)
    p.add_argument("--store-full-content", action="store_true")
    for name, value in [
        ("size", 1024),
        ("warm", 15),
        ("seconds", 60),
        ("accounts", 1024),
        ("request-pool", 4),
        ("limit", 1024),
        ("slo-ms", 250),
        ("frames", 0),
    ]:
        p.add_argument("--" + name, type=int, default=value)
    args = p.parse_args()
    if args.prefill == 10000000 and not args.disk:
        p.error("10M rows require disk mode")
    if args.cases and (args.accounts < 24 or args.single_project or args.request_probe != "detail"):
        p.error("--cases requires >=24 independent accounts with detailed tracing")
    cores = args.cpus.split(",")
    if (
        min(args.direct_seconds, args.direct_rate, args.limit, args.slo_ms) < 1
        or args.request_pool < 2
    ):
        p.error("numeric bounds must be positive, pool must fit two connections")
    if not args.block.is_file():
        p.error("pass a readable block device stat file")
    if (
        len(set(cores)) != 7
        or len(cores) != 7
        or min(args.warm, args.seconds, args.accounts, *args.rates) < 1
    ):
        p.error("use seven distinct cores and positive durations, rates and account count")
    physical = {
        Path(f"/sys/devices/system/cpu/cpu{int(c)}/topology/thread_siblings_list").read_text()
        for c in cores
    }
    if len(physical) != 7:
        p.error("CPUs must not share SMT siblings")
    args.gateway_cpu = cores[0]
    args.mock_cpu, args.load_cpu, args.pg_cpu = [",".join(cores[i : i + 2]) for i in (1, 3, 5)]
    args.loop, args.http, args.disable_gc = "uvloop", "httptools", False
    args.ttft_ms, args.frame_interval_ms = 10, 0
    args.output.mkdir(parents=True)
    base.raise_nofile_limit()
    os.environ["GOMAXPROCS"] = "2"
    os.environ["NO_PROXY"] = "127.0.0.1"
    with tempfile.TemporaryDirectory() as path:
        asyncio.run(run(args, Path(path)))


if __name__ == "__main__":
    main()
