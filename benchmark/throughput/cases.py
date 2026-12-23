"""Short synthetic checks against a dedicated gateway and its own PostgreSQL."""

import asyncio
from collections import Counter

import aiohttp

from serving.utils.tokens import estimate_prompt_tokens_bounded


async def _wait_for_close(get, mock, expected):
    # Both requests must still be in flight when the worker receives SIGTERM.
    for _ in range(100):
        stats = await get(mock + "/__mock__/stats")
        if stats["completed_streams"] or stats["client_disconnects"]:
            return False
        if stats["total_requests"] == expected:
            return True
        await asyncio.sleep(0.01)
    return False


async def exercise(db, gw, mock, keys, owners, process, get, counters):
    """Check cancellation, retries, admission, backpressure and a graceful stop."""
    results = {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:

        async def send(case, index):
            uid = f"fault-{case}-{index}"
            messages = [{"role": "user", "content": f"[bench_id:{uid}] test"}]
            body = {
                "model": "bench-fallback" if case == "fallback" else "bench-chat",
                "messages": messages,
                "max_tokens": 8,
            }
            if case == "clientstream":
                body["stream"] = True
            if case == "retry":
                body["response_format"] = {"type": "json_object"}
            key = "invalid" if case == "invalid" else keys[index]
            try:
                async with client.post(
                    gw + "/v1/chat/completions",
                    json=body,
                    headers={
                        "User-Agent": uid,
                        "X-Request-ID": uid,
                        "Authorization": "Bearer " + key,
                    },
                    timeout=aiohttp.ClientTimeout(total=0.15 if case.startswith("client") else 12),
                ) as res:
                    await res.read()
                    return uid, res.status
            except TimeoutError:
                return uid, 0
            except aiohttp.ClientError:
                return uid, -1

        async def check(case, ids):
            await get(mock + "/__mock__/drain")
            await get(gw + "/__bench__/begin", "POST")
            before = await counters(db)
            tasks = [asyncio.create_task(send(case, i)) for i in ids]
            backlog = None
            if case == "slow":
                # Block only log INSERTs in this database. Record the pressure while held.
                async with db.transaction():
                    await db.execute("LOCK TABLE api_logs IN SHARE MODE")
                    await asyncio.sleep(0.4)
                    backlog = (await get(gw + "/__bench__/progress"))["logs"]
            if case == "close":
                ready = await _wait_for_close(get, mock, len(ids))
                if ready:
                    process.terminate()
            replies = dict(await asyncio.gather(*tasks))
            if case == "close":
                if not ready:
                    process.terminate()
                await asyncio.to_thread(process.wait, timeout=30)
            else:
                await asyncio.sleep(0.6 if case.startswith("client") else 0.1)
                for _ in range(100):
                    state = await get(gw + "/__bench__/progress")
                    if (
                        not state["reserved"]
                        and state["logs"]["finished"]
                        and all(x["finished"] for x in state["ledgers"])
                    ):
                        break
                    await asyncio.sleep(0.05)
            after = await counters(db)
            logs = await db.fetch(
                """SELECT metadata->>'user_agent' uid,status_code,user_id,key_id,
                coalesce((metadata->>'usage_estimated')::boolean,false) AS estimated,
                coalesce((cost_usd*1000000)::bigint,0) amount FROM api_logs
                WHERE metadata->>'user_agent' LIKE $1""",
                f"fault-{case}-%",
            )
            stats = await get(mock + "/__mock__/stats")
            attempts = stats["total_requests"]
            cut = case.startswith("client") and stats["client_disconnects"] == 1
            remaining = await db.fetchval("SELECT count(*) FROM spend_reservations")
            problems = Counter()
            if case == "close" and not ready:
                problems["close_not_in_flight"] += 1
            expected = Counter()
            n_requests = Counter()
            if case == "clientstream" and not cut:
                problems["no_stream_cancel"] += 1
            if case == "timeout" and stats["client_disconnects"] != 1:
                problems["timeout_not_observed"] += 1
            if remaining:
                problems["reservations"] += remaining
            if case != "close" and (
                state["reserved"]
                or not state["logs"]["finished"]
                or any(not x["finished"] or not x["confirmed"] for x in state["ledgers"])
            ):
                problems["drain"] += 1
            if case == "slow" and not backlog["writing"]:
                problems["slow_not_observed"] += 1
            for i in ids:
                uid = f"fault-{case}-{i}"
                http = replies[uid]
                allowed = {
                    "invalid": [401],
                    "quota": [429, 200],
                    "client": [0],
                    "clientstream": [0],
                    "timeout": [500],
                    "down": [500, 502, 503, 504],
                    "hot": [200, 429],
                }.get(case, [200])
                if http == -1:
                    problems["client_error"] += 1
                elif http not in allowed:
                    problems["http"] += 1
                cost = 17 if http == 200 else 0
                if case == "retry":
                    cost = 51
                if case.startswith("client"):
                    cost = 17
                    if stats["completed_streams"] + stats["client_disconnects"] != 1:
                        problems["upstream_outcome"] += 1
                if cut:
                    cost = estimate_prompt_tokens_bounded(
                        [{"role": "user", "content": f"[bench_id:{uid}] test"}]
                    )
                owner, key, project = owners[i]
                if cost:
                    for k in (
                        ("user", owner),
                        ("key", str(key)),
                        ("scope", project + "d:"),
                        ("scope", project + "m:"),
                    ):
                        expected[k] += cost
                        n_requests[k] += 1
                matches = [r for r in logs if r["uid"] == uid]
                if len(matches) != int(http not in (401, 429)):
                    problems["log_count"] += 1
                for row in matches:
                    expected_status = 499 if cut else 200 if case.startswith("client") else http
                    if row["estimated"] != cut:
                        problems["estimate_flag"] += 1
                    if row["amount"] != cost or row["status_code"] != expected_status:
                        problems["log_charge_or_status"] += 1
                    if row["user_id"] != owner or row["key_id"] != key:
                        problems["identity"] += 1
            for k in before.keys() | after.keys() | expected.keys():
                n, c = after.get(k, (0, 0))
                n0, c0 = before.get(k, (0, 0))
                if (n - n0, c - c0) != (n_requests[k], expected[k]):
                    problems[k[0]] += 1
            if case == "quota" and list(replies.values()).count(200) != 1:
                problems["quota"] += 1
            if attempts != {
                "invalid": 0,
                "quota": 1,
                "fallback": 2,
                "retry": 3,
                "hot": list(replies.values()).count(200),
            }.get(case, len(ids)):
                problems["attempts"] += 1
            results[case] = {
                "status": Counter(replies.values()),
                "upstream": attempts,
                "mock": stats,
                "log_status": Counter(row["status_code"] for row in logs),
                "estimated": sum(row["estimated"] for row in logs),
                "logs": len(logs),
                "logged_micro_usd": sum(r["amount"] for r in logs),
                "expected_micro_usd": sum(expected.values()) // 4,
                "user_delta_micro_usd": sum(
                    v[1] - before.get(k, (0, 0))[1] for k, v in after.items() if k[0] == "user"
                ),
                "reservations": remaining,
                "backlog": backlog,
                "issues": problems,
            }

        await check("invalid", [0])
        await check("fallback", [0])
        await check("retry", [0])
        await check("client", [0])
        await check("clientstream", [0])
        await check("slow", list(range(12)))
        for j in range(1, 8):
            keys[j] = keys[0]
            owners[j] = owners[0]
        await check("hot", list(range(8)))
        # Set exactly one minimum reservation of remaining headroom for a fresh key.
        await db.execute("UPDATE api_keys SET budget_daily_usd=0.01 WHERE id=$1", owners[-1][1])
        for j in range(1, 9):
            keys[-j] = keys[-1]
            owners[-j] = owners[-1]
        await check("quota", list(range(len(keys) - 8, len(keys))))
        await check("timeout", [0])
        await check("down", [0])
        await check("close", [0, 1])
    return results
