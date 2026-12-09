"""Experiments as stored: the strict format, the widening rules and the resolver's snapshot."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from serving.config import experiments as tm
from serving.config.experiments import (
    EngineTarget,
    EngineVariant,
    Experiment,
    ExperimentCaps,
    ExperimentFilters,
    ExperimentResolver,
    PromptEdit,
    PromptVariant,
    decode_experiment,
    decode_variant,
    encode_experiment,
    id_from_setting_key,
    inactive_reason,
    setting_key,
    validate_for_save,
    widens,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
#: Every API a router target can serve: all but Messages.
ROUTER_SURFACES = ("chat", "completions", "responses")


def _engine(mode: str, model: str, route_id: str | None = None) -> EngineVariant:
    return EngineVariant(EngineTarget(mode=mode, model=model, route_id=route_id))


def _prompt(
    system: PromptEdit | None = None,
    user: PromptEdit | None = None,
    *,
    target: EngineTarget | None = None,
) -> PromptVariant:
    """A prompt variant sending its shadows to ``glm-new``, the base experiment's target."""
    return PromptVariant(
        target or EngineTarget(mode="route", model="glm-4.6", route_id="glm-new"),
        system=system,
        user=user,
    )


#: The change research is most often after: the shadow is asked to be brief.
CONCISE = PromptEdit(at="end", text="Be concise.")


def _experiment(**changes: Any) -> Experiment:
    base = Experiment(
        experiment_id="glm-new-engine",
        name="GLM on the new engine",
        source_model="glm-4.6",
        variant=_engine("route", "glm-4.6", "glm-new"),
        rate=0.05,
        salt="salt-1",
        expires_at=NOW + timedelta(days=7),
        state="running",
        filters=ExperimentFilters(exclude_users=("u-2", "u-1")),
        caps=ExperimentCaps(max_in_flight=4, daily_budget_usd=10, daily_requests=1000),
        created_at=NOW,
        created_by="admin-1",
        updated_at=NOW,
        updated_by="admin-1",
    )
    return dataclasses.replace(base, **changes)


def _payload(experiment: Experiment | None = None) -> dict[str, Any]:
    return json.loads(encode_experiment(experiment or _experiment()))


# -- the format ---------------------------------------------------------------


def test_an_experiment_survives_its_storage_format():
    experiment = _experiment(notes="why", store_text=True, allow_shared_capacity=True)
    assert decode_experiment(encode_experiment(experiment)) == experiment
    # Lists are kept sorted and without repeats, so equal experiments encode alike.
    assert experiment.filters.exclude_users == ("u-1", "u-2")
    assert encode_experiment(experiment) == encode_experiment(
        decode_experiment(encode_experiment(experiment))
    )


def test_the_setting_key_holds_the_experiment_id():
    assert setting_key("a-b") == "experiment:a-b"
    assert id_from_setting_key("experiment:a-b") == "a-b"
    assert id_from_setting_key("experiment:") is None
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
        pytest.param(lambda p: p["variant"]["target"].update(mode="shadow"), id="unknown mode"),
        pytest.param(lambda p: p["variant"].update(kind="request"), id="unknown kind"),
        # An engine row carries no change to the prompt, and is not read as one.
        pytest.param(lambda p: p["variant"].update(kind="prompt"), id="prompt without edits"),
        pytest.param(
            lambda p: p["variant"].update(system=None, user=None), id="engine with edit keys"
        ),
        pytest.param(lambda p: p["variant"].pop("kind"), id="variant without a kind"),
        pytest.param(lambda p: p["variant"].update(extra=1), id="unknown variant key"),
        pytest.param(lambda p: p["variant"]["target"].pop("model"), id="target without a model"),
        pytest.param(lambda p: p.update(variant="engine"), id="variant as text"),
        pytest.param(lambda p: p["filters"].update(surfaces=["embeddings"]), id="unknown surface"),
        pytest.param(lambda p: p["filters"].update(surfaces=[]), id="no surface"),
        pytest.param(lambda p: p.update(experiment_id="Has Spaces"), id="bad experiment id"),
        pytest.param(lambda p: p.update(experiment_id="settings"), id="reserved experiment id"),
        pytest.param(lambda p: p.update(salt="no spaces allowed"), id="bad salt"),
        pytest.param(lambda p: p.update(name=""), id="empty name"),
    ],
)
def test_a_row_that_is_not_exactly_an_experiment_is_refused(mutate):
    payload = _payload()
    mutate(payload)
    with pytest.raises(ValueError):
        decode_experiment(json.dumps(payload))


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_numbers_json_allows_but_an_experiment_cannot_hold_are_refused(token):
    raw = encode_experiment(_experiment()).replace('"rate": 0.05', f'"rate": {token}')
    with pytest.raises(ValueError):
        decode_experiment(raw)


@pytest.mark.parametrize("raw", ["not json", "[]", "null", b"{}"])
def test_a_row_that_is_not_an_object_is_refused(raw):
    with pytest.raises(ValueError):
        decode_experiment(raw)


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
        decode_experiment(json.dumps(payload))
    with pytest.raises(ValueError, match=f"{field} is out of range"):
        _experiment(**{field: datetime.fromisoformat(moment)})


def test_a_stored_version_leaves_room_for_the_next_write():
    last = _experiment(version=tm.MAX_VERSION - 1)
    assert decode_experiment(encode_experiment(last)) == last
    # The stop or save of that row can still be written...
    written = dataclasses.replace(last, state="stopped", version=last.version + 1)
    # ...but a row at the highest version never runs: nothing could follow it.
    with pytest.raises(ValueError, match="version must be between"):
        decode_experiment(encode_experiment(written))


def test_results_begin_when_the_experiment_was_created_unless_that_lies_ahead():
    assert _experiment().results_since(NOW) == NOW
    assert _experiment(created_at=None).results_since(NOW) == tm.RESULTS_EPOCH
    # A creation time still to come (a restored or hand-edited row) would hide
    # every result, and the spend the daily caps count, until then.
    ahead = _experiment(created_at=NOW + timedelta(days=365))
    assert ahead.results_since(NOW) == tm.RESULTS_EPOCH


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (EngineTarget(mode="route", model="glm-4.6"), "needs the route_id"),
        (EngineTarget(mode="router", model="glm-4.6"), "another model"),
    ],
)
def test_a_target_must_differ_from_the_primary(target, message):
    with pytest.raises(ValueError, match=message):
        _experiment(
            variant=EngineVariant(target), filters=ExperimentFilters(surfaces=ROUTER_SURFACES)
        )


def test_a_router_target_serves_every_api_but_messages():
    router = _engine("router", "glm-admin")
    assert router.surfaces() == ROUTER_SURFACES
    assert _engine("route", "glm-4.7").surfaces() == tm.SURFACES
    # The Messages execution picks its own route and calls no router, so a
    # router target taking its requests would never be the one to answer them.
    with pytest.raises(ValueError, match="cannot take requests from: messages"):
        _experiment(variant=router)
    with pytest.raises(ValueError, match="cannot take requests from: messages"):
        _experiment(variant=router, filters=ExperimentFilters(surfaces=("messages",)))
    allowed = _experiment(variant=router, filters=ExperimentFilters(surfaces=ROUTER_SURFACES))
    assert allowed.filters.surfaces == ROUTER_SURFACES
    # A stored row saying otherwise, written by hand or by a newer release, is refused.
    payload = _payload(allowed)
    payload["filters"]["surfaces"] = list(tm.SURFACES)
    with pytest.raises(ValueError, match="cannot take requests from: messages"):
        decode_experiment(json.dumps(payload))


def test_a_router_target_takes_no_route():
    with pytest.raises(ValueError, match="no route_id"):
        EngineTarget(mode="router", model="glm-admin", route_id="x")


def test_another_model_may_leave_the_route_to_a_weighted_pick():
    experiment = _experiment(variant=_engine("route", "glm-4.7"))
    assert experiment.variant.target.route_id is None


def test_a_role_cannot_be_both_included_and_excluded():
    with pytest.raises(ValueError, match="both included and excluded"):
        ExperimentFilters(include_roles=("free",), exclude_roles=("free",))


def test_each_variant_kind_reads_its_own_stored_form():
    assert dict(tm.VARIANT_KINDS) == {"engine": EngineVariant, "prompt": PromptVariant}
    variant = _engine("router", "glm-admin")
    assert variant.encode() == {
        "kind": "engine",
        "target": {"mode": "router", "model": "glm-admin", "route_id": None},
    }
    assert decode_variant(variant.encode()) == variant
    prompt = _prompt(CONCISE)
    assert prompt.encode() == {
        "kind": "prompt",
        "target": {"mode": "route", "model": "glm-4.6", "route_id": "glm-new"},
        "system": {"at": "end", "text": "Be concise."},
        "user": None,
    }
    assert decode_variant(prompt.encode()) == prompt
    # A kind this process does not know is refused, so a row written by a newer
    # release never runs here with only part of its meaning.
    with pytest.raises(ValueError, match=r"variant\.kind must be one of engine, prompt"):
        decode_variant({"kind": "request", "target": {}})
    with pytest.raises(ValueError, match="variant must be one of the kinds"):
        _experiment(variant=EngineTarget(mode="route", model="glm-4.7"))


def test_a_prompt_experiment_survives_its_storage_format():
    experiment = _experiment(
        variant=_prompt(PromptEdit(at="start", text="Réponds en français.\n"), CONCISE)
    )
    assert decode_experiment(encode_experiment(experiment)) == experiment
    payload = _payload(experiment)
    # Kept exactly as written: no trimming, the newline and the accents too.
    assert payload["variant"]["system"]["text"] == "Réponds en français.\n"
    assert payload["variant"]["user"] == {"at": "end", "text": "Be concise."}


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda v: v.pop("user"), id="missing edit key"),
        pytest.param(lambda v: v.update(extra=1), id="unknown variant key"),
        pytest.param(lambda v: v.update(system=None), id="no edit at all"),
        pytest.param(lambda v: v["system"].update(at="middle"), id="unknown place"),
        pytest.param(lambda v: v["system"].pop("at"), id="edit without a place"),
        pytest.param(lambda v: v["system"].update(mode="replace"), id="unknown edit key"),
        pytest.param(lambda v: v["system"].update(text=""), id="empty text"),
        pytest.param(lambda v: v["system"].update(text=" \n\t"), id="only whitespace"),
        pytest.param(lambda v: v["system"].update(text="x" * 2001), id="text too long"),
        pytest.param(lambda v: v["system"].update(text=7), id="text as number"),
        pytest.param(lambda v: v.update(system="Be concise."), id="edit as text"),
    ],
)
def test_a_prompt_row_that_is_not_exactly_a_prompt_variant_is_refused(mutate):
    payload = _payload(_experiment(variant=_prompt(CONCISE)))
    mutate(payload["variant"])
    with pytest.raises(ValueError):
        decode_experiment(json.dumps(payload))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({}, "adds text to the system prompt"),
        ({"system": PromptEdit(at="end", text="  ")}, r"variant\.system\.text must not be only"),
        ({"user": PromptEdit(at="after", text="x")}, r"variant\.user\.at must be one of start"),
        ({"user": PromptEdit(at="end", text="x" * 2001)}, "at most 2000 characters"),
        ({"user": PromptEdit(at="end", text="")}, r"variant\.user\.text must not be empty"),
        ({"system": "Be concise."}, r"variant\.system must be a PromptEdit"),
    ],
)
def test_a_prompt_variant_adds_some_text_somewhere_known(changes, message):
    with pytest.raises(ValueError, match=message):
        PromptVariant(EngineTarget(mode="route", model="glm-4.6", route_id="glm-new"), **changes)


def test_a_prompt_variant_may_take_its_sources_own_routes():
    # The prompt differs, so the source's own routes, picked by weight, are a
    # comparison and not an A/A test, as they would be for an engine variant.
    own = EngineTarget(mode="route", model="glm-4.6")
    experiment = _experiment(variant=PromptVariant(own, user=CONCISE))
    assert experiment.variant.target.route_id is None
    with pytest.raises(ValueError, match="needs the route_id"):
        _experiment(variant=EngineVariant(own))
    # The source's router would serve the shadow as the user's request was served.
    with pytest.raises(ValueError, match="another model"):
        _experiment(
            variant=PromptVariant(EngineTarget(mode="router", model="glm-4.6"), user=CONCISE),
            filters=ExperimentFilters(surfaces=ROUTER_SURFACES),
        )


def test_a_prompt_variants_router_target_serves_every_api_but_messages():
    router = _prompt(CONCISE, target=EngineTarget(mode="router", model="glm-admin"))
    assert router.surfaces() == ROUTER_SURFACES
    assert _prompt(CONCISE).surfaces() == tm.SURFACES
    with pytest.raises(ValueError, match="cannot take requests from: messages"):
        _experiment(variant=router)
    allowed = _experiment(variant=router, filters=ExperimentFilters(surfaces=ROUTER_SURFACES))
    assert allowed.variant == router


def test_the_surfaces_are_kept_sorted_and_must_name_one_known_api():
    assert ExperimentFilters().surfaces == ("chat", "completions", "messages", "responses")
    assert ExperimentFilters().surfaces == tm.SURFACES
    assert ExperimentFilters(surfaces=("responses", "chat", "chat")).surfaces == (
        "chat",
        "responses",
    )
    with pytest.raises(ValueError, match="unknown surfaces: embeddings"):
        ExperimentFilters(surfaces=("chat", "embeddings"))
    with pytest.raises(ValueError, match="at least one surface"):
        ExperimentFilters(surfaces=())


def test_a_shared_capacity_experiment_runs_at_most_two_copies():
    assert _experiment(caps=ExperimentCaps(max_in_flight=8)).effective_max_in_flight == 8
    shared = _experiment(caps=ExperimentCaps(max_in_flight=8), allow_shared_capacity=True)
    assert shared.effective_max_in_flight == 2
    one = _experiment(caps=ExperimentCaps(max_in_flight=1), allow_shared_capacity=True)
    assert one.effective_max_in_flight == 1


# -- saving and running -------------------------------------------------------


def test_a_running_experiment_must_end_within_thirty_days():
    validate_for_save(_experiment(expires_at=NOW + timedelta(days=30)), now=NOW)
    with pytest.raises(ValueError, match="at most 30 days"):
        validate_for_save(_experiment(expires_at=NOW + timedelta(days=31)), now=NOW)
    with pytest.raises(ValueError, match="in the future"):
        validate_for_save(_experiment(expires_at=NOW), now=NOW)
    # A stopped experiment copies nothing: its end may be anything.
    validate_for_save(_experiment(state="stopped", expires_at=NOW - timedelta(days=90)), now=NOW)


def test_why_an_experiment_copies_nothing():
    assert inactive_reason(_experiment(), NOW) is None
    assert inactive_reason(_experiment(state="stopped"), NOW) == "stopped"
    assert inactive_reason(_experiment(expires_at=NOW), NOW) == "expired"


WIDER = [
    ("variant", {"variant": _engine("route", "glm-4.6", "glm-other")}),
    (
        "variant",
        {
            "variant": _engine("router", "glm-admin"),
            # Fewer APIs is narrower: only the variant widens.
            "filters": ExperimentFilters(exclude_users=("u-1", "u-2"), surfaces=ROUTER_SURFACES),
        },
    ),
    # The same target, its shadows asked something else.
    ("variant", {"variant": _prompt(CONCISE)}),
    ("source", {"source_model": "glm-4.5"}),
    ("sampling", {"sample_by": "request"}),
    ("sampling", {"salt": "salt-2"}),
    ("rate", {"rate": 0.5}),
    ("filters", {"filters": ExperimentFilters()}),
    ("filters", {"filters": ExperimentFilters(exclude_users=("u-1",))}),
    ("caps", {"caps": ExperimentCaps(max_in_flight=5, daily_budget_usd=10, daily_requests=1000)}),
    ("caps", {"caps": ExperimentCaps(max_in_flight=4, daily_budget_usd=None, daily_requests=1000)}),
    ("caps", {"caps": ExperimentCaps(max_in_flight=4, daily_budget_usd=10, daily_requests=None)}),
    ("caps", {"caps": ExperimentCaps(daily_budget_usd=10, daily_requests=1000, timeout_s=600)}),
    ("expiry", {"expires_at": NOW + timedelta(days=8)}),
    ("priority", {"priority": "faithful"}),
    ("text", {"store_text": True}),
    ("shared_capacity", {"allow_shared_capacity": True}),
]


@pytest.mark.parametrize(("reason", "changes"), WIDER)
def test_a_wider_save_says_how(reason, changes):
    assert widens(_experiment(), _experiment(**changes), now=NOW) == (reason,)


NARROWER = [
    {"rate": 0.01},
    {"filters": ExperimentFilters(exclude_users=("u-1", "u-2", "u-3"))},
    {"filters": ExperimentFilters(exclude_users=("u-1", "u-2"), research_consent_only=True)},
    {"caps": ExperimentCaps(max_in_flight=2, daily_budget_usd=5, daily_requests=10)},
    {"expires_at": NOW + timedelta(days=1)},
    {"name": "renamed", "notes": "more notes"},
    {"state": "stopped"},
    {"state": "stopped", "store_text": True, "rate": 1.0},
]


@pytest.mark.parametrize("changes", NARROWER)
def test_a_narrower_save_needs_no_confirmation(changes):
    assert widens(_experiment(), _experiment(**changes), now=NOW) == ()


def test_a_new_instruction_is_a_wider_variant():
    old = _experiment(variant=_prompt(CONCISE))
    for variant in (
        _prompt(PromptEdit(at="end", text="Be very concise.")),
        _prompt(PromptEdit(at="start", text="Be concise.")),
        _prompt(user=CONCISE),
        _prompt(CONCISE, CONCISE),
    ):
        assert widens(old, _experiment(variant=variant), now=NOW) == ("variant",)
    assert widens(old, _experiment(variant=_prompt(CONCISE)), now=NOW) == ()


def test_starting_an_experiment_is_wider():
    assert widens(None, _experiment(), now=NOW) == ("start",)
    assert widens(_experiment(state="stopped"), _experiment(), now=NOW) == ("start",)
    expired = _experiment(expires_at=NOW - timedelta(minutes=1))
    assert widens(expired, _experiment(), now=NOW) == ("start",)
    assert widens(None, _experiment(state="stopped"), now=NOW) == ()


@pytest.mark.parametrize(
    ("old", "new", "wider"),
    [
        (ExperimentFilters(include_roles=("free",)), ExperimentFilters(), True),
        (
            ExperimentFilters(include_roles=("free",)),
            ExperimentFilters(include_roles=("free", "pro")),
            True,
        ),
        (
            ExperimentFilters(include_roles=("free", "pro")),
            ExperimentFilters(include_roles=("free",)),
            False,
        ),
        (ExperimentFilters(), ExperimentFilters(include_roles=("free",)), False),
        (ExperimentFilters(exclude_roles=("admin",)), ExperimentFilters(), True),
        (ExperimentFilters(exclude_projects=("p",)), ExperimentFilters(), True),
        (ExperimentFilters(exclude_organizations=("o",)), ExperimentFilters(), True),
        (ExperimentFilters(stream="stream"), ExperimentFilters(stream="any"), True),
        (ExperimentFilters(stream="stream"), ExperimentFilters(stream="non_stream"), True),
        (ExperimentFilters(stream="any"), ExperimentFilters(stream="stream"), False),
        (ExperimentFilters(source="interactive"), ExperimentFilters(source="any"), True),
        (ExperimentFilters(source="any"), ExperimentFilters(source="batch"), False),
        (ExperimentFilters(max_prompt_chars=100), ExperimentFilters(max_prompt_chars=200), True),
        (ExperimentFilters(max_prompt_chars=100), ExperimentFilters(), True),
        (ExperimentFilters(), ExperimentFilters(max_prompt_chars=100), False),
        (ExperimentFilters(surfaces=("chat",)), ExperimentFilters(), True),
        (
            ExperimentFilters(surfaces=("chat",)),
            ExperimentFilters(surfaces=("responses",)),
            True,
        ),
        (ExperimentFilters(), ExperimentFilters(surfaces=("chat", "responses")), False),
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


def _row(experiment: Experiment, key: str | None = None) -> dict[str, Any]:
    return {
        "key": key or setting_key(experiment.experiment_id),
        "value": encode_experiment(experiment),
        "updated_at": NOW,
        "updated_by": "admin-1",
    }


async def test_the_resolver_offers_the_running_experiments_of_a_model_by_id():
    rows = [
        _row(_experiment(experiment_id="b-experiment")),
        _row(_experiment(experiment_id="a-experiment")),
        _row(_experiment(experiment_id="stopped", state="stopped")),
        _row(_experiment(experiment_id="expired", expires_at=NOW - timedelta(minutes=1))),
        _row(
            _experiment(experiment_id="other", source_model="qwen", variant=_engine("route", "glm"))
        ),
        {"key": "model_offload_route:glm-4.6", "value": "{}"},
    ]
    resolver = ExperimentResolver(_Store(rows), clock=_Clock())

    assert await resolver.load_all() is True

    assert [t.experiment_id for t in resolver.experiments_for_model("glm-4.6", now=NOW)] == [
        "a-experiment",
        "b-experiment",
    ]
    assert [t.experiment_id for t in resolver.experiments_for_model("qwen", now=NOW)] == ["other"]
    assert resolver.experiments_for_model("unknown", now=NOW) == ()
    assert set(resolver.list_records()) == {
        "a-experiment",
        "b-experiment",
        "stopped",
        "expired",
        "other",
    }
    assert resolver.get_record("a-experiment").updated_by == "admin-1"
    assert await resolver.load_all() is False


async def test_an_unreadable_row_never_runs_and_says_why(caplog):
    newer = _payload(_experiment(experiment_id="newer"))
    newer["v"] = 2
    rows = [
        {"key": setting_key("newer"), "value": json.dumps(newer)},
        _row(_experiment(experiment_id="moved"), key=setting_key("elsewhere")),
        _row(_experiment(experiment_id="fine")),
    ]
    resolver = ExperimentResolver(_Store(rows), clock=_Clock())

    await resolver.load_all()
    await resolver.load_all()

    invalid = resolver.invalid_records()
    assert set(invalid) == {"newer", "elsewhere"}
    assert "schema version 2" in invalid["newer"]
    assert "holds experiment 'moved'" in invalid["elsewhere"]
    assert [t.experiment_id for t in resolver.experiments_for_model("glm-4.6", now=NOW)] == ["fine"]
    # Logged once, not on every reload.
    assert sum("newer is unreadable" in r.getMessage() for r in caplog.records) == 1


async def test_a_stale_snapshot_offers_nothing():
    clock = _Clock()
    store = _Store([_row(_experiment())])
    resolver = ExperimentResolver(store, clock=clock)
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()

    await resolver.load_all()
    assert resolver.ready()
    clock.now += tm.STALE_AFTER_SECONDS + 1
    assert not resolver.ready()
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()

    store.error = RuntimeError("database down")
    with pytest.raises(RuntimeError):
        await resolver.load_all()
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()

    store.error = None
    await resolver.load_all()
    assert len(resolver.experiments_for_model("glm-4.6", now=NOW)) == 1


async def test_a_reload_cannot_bring_back_an_experiment_stopped_while_it_read():
    store = _Store([_row(_experiment())])
    resolver = ExperimentResolver(store, clock=_Clock())
    await resolver.load_all()

    store.gate = asyncio.Event()
    reload = asyncio.create_task(resolver.load_all())
    await asyncio.sleep(0)
    stopped = _experiment(state="stopped", version=2)
    resolver.set_experiment(stopped)
    store.gate.set()

    assert await reload is False
    assert resolver.get_record("glm-new-engine").experiment == stopped
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()


async def test_a_cleared_experiment_is_gone_at_once():
    resolver = ExperimentResolver(_Store([_row(_experiment())]), clock=_Clock())
    await resolver.load_all()

    resolver.clear_experiment("glm-new-engine")

    assert resolver.get_record("glm-new-engine") is None
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()


async def test_a_write_that_finishes_late_never_undoes_a_newer_one():
    resolver = ExperimentResolver(_Store([]), clock=_Clock())
    await resolver.load_all()
    saved, stopped = _experiment(version=2), _experiment(state="stopped", version=3)

    # The stop committed after the save, but its reply came back first.
    resolver.set_experiment(stopped)
    resolver.set_experiment(saved)

    assert resolver.get_record("glm-new-engine").experiment == stopped
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()


async def test_a_save_that_lost_to_a_delete_does_not_bring_the_experiment_back():
    resolver = ExperimentResolver(_Store([_row(_experiment())]), clock=_Clock())
    await resolver.load_all()

    token = resolver.write_token()  # the save begins
    resolver.clear_experiment("glm-new-engine")  # a delete lands while it waits
    resolver.set_experiment(_experiment(version=2), token=token)

    assert resolver.get_record("glm-new-engine") is None
    assert resolver.experiments_for_model("glm-4.6", now=NOW) == ()

    # A save that began after the delete is published.
    resolver.set_experiment(_experiment(version=1), token=resolver.write_token())
    assert resolver.get_record("glm-new-engine").experiment == _experiment(version=1)


async def test_an_experiment_created_again_replaces_the_old_one_whatever_its_version():
    old = _experiment(version=5)
    resolver = ExperimentResolver(_Store([_row(old)]), clock=_Clock())
    await resolver.load_all()

    # Deleted and created again by another process: a lower version, but
    # another creation, so the versions do not compare.
    again = _experiment(version=1, state="stopped", created_at=NOW + timedelta(hours=1))
    resolver.set_experiment(again)

    assert resolver.get_record("glm-new-engine").experiment == again


async def test_the_stored_ids_include_unreadable_rows_and_fail_soft():
    store = _Store([_row(_experiment()), {"key": setting_key("broken"), "value": "{"}])
    resolver = ExperimentResolver(store, clock=_Clock())

    assert await resolver.stored_experiment_ids() == {"glm-new-engine", "broken"}
    store.error = RuntimeError("database down")
    assert await resolver.stored_experiment_ids() is None
