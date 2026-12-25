"""Limits on failed requests for API keys, for each client address.

``POST /v1/auth/keys`` is public: a one-time code and its PKCE verifier are the
whole credential. A code is 256 random bits and its first exchange spends it,
so guessing one is hopeless; a client that keeps failing is told to wait all
the same. Failed exchanges are counted per client address over an hour, and
past :data:`FAILURES_PER_HOUR` each further one is answered 429 until the
earlier ones age out.

That refuses only an exchange that fails. An application redeems the codes of
all its users from one server, so a valid code is exchanged however many others
failed there, which takes looking every code up by its hash. A successful
exchange is not counted either.

``POST /v1/auth/application-accounts`` counts its wrong secrets apart, and
refuses an address past the limit before it looks at the secret.

A client whose address could not be resolved -- every caller behind a proxy
the gateway is not told to trust -- is not counted at all, as the mail limits
do: one window shared by every such caller would let any one of them stop the
others' exchanges. IPv6 addresses count per /64 (:func:`normalize_ip_bucket`).

State is per process and lost on restart, like the login and sign-on limits;
with several workers the limit multiplies by their number.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import TYPE_CHECKING, Literal

from serving.utils.request_ip import normalize_ip_bucket

if TYPE_CHECKING:
    from serving.utils.request_ip import ClientIpInfo

#: Failed requests one client address may make to each route in an hour.
FAILURES_PER_HOUR = 30

#: The route a failure is counted for: the code exchange or application accounts.
Route = Literal["exchange", "account"]

_HOUR_SECONDS = 3600
_SWEEP_EVERY = 1024

_failures: dict[tuple[Route, str], deque[float]] = {}
_lock = asyncio.Lock()
_calls = 0


def _now() -> float:
    return time.monotonic()


def _key(client: ClientIpInfo, route: Route) -> tuple[Route, str] | None:
    return (route, normalize_ip_bucket(client.client_ip)) if client.resolved else None


def _prune(bucket: deque[float], cutoff: float) -> None:
    while bucket and bucket[0] < cutoff:
        bucket.popleft()


async def exchange_refused(client: ClientIpInfo, route: Route) -> bool:
    """Whether *client* has failed at *route* too often this hour to fail again yet."""
    key = _key(client, route)
    if key is None:
        return False
    async with _lock:
        # Never adds an entry: only a recorded failure sweeps old ones out.
        bucket = _failures.get(key)
        if bucket is None:
            return False
        _prune(bucket, _now() - _HOUR_SECONDS)
        if not bucket:
            del _failures[key]
        return len(bucket) >= FAILURES_PER_HOUR


async def record_exchange_failure(client: ClientIpInfo, route: Route) -> None:
    """Count one failed request to *route* against *client*'s address."""
    global _calls
    key = _key(client, route)
    if key is None:
        return
    now = _now()
    cutoff = now - _HOUR_SECONDS
    async with _lock:
        _calls += 1
        if _calls % _SWEEP_EVERY == 0:
            for stale in [
                k for k, bucket in _failures.items() if not bucket or bucket[-1] < cutoff
            ]:
                del _failures[stale]
        bucket = _failures.setdefault(key, deque())
        _prune(bucket, cutoff)
        bucket.append(now)


def reset_key_exchange_rate_limit_state() -> None:
    """Forget every address's failures (tests)."""
    global _calls
    _failures.clear()
    _calls = 0
