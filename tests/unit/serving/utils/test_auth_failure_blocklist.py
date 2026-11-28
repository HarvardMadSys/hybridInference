"""Auto-block a source IP after repeated auth failures.

Covers the in-memory blocklist logic (threshold, counting window, block
expiry, IPv6 /64 bucketing, disable switch), its enforcement at the
API-key auth layer (``_authenticate_by_api_key`` returns 429 for a blocked IP),
and the operator surface over it (``list_active_blocks`` / ``clear_block``).
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from serving.config.settings import Settings, settings
from serving.utils import auth_failure_blocklist as afb
from serving.utils.auth_failure_blocklist import (
    clear_block,
    is_ip_blocked,
    list_active_blocks,
    record_auth_failure,
    reset_auth_failure_block_state,
)


@pytest.fixture(autouse=True)
def _clean_state():
    reset_auth_failure_block_state()
    yield
    reset_auth_failure_block_state()


@pytest.fixture
def clock(monkeypatch):
    """A controllable wall clock for the blocklist module."""
    state = {"t": 1_000_000.0}
    monkeypatch.setattr(afb, "_now", lambda: state["t"])
    return state


@pytest.fixture
def small_limits(monkeypatch):
    """Tiny threshold/window so tests need a handful of calls, not 200."""
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "auth_failure_block_threshold", 3)
    monkeypatch.setattr(settings, "auth_failure_block_window_sec", 100)
    monkeypatch.setattr(settings, "auth_failure_block_duration_sec", 1000)


def test_default_config_encodes_the_spec():
    """Defaults are '200 auth failures in a day → blocked for a day'."""
    fields = Settings.model_fields
    assert fields["auth_failure_block_enabled"].default is True
    assert fields["auth_failure_block_threshold"].default == 200
    assert fields["auth_failure_block_window_sec"].default == 86400
    assert fields["auth_failure_block_duration_sec"].default == 86400
    # No source is exempt unless an operator lists it.
    assert fields["auth_failure_block_exempt_ips"].default == ""


@pytest.mark.asyncio
async def test_blocks_on_the_threshold_failure(small_limits, clock):
    ip = "203.0.113.7"
    # The first threshold-1 failures accrue without blocking.
    assert await record_auth_failure(ip) is False
    assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)

    # The threshold-th failure trips the block; the return marks the transition.
    assert await record_auth_failure(ip) is True
    blocked, retry_after = await is_ip_blocked(ip)
    assert blocked is True
    assert retry_after == settings.auth_failure_block_duration_sec


@pytest.mark.asyncio
async def test_record_signals_the_transition_only_once(small_limits, clock):
    ip = "203.0.113.8"
    results = [await record_auth_failure(ip) for _ in range(6)]
    # Exactly the 3rd call (the threshold) reports True; before and after
    # (already blocked) are all False.
    assert results == [False, False, True, False, False, False]


@pytest.mark.asyncio
async def test_below_threshold_never_blocks(small_limits, clock):
    ip = "203.0.113.9"
    await record_auth_failure(ip)
    await record_auth_failure(ip)
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_ipv6_rotation_within_a_64_shares_one_bucket(small_limits, clock):
    """RFC 4941 rotation inside a delegated /64 cannot dodge the block."""
    prefix = "2001:db8:abcd:1234::"
    await record_auth_failure(prefix + "1")
    await record_auth_failure(prefix + "2")
    assert await record_auth_failure(prefix + "3") is True

    # Any other address in the same /64 is now blocked.
    blocked, _ = await is_ip_blocked(prefix + "dead")
    assert blocked is True

    # A different /64 is a separate bucket — no collateral block.
    assert await is_ip_blocked("2001:db8:abcd:9999::1") == (False, 0)


@pytest.mark.asyncio
async def test_ipv4_addresses_bucket_individually(small_limits, clock):
    for _ in range(3):
        await record_auth_failure("203.0.113.20")
    assert (await is_ip_blocked("203.0.113.20"))[0] is True
    # The neighbouring address is untouched.
    assert await is_ip_blocked("203.0.113.21") == (False, 0)


@pytest.mark.asyncio
async def test_failures_outside_the_window_are_not_counted(small_limits, clock):
    ip = "203.0.113.30"
    await record_auth_failure(ip)
    await record_auth_failure(ip)

    # Age the two prior failures out of the counting window.
    clock["t"] += settings.auth_failure_block_window_sec + 1

    # Fresh failures start from zero, so it takes a full threshold again.
    assert await record_auth_failure(ip) is False
    assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)
    assert await record_auth_failure(ip) is True


@pytest.mark.asyncio
async def test_block_lapses_after_its_duration(small_limits, clock):
    ip = "203.0.113.40"
    for _ in range(3):
        await record_auth_failure(ip)
    assert (await is_ip_blocked(ip))[0] is True

    # One second before expiry: still blocked.
    clock["t"] += settings.auth_failure_block_duration_sec - 1
    assert (await is_ip_blocked(ip))[0] is True

    # Past expiry: cleared lazily on read.
    clock["t"] += 2
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_disabled_is_a_noop(monkeypatch, clock):
    monkeypatch.setattr(settings, "auth_failure_block_enabled", False)
    monkeypatch.setattr(settings, "auth_failure_block_threshold", 1)
    ip = "203.0.113.50"
    # Even at threshold 1, a disabled feature never blocks.
    assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.fixture
def exempt(monkeypatch):
    """Set the exemption list for a test."""

    def _set(value: str) -> None:
        monkeypatch.setattr(settings, "auth_failure_block_exempt_ips", value)

    return _set


@pytest.mark.asyncio
async def test_exempt_ip_never_blocks(small_limits, clock, exempt):
    exempt("203.0.113.60")
    ip = "203.0.113.60"
    # Far past the threshold: failures are not even counted, so no transition.
    for _ in range(10):
        assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_exempt_cidr_covers_the_range_but_nothing_else(small_limits, clock, exempt):
    exempt("203.0.113.0/24")
    for _ in range(5):
        assert await record_auth_failure("203.0.113.61") is False
    assert await is_ip_blocked("203.0.113.61") == (False, 0)

    # A source outside the exempted range still blocks at the threshold.
    outsider = "198.51.100.9"
    await record_auth_failure(outsider)
    await record_auth_failure(outsider)
    assert await record_auth_failure(outsider) is True
    assert (await is_ip_blocked(outsider))[0] is True


@pytest.mark.asyncio
async def test_exemption_overrides_an_existing_block(small_limits, clock, exempt):
    """Adding an exemption unblocks the source on the next read."""
    ip = "203.0.113.62"
    for _ in range(3):
        await record_auth_failure(ip)
    assert (await is_ip_blocked(ip))[0] is True

    exempt(ip)
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_exempt_host_survives_its_blocked_ipv6_bucket(small_limits, clock, exempt):
    """A /128 exemption outranks a block on the surrounding /64 bucket."""
    prefix = "2001:db8:abcd:1234::"
    exempt(prefix + "5")
    # Non-exempt rotation within the /64 blocks the shared bucket...
    await record_auth_failure(prefix + "1")
    await record_auth_failure(prefix + "2")
    assert await record_auth_failure(prefix + "3") is True
    assert (await is_ip_blocked(prefix + "dead"))[0] is True
    # ...but the exempted address inside it stays reachable.
    assert await is_ip_blocked(prefix + "5") == (False, 0)


@pytest.mark.asyncio
async def test_ipv4_mapped_literal_matches_an_ipv4_entry(small_limits, clock, exempt):
    """A dual-stack listener's ::ffff: form is exempt via its embedded IPv4."""
    exempt("203.0.113.70")
    mapped = "::ffff:203.0.113.70"
    for _ in range(5):
        assert await record_auth_failure(mapped) is False
    assert await is_ip_blocked(mapped) == (False, 0)


@pytest.mark.asyncio
async def test_invalid_exempt_entries_are_skipped(small_limits, clock, exempt):
    """A malformed entry is ignored; the valid ones still apply."""
    exempt("not-an-ip, ,203.0.113.80")
    for _ in range(5):
        assert await record_auth_failure("203.0.113.80") is False
    assert await is_ip_blocked("203.0.113.80") == (False, 0)

    # The malformed entry exempts nothing: other sources still block.
    other = "198.51.100.10"
    await record_auth_failure(other)
    await record_auth_failure(other)
    assert await record_auth_failure(other) is True


def _make_request(client_ip: str) -> Request:
    """A minimal ASGI request with a direct socket peer of *client_ip*."""
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": [],
        "client": (client_ip, 40000),
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_authenticate_rejects_a_blocked_ip_with_429(monkeypatch, clock):
    """A blocked source is refused before any key extraction or DB lookup."""
    from serving.servers import auth as auth_mod

    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "auth_failure_block_window_sec", 100)
    monkeypatch.setattr(settings, "auth_failure_block_duration_sec", 1000)

    async def _noop_log_rejection(**_kwargs):
        return None

    monkeypatch.setattr(auth_mod, "log_rejection", _noop_log_rejection)

    ip = "8.8.8.5"
    await record_auth_failure(ip)
    await record_auth_failure(ip)  # second failure trips the block

    request = _make_request(ip)
    with pytest.raises(HTTPException) as excinfo:
        # op_store is a bare sentinel: nothing touches it. The block decision
        # needs no lookup, and the rejection-log enrichment that *would* resolve
        # the caller's identity is inert here — this scope carries no app, so
        # there is no log store to write the enriched row to. Enrichment with
        # the log on is covered in tests/unit/serving/servers/test_auth_rejection_log.py.
        await auth_mod._authenticate_by_api_key(request, None, None, object())

    assert excinfo.value.status_code == 429
    assert excinfo.value.headers["Retry-After"] == str(settings.auth_failure_block_duration_sec)


# --- Operator surface: listing and clearing blocks ---------------------------


@pytest.mark.asyncio
async def test_list_active_blocks_reports_the_blocked_bucket(small_limits, clock):
    """A listing names the bucket, its deadline, and the wait it advertises."""
    assert await list_active_blocks() == []

    ip = "203.0.113.20"
    for _ in range(3):
        await record_auth_failure(ip)

    blocks = await list_active_blocks()
    assert len(blocks) == 1
    assert blocks[0].ip_bucket == ip
    assert blocks[0].blocked_until == clock["t"] + settings.auth_failure_block_duration_sec
    # The same number is_ip_blocked puts in Retry-After.
    assert blocks[0].retry_after_sec == settings.auth_failure_block_duration_sec


@pytest.mark.asyncio
async def test_list_active_blocks_drops_a_lapsed_block(small_limits, clock):
    """Lazy expiry on read: a listing never reports a block no longer enforced."""
    ip = "203.0.113.21"
    for _ in range(3):
        await record_auth_failure(ip)
    assert len(await list_active_blocks()) == 1

    clock["t"] += settings.auth_failure_block_duration_sec + 1
    assert await list_active_blocks() == []
    # And the entry is gone from the underlying map, not merely filtered out.
    assert afb._blocked_until == {}


@pytest.mark.asyncio
async def test_list_active_blocks_orders_by_longest_remaining_wait(small_limits, clock):
    """Longest wait first, so the freshest block heads the list."""
    for _ in range(3):
        await record_auth_failure("203.0.113.30")
    clock["t"] += 10
    for _ in range(3):
        await record_auth_failure("203.0.113.31")

    blocks = await list_active_blocks()
    assert [b.ip_bucket for b in blocks] == ["203.0.113.31", "203.0.113.30"]


@pytest.mark.asyncio
async def test_list_active_blocks_is_empty_when_disabled(small_limits, clock, monkeypatch):
    """Nothing is enforced while the feature is off, so nothing is reported."""
    ip = "203.0.113.22"
    for _ in range(3):
        await record_auth_failure(ip)
    assert len(await list_active_blocks()) == 1

    monkeypatch.setattr(settings, "auth_failure_block_enabled", False)
    assert await list_active_blocks() == []


@pytest.mark.asyncio
async def test_list_active_blocks_shows_a_bucket_holding_an_exempt_host(
    small_limits, clock, exempt
):
    """Exemptions are not applied to the listing.

    The exempt address is let through by ``is_ip_blocked``, but the rest of its
    ``/64`` is still refused -- which is the fact an operator needs to see.
    """
    exempt("2001:db8::5")
    for _ in range(3):
        await record_auth_failure("2001:db8::99")

    assert await is_ip_blocked("2001:db8::5") == (False, 0)
    assert await is_ip_blocked("2001:db8::99") == (True, settings.auth_failure_block_duration_sec)
    assert [b.ip_bucket for b in await list_active_blocks()] == ["2001:db8::/64"]


@pytest.mark.asyncio
async def test_clear_block_lifts_an_active_block(small_limits, clock):
    """Clearing restores the source immediately, ahead of its deadline."""
    ip = "203.0.113.40"
    for _ in range(3):
        await record_auth_failure(ip)
    assert (await is_ip_blocked(ip))[0] is True

    assert await clear_block(ip) is True
    assert await is_ip_blocked(ip) == (False, 0)
    assert await list_active_blocks() == []


@pytest.mark.asyncio
async def test_clear_block_reports_false_when_nothing_was_blocked(small_limits, clock):
    """A no-op clear is a normal answer, not an error."""
    assert await clear_block("203.0.113.41") is False

    # Also false for a block that already lapsed on its own.
    ip = "203.0.113.42"
    for _ in range(3):
        await record_auth_failure(ip)
    clock["t"] += settings.auth_failure_block_duration_sec + 1
    assert await clear_block(ip) is False


@pytest.mark.asyncio
async def test_clear_block_accepts_the_bucket_key_it_reported(small_limits, clock):
    """An operator can paste back the ``/64`` a listing or log record showed."""
    for _ in range(3):
        await record_auth_failure("2001:db8:abcd::7")
    bucket = (await list_active_blocks())[0].ip_bucket
    assert bucket == "2001:db8:abcd::/64"

    assert await clear_block(bucket) is True
    assert await is_ip_blocked("2001:db8:abcd::7") == (False, 0)


@pytest.mark.asyncio
async def test_clear_block_discards_the_counted_history(small_limits, clock):
    """After a clear the bucket starts from zero, not one failure from blocking."""
    ip = "203.0.113.43"
    for _ in range(3):
        await record_auth_failure(ip)
    await clear_block(ip)

    # A single failure would re-block if the spent history had been left behind.
    assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_clear_block_on_a_counting_bucket_resets_it(small_limits, clock):
    """Clearing a bucket that is counting but not yet blocked drops its history."""
    ip = "203.0.113.44"
    await record_auth_failure(ip)
    await record_auth_failure(ip)  # one short of the threshold

    assert await clear_block(ip) is False  # nothing was blocked
    # The two counted failures are gone, so two more still do not block.
    assert await record_auth_failure(ip) is False
    assert await record_auth_failure(ip) is False
    assert await is_ip_blocked(ip) == (False, 0)


@pytest.mark.asyncio
async def test_clear_block_grants_no_immunity(small_limits, clock):
    """A source still failing auth is blocked again on crossing the threshold."""
    ip = "203.0.113.45"
    for _ in range(3):
        await record_auth_failure(ip)
    await clear_block(ip)

    await record_auth_failure(ip)
    await record_auth_failure(ip)
    assert await record_auth_failure(ip) is True
    assert (await is_ip_blocked(ip))[0] is True


@pytest.mark.asyncio
async def test_clear_block_disabled_is_a_noop(small_limits, clock, monkeypatch):
    """With the feature off there is nothing to clear, and state is left alone."""
    ip = "203.0.113.46"
    for _ in range(3):
        await record_auth_failure(ip)

    monkeypatch.setattr(settings, "auth_failure_block_enabled", False)
    assert await clear_block(ip) is False
    # The deadline survives, so re-enabling does not silently drop the block.
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    assert (await is_ip_blocked(ip))[0] is True


@pytest.mark.asyncio
async def test_clearing_restores_access_at_the_auth_layer(monkeypatch, clock):
    """End to end: the 429 stops once the block is cleared.

    This is the case the endpoint exists for -- a caller whose credential was
    repaired but whose bucket is still refused, because the block is consulted
    before the key is read.
    """
    from serving.servers import auth as auth_mod

    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "auth_failure_block_window_sec", 100)
    monkeypatch.setattr(settings, "auth_failure_block_duration_sec", 1000)

    async def _noop_log_rejection(**_kwargs):
        return None

    monkeypatch.setattr(auth_mod, "log_rejection", _noop_log_rejection)

    ip = "8.8.8.9"
    await record_auth_failure(ip)
    await record_auth_failure(ip)

    with pytest.raises(HTTPException) as excinfo:
        await auth_mod._authenticate_by_api_key(_make_request(ip), None, None, object())
    assert excinfo.value.status_code == 429

    assert await clear_block(ip) is True

    # No longer shed at the gate. It now fails for the *real* reason instead --
    # this request presents no key at all -- which is the 401 the caller should
    # have been seeing all along.
    with pytest.raises(HTTPException) as excinfo:
        await auth_mod._authenticate_by_api_key(_make_request(ip), None, None, object())
    assert excinfo.value.status_code == 401


# --- The log line an operator actually reads ---------------------------------


@pytest.mark.asyncio
async def test_block_events_keep_their_bucket_through_log_formatting(small_limits, clock, caplog):
    """``ip_bucket`` must survive the formatters, not just reach the LogRecord.

    Both formatters serialize ``extra=`` fields only when the key is listed in
    ``logging._STRUCTURED_LOG_KEYS``, so an unlisted one is dropped at format
    time and the deployed line is an event name plus a traceback. That is the
    whole content of these records: "a source was blocked" is not actionable
    without *which* source, and the bucket is also what the clear endpoint
    takes back (Codex's finding).

    Asserts the rendered output rather than membership in the tuple, so it
    fails if the serialization path changes and not merely if the key is
    removed.
    """
    import json as _json
    import logging as _logging

    from serving.utils.logging import JsonFormatter, PlainFormatter

    ip = "203.0.113.90"
    with caplog.at_level(_logging.WARNING, logger="serving.utils.auth_failure_blocklist"):
        for _ in range(3):
            await record_auth_failure(ip)
        assert await clear_block(ip) is True

    events = {getattr(r, "event", None): r for r in caplog.records}
    assert {"auth_ip_blocked", "auth_ip_block_cleared"} <= set(events), list(events)

    for name in ("auth_ip_blocked", "auth_ip_block_cleared"):
        record = events[name]
        plain = PlainFormatter().format(record)
        assert ip in plain, (name, plain)
        rendered = _json.loads(JsonFormatter().format(record))
        assert rendered["ip_bucket"] == ip, (name, rendered)

    # The blocking record also carries the numbers that explain *why* it
    # tripped, which is what turns the line into a self-contained answer.
    blocked = _json.loads(JsonFormatter().format(events["auth_ip_blocked"]))
    assert blocked["threshold"] == 3
    assert blocked["window_sec"] == 100
    assert blocked["block_seconds"] == 1000


# --- memory under a spray, and the unresolved breaker's escape hatch -----------------


@pytest.mark.asyncio
async def test_a_spray_from_many_addresses_does_not_grow_memory_forever(
    small_limits, clock, monkeypatch
):
    """Every recorded address is an entry; expired ones leave as failures arrive."""
    for _ in range(3):  # one address goes on to be blocked
        await record_auth_failure("198.51.100.200")
    for i in range(6):
        await record_auth_failure(f"203.0.113.{i}")
    assert len(afb._failures) == 6  # a blocked address keeps no history
    assert "198.51.100.200" in afb._blocked_until

    clock["t"] += 101  # the counting window has closed for all of them
    for i in range(3):  # each failure drops a couple of expired buckets
        await record_auth_failure(f"192.0.2.{i}")

    assert set(afb._failures) == {"192.0.2.0", "192.0.2.1", "192.0.2.2"}
    assert "198.51.100.200" in afb._blocked_until  # a live block is kept

    clock["t"] += 1000  # and is dropped once it lapses
    await record_auth_failure("192.0.2.50")
    assert "198.51.100.200" not in afb._blocked_until


@pytest.mark.asyncio
async def test_an_open_window_keeps_counting(small_limits, clock):
    ip = "203.0.113.90"
    await record_auth_failure(ip)
    clock["t"] += 50
    await record_auth_failure(ip)
    for i in range(10):  # other failures drop what has expired; this has not
        await record_auth_failure(f"192.0.2.{i}")

    assert await record_auth_failure(ip) is True  # the third in its window


@pytest.mark.asyncio
async def test_a_closed_window_starts_counting_again(small_limits, clock):
    """The window opens at a bucket's first failure: older ones stop counting with it."""
    ip = "203.0.113.91"
    await record_auth_failure(ip)
    clock["t"] += 60
    await record_auth_failure(ip)
    clock["t"] += 41  # 101 s after the first failure: that window has closed

    assert await record_auth_failure(ip) is False  # the first of a new window
    assert await record_auth_failure(ip) is False
    assert await record_auth_failure(ip) is True


@pytest.mark.asyncio
async def test_the_tracked_buckets_are_capped(small_limits, clock, monkeypatch):
    """A flood of fresh sources cannot grow the table, nor push out a persistent one."""
    monkeypatch.setattr(afb, "_MAX_TRACKED_BUCKETS", 50)
    persistent = "198.51.100.7"
    assert await record_auth_failure(persistent) is False
    assert await record_auth_failure(persistent) is False
    for i in range(5_000):
        await record_auth_failure(f"2001:db8:{i >> 16:x}:{i & 0xFFFF:x}::1")

    assert len(afb._failures) == 50
    # The bucket counting two failures outlasted 5,000 that counted one.
    assert afb._failures[persistent][1] == 2
    assert await record_auth_failure(persistent) is True


@pytest.mark.asyncio
async def test_a_failure_does_bounded_work_however_many_buckets_expired(small_limits, clock):
    """No pass over the table: each failure drops at most a couple of expired buckets."""
    for i in range(1_000):
        await record_auth_failure(f"2001:db8:0:{i:x}::1")
    clock["t"] += 101

    await record_auth_failure("192.0.2.1")

    assert len(afb._failures) == 1_000 - afb._EXPIRE_PER_CALL + 1


def _unresolved():
    from serving.utils.request_ip import ClientIpInfo

    return ClientIpInfo(
        client_ip="unknown",
        peer_ip="10.0.0.2",
        source="unknown",
        trusted_proxy_headers=False,
        resolved=False,
    )


@pytest.mark.asyncio
async def test_the_unresolved_breaker_can_be_cleared_by_its_listed_name(clock, monkeypatch):
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_window_sec", 60)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_duration_sec", 30)
    await record_auth_failure(_unresolved())
    assert await record_auth_failure(_unresolved()) is True
    [block] = await list_active_blocks()
    assert block.ip_bucket == "unresolved-global"

    assert await clear_block(block.ip_bucket) is True

    assert await is_ip_blocked(_unresolved()) == (False, 0)
    assert len(afb._unresolved_failures) == 0
    # One fresh failure is not enough to trip it again: the history went too.
    assert await record_auth_failure(_unresolved()) is False
    assert await clear_block("unresolved-global") is False  # nothing to lift


@pytest.mark.asyncio
async def test_a_lapsed_unresolved_breaker_is_not_reported_as_lifted(clock, monkeypatch):
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_threshold", 1)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_duration_sec", 30)
    assert await record_auth_failure(_unresolved()) is True

    clock["t"] += 31

    assert await clear_block("unresolved-global") is False


def test_an_address_that_does_not_parse_is_never_exempt(monkeypatch):
    monkeypatch.setattr(settings, "auth_failure_block_exempt_ips", "0.0.0.0/0, ::/0")

    assert afb._is_exempt("203.0.113.5") is True
    assert afb._is_exempt("not-an-address") is False
    assert afb._is_exempt("") is False


@pytest.mark.asyncio
async def test_clearing_the_unresolved_breaker_mid_count_resets_the_count(clock, monkeypatch):
    monkeypatch.setattr(settings, "auth_failure_block_enabled", True)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_threshold", 2)
    monkeypatch.setattr(settings, "unresolved_auth_failure_block_window_sec", 60)
    await record_auth_failure(_unresolved())

    assert await clear_block("unresolved-global") is False  # counting, not blocked

    assert await record_auth_failure(_unresolved()) is False  # starts again from zero
