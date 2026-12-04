"""Mirror tests as stored: the strict format, the widening rules and the resolver's snapshot."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from serving.config import traffic_mirrors as tm
from serving.config.traffic_mirrors import (
    MirrorCaps,
    MirrorFilters,
    MirrorTarget,
    TrafficMirrorResolver,
    TrafficMirrorTest,
    decode_test,
    encode_test,
    id_from_setting_key,
    inactive_reason,
    setting_key,
    validate_for_save,
    widens,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def _test(**changes: Any) -> TrafficMirrorTest:
    base = TrafficMirrorTest(
        test_id="glm-new-engine",
        name="GLM on the new engine",
        source_model="glm-4.6",
        target=MirrorTarget(mode="route", model="glm-4.6", route_id="glm-new"),
        rate=0.05,
        salt="salt-1",
        expires_at=NOW + timedelta(days=7),
        state="running",
        filters=MirrorFilters(exclude_users=("u-2", "u-1")),
        caps=MirrorCaps(max_in_flight=4, daily_budget_usd=10, daily_requests=1000),
        created_at=NOW,
        created_by="admin-1",
        updated_at=NOW,
        updated_by="admin-1",
    )
    return dataclasses.replace(base, **changes)


def _payload(test: TrafficMirrorTest | None = None) -> dict[str, Any]:
    return json.loads(encode_test(test or _test()))


# -- the format ---------------------------------------------------------------


def test_a_test_survives_its_storage_format():
    test = _test(notes="why", store_text=True, allow_shared_capacity=True)
    assert decode_test(encode_test(test)) == test
    # Lists are kept sorted and without repeats, so equal tests encode alike.
    assert test.filters.exclude_users == ("u-1", "u-2")
    assert encode_test(test) == encode_test(decode_test(encode_test(test)))


def test_the_setting_key_holds_the_test_id():
    assert setting_key("a-b") == "traffic_mirror:a-b"
    assert id_from_setting_key("traffic_mirror:a-b") == "a-b"
    assert id_from_setting_key("traffic_mirror:") is None
    assert id_from_setting_key("model_offload_route:x") is None


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda p: p.update(extra=1), id="unknown key"),
        pytest.param(lambda p: p.pop("salt"), id="missing key"),
        pytest.param(lambda p: p["caps"].update(burst=2), id="unknown nested key"),
        pytest.param(lambda p: p["filters"].pop("stream"), id="missing nested key"),
        pytest.param(lambda p: p.update(v=2), id="newer schema"),
        pytest.param(lambda p: p.update(v=True), id="schema as bool"),
        pytest.param(lambda p: p.update(rate=True), id="rate as bool"),
        pytest.param(lambda p: p.update(rate="0.5"), id="rate as text"),
        pytest.param(lambda p: p.update(rate=0), id="zero rate"),
        pytest.param(lambda p: p.update(rate=1.5), id="rate above one"),
        pytest.param(lambda p: p.update(version=True), id="version as bool"),
        pytest.param(lambda p: p["caps"].update(max_in_flight=True), id="cap as bool"),
        pytest.param(lambda p: p["caps"].update(max_in_flight=0), id="cap below range"),
        pytest.param(lambda p: p["caps"].update(timeout_s=10_000), id="timeout above range"),
        pytest.param(lambda p: p.update(expires_at="2026-12-10T12:00:00"), id="naive time"),
        pytest.param(lambda p: p.update(expires_at="next week"), id="unreadable time"),
        pytest.param(lambda p: p.update(state="paused"), id="unknown state"),
        pytest.param(lambda p: p.update(store_text=1), id="flag as number"),
        pytest.param(lambda p: p["filters"].update(include_roles=["root"]), id="unknown role"),
        pytest.param(lambda p: p["filters"].update(exclude_users="u-1"), id="list as text"),
        pytest.param(lambda p: p["filters"].update(exclude_users=[""]), id="empty id"),
        pytest.param(
            lambda p: p["filters"].update(exclude_users=[f"u{i}" for i in range(501)]),
            id="list too long",
        ),
        pytest.param(lambda p: p["target"].update(mode="mirror"), id="unknown mode"),
        pytest.param(lambda p: p.update(test_id="Has Spaces"), id="bad test id"),
        pytest.param(lambda p: p.update(test_id="settings"), id="reserved test id"),
        pytest.param(lambda p: p.update(salt="no spaces allowed"), id="bad salt"),
        pytest.param(lambda p: p.update(name=""), id="empty name"),
    ],
)
def test_a_row_that_is_not_exactly_a_test_is_refused(mutate):
    payload = _payload()
    mutate(payload)
    with pytest.raises(ValueError):
        decode_test(json.dumps(payload))


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_numbers_json_allows_but_a_test_cannot_hold_are_refused(token):
    raw = encode_test(_test()).replace('"rate": 0.05', f'"rate": {token}')
    with pytest.raises(ValueError):
        decode_test(raw)


@pytest.mark.parametrize("raw", ["not json", "[]", "null", b"{}"])
def test_a_row_that_is_not_an_object_is_refused(raw):
    with pytest.raises(ValueError):
        decode_test(raw)


@pytest.mark.parametrize(
    ("field", "moment"),
    [
        # Each is a valid ISO date and time, but has no UTC equivalent: encoding
        # it would raise, so a save or stop of the row could never be written.
        ("expires_at", "9999-12-31T23:00:00-05:00"),
        ("created_at", "0001-01-01T00:00:00+05:00"),
        ("updated_at", "9999-12-31T23:59:59-00:01"),
    ],
)
def test_a_moment_without_a_utc_equivalent_is_refused(field, moment):
    payload = _payload()
    payload[field] = moment
    with pytest.raises(ValueError, match=f"{field} is out of range"):
        decode_test(json.dumps(payload))
    with pytest.raises(ValueError, match=f"{field} is out of range"):
        _test(**{field: datetime.fromisoformat(moment)})


def test_a_stored_version_leaves_room_for_the_next_write():
    last = _test(version=tm.MAX_VERSION - 1)
    assert decode_test(encode_test(last)) == last
    # The stop or save of that row can still be written...
    written = dataclasses.replace(last, state="stopped", version=last.version + 1)
    # ...but a row at the highest version never runs: nothing could follow it.
    with pytest.raises(ValueError, match="version must be between"):
        decode_test(encode_test(written))


def test_results_begin_when_the_test_was_created_unless_that_lies_ahead():
    assert _test().results_since(NOW) == NOW
    assert _test(created_at=None).results_since(NOW) == tm.RESULTS_EPOCH
    # A creation time still to come (a restored or hand-edited row) would hide
    # every result, and the spend the daily caps count, until then.
    ahead = _test(created_at=NOW + timedelta(days=365))
    assert ahead.results_since(NOW) == tm.RESULTS_EPOCH


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (MirrorTarget(mode="route", model="glm-4.6"), "needs the route_id"),
        (MirrorTarget(mode="router", model="glm-4.6"), "another model"),
    ],
)
def test_a_target_must_differ_from_the_primary(target, message):
    with pytest.raises(ValueError, match=message):
        _test(target=target)


def test_a_router_target_takes_no_route():
    with pytest.raises(ValueError, match="no route_id"):
        MirrorTarget(mode="router", model="glm-admin", route_id="x")


def test_another_model_may_leave_the_route_to_a_weighted_pick():
    assert _test(target=MirrorTarget(mode="route", model="glm-4.7")).target.route_id is None


def test_a_role_cannot_be_both_included_and_excluded():
    with pytest.raises(ValueError, match="both included and excluded"):
        MirrorFilters(include_roles=("free",), exclude_roles=("free",))


def test_a_shared_capacity_test_runs_at_most_two_copies():
    assert _test(caps=MirrorCaps(max_in_flight=8)).effective_max_in_flight == 8
    shared = _test(caps=MirrorCaps(max_in_flight=8), allow_shared_capacity=True)
    assert shared.effective_max_in_flight == 2
    one = _test(caps=MirrorCaps(max_in_flight=1), allow_shared_capacity=True)
    assert one.effective_max_in_flight == 1


# -- saving and running -------------------------------------------------------


def test_a_running_test_must_end_within_thirty_days():
    validate_for_save(_test(expires_at=NOW + timedelta(days=30)), now=NOW)
    with pytest.raises(ValueError, match="at most 30 days"):
        validate_for_save(_test(expires_at=NOW + timedelta(days=31)), now=NOW)
    with pytest.raises(ValueError, match="in the future"):
        validate_for_save(_test(expires_at=NOW), now=NOW)
    # A stopped test copies nothing: its end may be anything.
    validate_for_save(_test(state="stopped", expires_at=NOW - timedelta(days=90)), now=NOW)


def test_why_a_test_copies_nothing():
    assert inactive_reason(_test(), NOW) is None
    assert inactive_reason(_test(state="stopped"), NOW) == "stopped"
    assert inactive_reason(_test(expires_at=NOW), NOW) == "expired"


WIDER = [
    ("target", {"target": MirrorTarget(mode="route", model="glm-4.6", route_id="glm-other")}),
    ("source", {"source_model": "glm-4.5"}),
    ("sampling", {"sample_by": "request"}),
    ("sampling", {"salt": "salt-2"}),
    ("rate", {"rate": 0.5}),
    ("filters", {"filters": MirrorFilters()}),
    ("filters", {"filters": MirrorFilters(exclude_users=("u-1",))}),
    ("caps", {"caps": MirrorCaps(max_in_flight=5, daily_budget_usd=10, daily_requests=1000)}),
    ("caps", {"caps": MirrorCaps(max_in_flight=4, daily_budget_usd=None, daily_requests=1000)}),
    ("caps", {"caps": MirrorCaps(max_in_flight=4, daily_budget_usd=10, daily_requests=None)}),
    ("caps", {"caps": MirrorCaps(daily_budget_usd=10, daily_requests=1000, timeout_s=600)}),
    ("expiry", {"expires_at": NOW + timedelta(days=8)}),
    ("priority", {"priority": "faithful"}),
    ("text", {"store_text": True}),
    ("shared_capacity", {"allow_shared_capacity": True}),
]


@pytest.mark.parametrize(("reason", "changes"), WIDER)
def test_a_wider_save_says_how(reason, changes):
    assert widens(_test(), _test(**changes), now=NOW) == (reason,)


NARROWER = [
    {"rate": 0.01},
    {"filters": MirrorFilters(exclude_users=("u-1", "u-2", "u-3"))},
    {"filters": MirrorFilters(exclude_users=("u-1", "u-2"), research_consent_only=True)},
    {"caps": MirrorCaps(max_in_flight=2, daily_budget_usd=5, daily_requests=10)},
    {"expires_at": NOW + timedelta(days=1)},
    {"name": "renamed", "notes": "more notes"},
    {"state": "stopped"},
    {"state": "stopped", "store_text": True, "rate": 1.0},
]


@pytest.mark.parametrize("changes", NARROWER)
def test_a_narrower_save_needs_no_confirmation(changes):
    assert widens(_test(), _test(**changes), now=NOW) == ()


def test_starting_a_test_is_wider():
    assert widens(None, _test(), now=NOW) == ("start",)
    assert widens(_test(state="stopped"), _test(), now=NOW) == ("start",)
    expired = _test(expires_at=NOW - timedelta(minutes=1))
    assert widens(expired, _test(), now=NOW) == ("start",)
    assert widens(None, _test(state="stopped"), now=NOW) == ()


@pytest.mark.parametrize(
    ("old", "new", "wider"),
    [
        (MirrorFilters(include_roles=("free",)), MirrorFilters(), True),
        (
            MirrorFilters(include_roles=("free",)),
            MirrorFilters(include_roles=("free", "pro")),
            True,
        ),
        (
            MirrorFilters(include_roles=("free", "pro")),
            MirrorFilters(include_roles=("free",)),
            False,
        ),
        (MirrorFilters(), MirrorFilters(include_roles=("free",)), False),
        (MirrorFilters(exclude_roles=("admin",)), MirrorFilters(), True),
        (MirrorFilters(exclude_projects=("p",)), MirrorFilters(), True),
        (MirrorFilters(exclude_organizations=("o",)), MirrorFilters(), True),
        (MirrorFilters(stream="stream"), MirrorFilters(stream="any"), True),
        (MirrorFilters(stream="stream"), MirrorFilters(stream="non_stream"), True),
        (MirrorFilters(stream="any"), MirrorFilters(stream="stream"), False),
        (MirrorFilters(source="interactive"), MirrorFilters(source="any"), True),
        (MirrorFilters(source="any"), MirrorFilters(source="batch"), False),
        (MirrorFilters(max_prompt_chars=100), MirrorFilters(max_prompt_chars=200), True),
        (MirrorFilters(max_prompt_chars=100), MirrorFilters(), True),
        (MirrorFilters(), MirrorFilters(max_prompt_chars=100), False),
    ],
)
def test_filters_widen_when_they_let_more_through(old, new, wider):
    assert tm.filters_widened(old, new) is wider


# -- the resolver -------------------------------------------------------------


class _Store:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.gate: asyncio.Event | None = None
        self.error: Exception | None = None

    async def list_settings(self) -> list[dict[str, Any]]:
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return list(self.rows)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _row(test: TrafficMirrorTest, key: str | None = None) -> dict[str, Any]:
    return {
        "key": key or setting_key(test.test_id),
        "value": encode_test(test),
        "updated_at": NOW,
        "updated_by": "admin-1",
    }


async def test_the_resolver_offers_the_running_tests_of_a_model_by_id():
    rows = [
        _row(_test(test_id="b-test")),
        _row(_test(test_id="a-test")),
        _row(_test(test_id="stopped", state="stopped")),
        _row(_test(test_id="expired", expires_at=NOW - timedelta(minutes=1))),
        _row(_test(test_id="other", source_model="qwen", target=MirrorTarget("route", "glm"))),
        {"key": "model_offload_route:glm-4.6", "value": "{}"},
    ]
    resolver = TrafficMirrorResolver(_Store(rows), clock=_Clock())

    assert await resolver.load_all() is True

    assert [t.test_id for t in resolver.tests_for_model("glm-4.6", now=NOW)] == [
        "a-test",
        "b-test",
    ]
    assert [t.test_id for t in resolver.tests_for_model("qwen", now=NOW)] == ["other"]
    assert resolver.tests_for_model("unknown", now=NOW) == ()
    assert set(resolver.list_records()) == {"a-test", "b-test", "stopped", "expired", "other"}
    assert resolver.get_record("a-test").updated_by == "admin-1"
    assert await resolver.load_all() is False


async def test_an_unreadable_row_never_runs_and_says_why(caplog):
    newer = _payload(_test(test_id="newer"))
    newer["v"] = 2
    rows = [
        {"key": setting_key("newer"), "value": json.dumps(newer)},
        _row(_test(test_id="moved"), key=setting_key("elsewhere")),
        _row(_test(test_id="fine")),
    ]
    resolver = TrafficMirrorResolver(_Store(rows), clock=_Clock())

    await resolver.load_all()
    await resolver.load_all()

    invalid = resolver.invalid_records()
    assert set(invalid) == {"newer", "elsewhere"}
    assert "schema version 2" in invalid["newer"]
    assert "holds test 'moved'" in invalid["elsewhere"]
    assert [t.test_id for t in resolver.tests_for_model("glm-4.6", now=NOW)] == ["fine"]
    # Logged once, not on every reload.
    assert sum("newer is unreadable" in r.getMessage() for r in caplog.records) == 1


async def test_a_stale_snapshot_offers_nothing():
    clock = _Clock()
    store = _Store([_row(_test())])
    resolver = TrafficMirrorResolver(store, clock=clock)
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()

    await resolver.load_all()
    assert resolver.ready()
    clock.now += tm.STALE_AFTER_SECONDS + 1
    assert not resolver.ready()
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()

    store.error = RuntimeError("database down")
    with pytest.raises(RuntimeError):
        await resolver.load_all()
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()

    store.error = None
    await resolver.load_all()
    assert len(resolver.tests_for_model("glm-4.6", now=NOW)) == 1


async def test_a_reload_cannot_bring_back_a_test_stopped_while_it_read():
    store = _Store([_row(_test())])
    resolver = TrafficMirrorResolver(store, clock=_Clock())
    await resolver.load_all()

    store.gate = asyncio.Event()
    reload = asyncio.create_task(resolver.load_all())
    await asyncio.sleep(0)
    stopped = _test(state="stopped", version=2)
    resolver.set_test(stopped)
    store.gate.set()

    assert await reload is False
    assert resolver.get_record("glm-new-engine").test == stopped
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()


async def test_a_cleared_test_is_gone_at_once():
    resolver = TrafficMirrorResolver(_Store([_row(_test())]), clock=_Clock())
    await resolver.load_all()

    resolver.clear_test("glm-new-engine")

    assert resolver.get_record("glm-new-engine") is None
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()


async def test_a_write_that_finishes_late_never_undoes_a_newer_one():
    resolver = TrafficMirrorResolver(_Store([]), clock=_Clock())
    await resolver.load_all()
    saved, stopped = _test(version=2), _test(state="stopped", version=3)

    # The stop committed after the save, but its reply came back first.
    resolver.set_test(stopped)
    resolver.set_test(saved)

    assert resolver.get_record("glm-new-engine").test == stopped
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()


async def test_a_save_that_lost_to_a_delete_does_not_bring_the_test_back():
    resolver = TrafficMirrorResolver(_Store([_row(_test())]), clock=_Clock())
    await resolver.load_all()

    token = resolver.write_token()  # the save begins
    resolver.clear_test("glm-new-engine")  # a delete lands while it waits
    resolver.set_test(_test(version=2), token=token)

    assert resolver.get_record("glm-new-engine") is None
    assert resolver.tests_for_model("glm-4.6", now=NOW) == ()

    # A save that began after the delete is published.
    resolver.set_test(_test(version=1), token=resolver.write_token())
    assert resolver.get_record("glm-new-engine").test == _test(version=1)


async def test_a_test_created_again_replaces_the_old_one_whatever_its_version():
    old = _test(version=5)
    resolver = TrafficMirrorResolver(_Store([_row(old)]), clock=_Clock())
    await resolver.load_all()

    # Deleted and created again by another process: a lower version, but
    # another creation, so the versions do not compare.
    again = _test(version=1, state="stopped", created_at=NOW + timedelta(hours=1))
    resolver.set_test(again)

    assert resolver.get_record("glm-new-engine").test == again


async def test_the_stored_ids_include_unreadable_rows_and_fail_soft():
    store = _Store([_row(_test()), {"key": setting_key("broken"), "value": "{"}])
    resolver = TrafficMirrorResolver(store, clock=_Clock())

    assert await resolver.stored_test_ids() == {"glm-new-engine", "broken"}
    store.error = RuntimeError("database down")
    assert await resolver.stored_test_ids() is None
