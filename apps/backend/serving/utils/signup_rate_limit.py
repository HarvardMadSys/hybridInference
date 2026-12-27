"""In-memory sliding-window rate limiter for the signup endpoint.

State is a per-process dict and is intentionally lost on restart: signup
abuse is a rate problem, not an audit problem, so durability is not worth
the cost of disk I/O. With multiple uvicorn workers the effective limit
multiplies by the worker count, which is acceptable.

When client provenance is resolved, rate-limits on the client IP.
When unresolved (e.g., behind a misconfigured proxy), there is no information
to distinguish clients behind the shared proxy. In that case, the canonical
resolver emits the alertable warning and the limiter uses a coarse global
process-local budget rather than collapsing all clients onto one per-client
bucket. Deployments that require trustworthy provenance can set
``SIGNUP_REQUIRE_RESOLVED_CLIENT_IP=1`` to fail closed.

A class signs up from one classroom, often behind one address, which the
per-client limits would stop after a handful of accounts. A sign-up with a
live join code therefore counts against that code and client instead, in
proportion to the uses the code was made with
(:func:`check_and_record_join_code_signup`). Wrong codes have a limit of their
own (:func:`join_code_guesses_exhausted`).
"""

from __future__ import annotations

import asyncio
import time
from collections import deque

from serving.config.settings import settings
from serving.utils.request_ip import ClientIpInfo, normalize_ip_bucket

_HOUR_SECONDS = 3600
_DAY_SECONDS = 86400
_SWEEP_EVERY = 1024

#: Wrong join codes a client may send in an hour, typing mistakes of a whole
#: classroom included.
JOIN_CODE_GUESSES_PER_HOUR = 30

_attempts: dict[str, deque[float]] = {}
_unresolved_attempts: deque[float] = deque()
_lock = asyncio.Lock()
_sweep_counter = 0


def _now() -> float:
    return time.time()


def _sweep_inactive(cutoff: float) -> None:
    for ip in list(_attempts):
        bucket = _attempts[ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            del _attempts[ip]


def _sweep_now_and_then(day_cutoff: float) -> None:
    global _sweep_counter
    _sweep_counter += 1
    if _sweep_counter >= _SWEEP_EVERY:
        _sweep_counter = 0
        _sweep_inactive(day_cutoff)


def _admit(key: str, now: float, per_hour: int, per_day: int) -> str | None:
    """Record an attempt under *key*, or say which window refuses it. Call with the lock held."""
    day_cutoff = now - _DAY_SECONDS
    hour_cutoff = now - _HOUR_SECONDS
    bucket = _attempts.get(key)
    if bucket is not None:
        while bucket and bucket[0] < day_cutoff:
            bucket.popleft()
        if not bucket:
            del _attempts[key]
            bucket = None

    hour_count = sum(1 for t in bucket if t >= hour_cutoff) if bucket else 0
    day_count = len(bucket) if bucket else 0
    # Prefer the longer window when both trip so Retry-After reflects the
    # real wait (telling a 24h-blocked client to retry in 1h is wrong).
    if day_count >= per_day:
        return "day"
    if hour_count >= per_hour:
        return "hour"
    if bucket is None:
        bucket = deque()
        _attempts[key] = bucket
    bucket.append(now)
    return None


def _client_key(client: ClientIpInfo) -> str:
    """The client a join-code bucket is for; every unresolved one shares a bucket."""
    return normalize_ip_bucket(client.client_ip) if client.resolved else "unresolved"


async def check_and_record_join_code_signup(
    client: ClientIpInfo, code_id: str, max_uses: int
) -> tuple[bool, str | None]:
    """:func:`check_and_record_signup` for a sign-up with a live join code.

    Allows twice the code's uses, and ten more, so a full class behind one
    address gets in and may mistype something; the code's uses bound how many
    accounts come of it.
    """
    if not client.resolved and settings.signup_require_resolved_client_ip:
        return False, "unresolved"
    limit = 2 * max_uses + 10
    now = _now()
    async with _lock:
        _sweep_now_and_then(now - _DAY_SECONDS)
        reason = _admit(f"join-code:{code_id}:{_client_key(client)}", now, limit, limit)
    return reason is None, reason


async def join_code_guesses_exhausted(client: ClientIpInfo) -> bool:
    """Whether *client* has sent too many wrong join codes to look up another."""
    cutoff = _now() - _HOUR_SECONDS
    async with _lock:
        bucket = _attempts.get(f"join-code-guess:{_client_key(client)}") or ()
        return sum(1 for t in bucket if t >= cutoff) >= JOIN_CODE_GUESSES_PER_HOUR


async def record_join_code_guess(client: ClientIpInfo) -> None:
    """Count a wrong join code against *client*."""
    now = _now()
    async with _lock:
        _sweep_now_and_then(now - _DAY_SECONDS)
        _attempts.setdefault(f"join-code-guess:{_client_key(client)}", deque()).append(now)


async def check_and_record_signup(
    provenance: str | ClientIpInfo,
) -> tuple[bool, str | None]:
    """Record a signup attempt and return whether it should be allowed.

    Returns (True, None) if the IP is under both the per-hour and per-day
    limits, or (False, "hour"|"day") indicating which window tripped.

    When client provenance is resolved, rate-limits on the client IP.
    When unresolved (e.g., behind a misconfigured proxy), there is no
    information to distinguish clients behind the shared proxy. The warning
    signal is emitted and a coarse global budget limits the traffic without
    pretending the proxy is a client identity. A deployment can fail closed
    instead.
    """
    if isinstance(provenance, str):
        # Phone sign-up passes the resolved address, or "unknown".
        resolved_ip = provenance if provenance != "unknown" else None
    else:
        resolved_ip = provenance.client_ip if provenance.resolved else None

    # When client provenance is unresolved, we cannot distinguish clients
    # behind a shared proxy. The canonical resolver already emitted the
    # per-request alertable signal; let deployments that require trustworthy
    # proxy provenance fail closed for public signup.
    if resolved_ip is None:
        if settings.signup_require_resolved_client_ip:
            return False, "unresolved"
        now = _now()
        hour_cutoff = now - _HOUR_SECONDS
        day_cutoff = now - _DAY_SECONDS
        hour_limit = settings.unresolved_signup_rate_limit_per_hour
        day_limit = settings.unresolved_signup_rate_limit_per_day
        async with _lock:
            while _unresolved_attempts and _unresolved_attempts[0] < day_cutoff:
                _unresolved_attempts.popleft()
            day_count = len(_unresolved_attempts)
            hour_count = sum(1 for t in _unresolved_attempts if t >= hour_cutoff)
            if day_count >= day_limit:
                return False, "unresolved_day"
            if hour_count >= hour_limit:
                return False, "unresolved_hour"
            _unresolved_attempts.append(now)
        return True, None

    ip_key = f"client:{normalize_ip_bucket(resolved_ip)}"
    now = _now()
    per_hour = settings.signup_rate_limit_per_hour
    per_day = settings.signup_rate_limit_per_day

    async with _lock:
        _sweep_now_and_then(now - _DAY_SECONDS)
        reason = _admit(ip_key, now, per_hour, per_day)
    return reason is None, reason


def reset_signup_rate_limit_state() -> None:
    """Wipe all recorded attempts. Test-only helper."""
    global _sweep_counter
    _attempts.clear()
    _unresolved_attempts.clear()
    _sweep_counter = 0
