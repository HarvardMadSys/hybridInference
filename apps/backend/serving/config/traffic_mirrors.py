"""Mirror tests: how each is stored, when a change widens it, and the snapshot routing reads.

A mirror test copies a sampled share of one model's requests to a second
target, throws the copy's answer away, and records both outcomes side by side
(:mod:`serving.storage.traffic_mirror_store`). The user's answer always comes
from the primary route; the copy changes nothing they see, pay or wait for.

Each test is one ``site_settings`` row, ``traffic_mirror:<test_id>``, holding
the JSON :func:`encode_test` writes. :func:`decode_test` reads it strictly: an
unknown key, a missing one, a value of the wrong type or out of range, or
another schema version makes the row unreadable, and an unreadable test never
runs. A process that does not understand a row written by a newer release
therefore mirrors nothing for it, rather than something else.

Each process keeps the tests in a :class:`TrafficMirrorResolver`, warmed at boot,
updated by the admin endpoints after each write, and reloaded every few seconds
so a change made by another process converges. When no reload has succeeded
for :data:`STALE_AFTER_SECONDS`, the resolver offers no test at all: a process
that cannot see a test being stopped must not go on running it.

Three global settings sit beside the tests (:data:`TRAFFIC_MIRROR_SETTINGS_KEYS`):
the kill switch, the in-flight cap per process and how long results are kept.
They are runtime settings, kept off the general Settings page; the Mirrors API
edits them.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import RLock
from typing import TYPE_CHECKING, Any

from serving.config.settings import VALID_ROLES
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

logger = get_logger(__name__)

TRAFFIC_MIRROR_SETTING_PREFIX = "traffic_mirror:"
TRAFFIC_MIRROR_VALUE_TYPE = "json"

#: The global kill switch: no request is copied while it is off.
MIRRORING_ENABLED_KEY = "traffic_mirroring_enabled"
#: Copies one process runs at once, across every test.
MAX_IN_FLIGHT_KEY = "traffic_mirror_max_in_flight"
#: Days a result is kept.
RETENTION_DAYS_KEY = "traffic_mirror_retention_days"
TRAFFIC_MIRROR_SETTINGS_KEYS = frozenset(
    {MIRRORING_ENABLED_KEY, MAX_IN_FLIGHT_KEY, RETENTION_DAYS_KEY}
)

SCHEMA_VERSION = 1
TEST_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
#: Ids a test cannot take: they name other paths of the Mirrors API.
RESERVED_TEST_IDS = frozenset({"settings"})
SALT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: How long a test runs when nobody says, and the longest it may be set to run.
DEFAULT_EXPIRY = timedelta(days=7)
#: Where the results of a test with no usable creation time begin.
RESULTS_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_EXPIRY = timedelta(days=30)
#: Tests a deployment may hold, and running tests one source model may have.
MAX_TESTS = 50
#: The highest version a test may hold. A stored row must be below it, so that
#: the next save or stop of what was read can always be written.
MAX_VERSION = 2**53
MAX_RUNNING_PER_SOURCE = 3
#: Seconds without a successful reload after which no test runs.
STALE_AFTER_SECONDS = 60.0

MAX_LIST_ITEMS = 500
MAX_ID_CHARS = 128
MAX_MODEL_CHARS = 256
MAX_NAME_CHARS = 120
MAX_NOTES_CHARS = 2000
MAX_PROMPT_CHARS_LIMIT = 100_000_000

MODES = ("route", "router")
SAMPLE_UNITS = ("conversation", "caller", "request")
STREAM_FILTERS = ("any", "stream", "non_stream")
SOURCE_FILTERS = ("interactive", "batch", "any")
PRIORITIES = ("lowest", "faithful")
STATES = ("running", "stopped")

MAX_IN_FLIGHT_RANGE = (1, 64)
TIMEOUT_RANGE = (1.0, 900.0)
DAILY_REQUESTS_RANGE = (1, 10_000_000)
DAILY_BUDGET_RANGE = (0.0, 100_000.0)
#: The in-flight cap a test that may share capacity with production is held to
#: unless it sets a lower one.
SHARED_CAPACITY_MAX_IN_FLIGHT = 2

_SOURCE_SETS = {"interactive": {"interactive"}, "batch": {"batch"}, "any": {"interactive", "batch"}}
_STREAM_SETS = {"stream": {True}, "non_stream": {False}, "any": {True, False}}


# -- field checks -------------------------------------------------------------


def _fail(message: str) -> None:
    raise ValueError(message)


def _text(value: Any, name: str, max_chars: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{name} must be a string")
    if not value and not allow_empty:
        _fail(f"{name} must not be empty")
    if len(value) > max_chars:
        _fail(f"{name} must be at most {max_chars} characters")
    return value


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        _fail(f"{name} must be true or false")
    return value


def _choice(value: Any, name: str, choices: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in choices:
        _fail(f"{name} must be one of {', '.join(choices)}")
    return value


def _integer(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _fail(f"{name} must be a whole number")
    if not low <= value <= high:
        _fail(f"{name} must be between {low} and {high}")
    return value


def _number(value: Any, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        _fail(f"{name} must be a number")
    if not math.isfinite(value) or not low <= value <= high:
        _fail(f"{name} must be between {low:g} and {high:g}")
    return float(value)


def _moment(value: Any, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        _fail(f"{name} must be a date and time with a time zone")
    try:
        # What encode_test writes; a moment whose offset carries it past the
        # range of datetime (year 1 or 9999) has none, and could never be saved.
        value.astimezone(UTC)
    except (OverflowError, ValueError):
        _fail(f"{name} is out of range")
    return value


def _ids(value: Any, name: str) -> tuple[str, ...]:
    """A list of ids, as a sorted tuple without repeats."""
    if not isinstance(value, list | tuple):
        _fail(f"{name} must be a list")
    if len(value) > MAX_LIST_ITEMS:
        _fail(f"{name} may list at most {MAX_LIST_ITEMS} entries")
    for item in value:
        _text(item, f"{name} entries", MAX_ID_CHARS)
    return tuple(sorted(set(value)))


# -- the test -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MirrorTarget:
    """Where copies go.

    ``route``: one route of ``model`` (``route_id``), run on its own, whatever
    its weight; with no ``route_id``, a weighted pick among the model's live
    routes, which only a model other than the source may leave out.
    ``router``: ``model``'s own router, which picks among its routes as it does
    for that model's own traffic. ``model`` must then be another model.
    """

    mode: str
    model: str
    route_id: str | None = None

    def __post_init__(self) -> None:
        _choice(self.mode, "target.mode", MODES)
        _text(self.model, "target.model", MAX_MODEL_CHARS)
        if self.route_id is not None:
            _text(self.route_id, "target.route_id", MAX_ID_CHARS)
        if self.mode == "router" and self.route_id is not None:
            _fail("a router target takes no route_id: the target model's router picks the route")


@dataclass(frozen=True, slots=True)
class MirrorFilters:
    """Which sampled requests may be copied.

    ``include_roles`` empty means every role. Users, projects and organizations
    can only be excluded. ``research_consent_only`` copies only requests made
    after their user consented to research use. ``max_prompt_chars`` leaves out
    longer prompts.
    """

    include_roles: tuple[str, ...] = ()
    exclude_roles: tuple[str, ...] = ()
    exclude_users: tuple[str, ...] = ()
    exclude_projects: tuple[str, ...] = ()
    exclude_organizations: tuple[str, ...] = ()
    research_consent_only: bool = False
    stream: str = "any"
    source: str = "interactive"
    max_prompt_chars: int | None = None

    def __post_init__(self) -> None:
        for name in ("include_roles", "exclude_roles"):
            roles = _ids(getattr(self, name), f"filters.{name}")
            unknown = sorted(set(roles) - VALID_ROLES)
            if unknown:
                _fail(f"filters.{name} names unknown roles: {', '.join(unknown)}")
            object.__setattr__(self, name, roles)
        if set(self.include_roles) & set(self.exclude_roles):
            _fail("a role cannot be both included and excluded")
        for name in ("exclude_users", "exclude_projects", "exclude_organizations"):
            object.__setattr__(self, name, _ids(getattr(self, name), f"filters.{name}"))
        _flag(self.research_consent_only, "filters.research_consent_only")
        _choice(self.stream, "filters.stream", STREAM_FILTERS)
        _choice(self.source, "filters.source", SOURCE_FILTERS)
        if self.max_prompt_chars is not None:
            _integer(self.max_prompt_chars, "filters.max_prompt_chars", 1, MAX_PROMPT_CHARS_LIMIT)


@dataclass(frozen=True, slots=True)
class MirrorCaps:
    """How much a test may copy. A cap of None is no cap.

    ``max_in_flight`` is per process: with N processes, N times as many copies
    can run at once. ``daily_budget_usd`` and ``daily_requests`` count the
    copies of the current UTC day, across processes, read from the results
    every minute. ``timeout_s`` ends a copy that runs longer.
    """

    max_in_flight: int = 4
    daily_budget_usd: float | None = 10.0
    daily_requests: int | None = None
    timeout_s: float = 300.0

    def __post_init__(self) -> None:
        _integer(self.max_in_flight, "caps.max_in_flight", *MAX_IN_FLIGHT_RANGE)
        if self.daily_budget_usd is not None:
            object.__setattr__(
                self,
                "daily_budget_usd",
                _number(self.daily_budget_usd, "caps.daily_budget_usd", *DAILY_BUDGET_RANGE),
            )
        if self.daily_requests is not None:
            _integer(self.daily_requests, "caps.daily_requests", *DAILY_REQUESTS_RANGE)
        object.__setattr__(
            self, "timeout_s", _number(self.timeout_s, "caps.timeout_s", *TIMEOUT_RANGE)
        )


@dataclass(frozen=True, slots=True)
class TrafficMirrorTest:
    """One mirror test, as stored.

    A sample is ``rate`` of the requests to ``source_model``, picked by a keyed
    hash of the ``sample_by`` unit with ``salt``: lowering the rate keeps a
    subset of the requests already picked, and tests sharing a salt pick the
    same ones. ``priority`` ``lowest`` sends copies at the lowest upstream
    priority; ``faithful`` at the user's. ``store_text`` asks for the prompt and
    both answers to be kept, which happens only where the deployment stores
    full content. ``allow_shared_capacity`` lets the target share a provider key
    or an engine with production traffic, which a copy can then slow.
    """

    test_id: str
    name: str
    source_model: str
    target: MirrorTarget
    rate: float
    salt: str
    expires_at: datetime
    sample_by: str = "conversation"
    filters: MirrorFilters = field(default_factory=MirrorFilters)
    caps: MirrorCaps = field(default_factory=MirrorCaps)
    priority: str = "lowest"
    store_text: bool = False
    state: str = "stopped"
    allow_shared_capacity: bool = False
    notes: str = ""
    version: int = 1
    created_at: datetime | None = None
    created_by: str | None = None
    updated_at: datetime | None = None
    updated_by: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.test_id, str) or not TEST_ID_RE.fullmatch(self.test_id):
            _fail(
                "test_id must be 1-48 lowercase letters, digits or hyphens, "
                "starting and ending with a letter or digit"
            )
        if self.test_id in RESERVED_TEST_IDS:
            _fail(f"test_id {self.test_id!r} is reserved")
        _text(self.name, "name", MAX_NAME_CHARS)
        _text(self.notes, "notes", MAX_NOTES_CHARS, allow_empty=True)
        _text(self.source_model, "source_model", MAX_MODEL_CHARS)
        if not isinstance(self.target, MirrorTarget):
            _fail("target must be a MirrorTarget")
        if not isinstance(self.filters, MirrorFilters):
            _fail("filters must be MirrorFilters")
        if not isinstance(self.caps, MirrorCaps):
            _fail("caps must be MirrorCaps")
        if self.target.model == self.source_model:
            if self.target.mode == "router":
                _fail("a router target must be another model than the source")
            if self.target.route_id is None:
                _fail("a target on the source model needs the route_id to copy to")
        rate = _number(self.rate, "rate", 0.0, 1.0)
        if rate <= 0:
            _fail("rate must be above 0")
        object.__setattr__(self, "rate", rate)
        if not isinstance(self.salt, str) or not SALT_RE.fullmatch(self.salt):
            _fail("salt must be 1-64 letters, digits, underscores or hyphens")
        _moment(self.expires_at, "expires_at")
        _choice(self.sample_by, "sample_by", SAMPLE_UNITS)
        _choice(self.priority, "priority", PRIORITIES)
        _choice(self.state, "state", STATES)
        _flag(self.store_text, "store_text")
        _flag(self.allow_shared_capacity, "allow_shared_capacity")
        _integer(self.version, "version", 1, MAX_VERSION)
        for name in ("created_at", "updated_at"):
            if getattr(self, name) is not None:
                _moment(getattr(self, name), name)
        for name in ("created_by", "updated_by"):
            if getattr(self, name) is not None:
                _text(getattr(self, name), name, MAX_ID_CHARS)

    def results_since(self, now: datetime) -> datetime:
        """Where this test's results begin: when it was created.

        A ``created_at`` after *now* is ignored. The API never writes one, but a
        restored or hand-edited row could, and read as is it would hide every
        result, and the spend the daily caps count, until that moment.
        """
        created = self.created_at
        if created is None or created > now:
            return RESULTS_EPOCH
        return created

    @property
    def effective_max_in_flight(self) -> int:
        """The per-process in-flight cap the test runs with."""
        if self.allow_shared_capacity:
            return min(self.caps.max_in_flight, SHARED_CAPACITY_MAX_IN_FLIGHT)
        return self.caps.max_in_flight


def setting_key(test_id: str) -> str:
    """The ``site_settings`` key holding one test."""
    if not test_id:
        raise ValueError("test_id must not be empty")
    return f"{TRAFFIC_MIRROR_SETTING_PREFIX}{test_id}"


def id_from_setting_key(key: str) -> str | None:
    """The test a setting key holds, or None for other keys."""
    if not key.startswith(TRAFFIC_MIRROR_SETTING_PREFIX):
        return None
    return key[len(TRAFFIC_MIRROR_SETTING_PREFIX) :] or None


def new_salt() -> str:
    """A fresh salt, so a new test samples independently of every other."""
    return secrets.token_urlsafe(12)


# -- storage format -----------------------------------------------------------

_TARGET_KEYS = frozenset({"mode", "model", "route_id"})
_FILTER_KEYS = frozenset(
    {
        "include_roles",
        "exclude_roles",
        "exclude_users",
        "exclude_projects",
        "exclude_organizations",
        "research_consent_only",
        "stream",
        "source",
        "max_prompt_chars",
    }
)
_CAP_KEYS = frozenset({"max_in_flight", "daily_budget_usd", "daily_requests", "timeout_s"})
_TEST_KEYS = frozenset(
    {
        "v",
        "test_id",
        "name",
        "notes",
        "source_model",
        "target",
        "rate",
        "sample_by",
        "salt",
        "filters",
        "caps",
        "priority",
        "store_text",
        "state",
        "expires_at",
        "allow_shared_capacity",
        "version",
        "created_at",
        "created_by",
        "updated_at",
        "updated_by",
    }
)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def encode_test(test: TrafficMirrorTest) -> str:
    """The stored ``site_settings`` value of *test*: every field, keys sorted."""
    payload: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "test_id": test.test_id,
        "name": test.name,
        "notes": test.notes,
        "source_model": test.source_model,
        "target": {
            "mode": test.target.mode,
            "model": test.target.model,
            "route_id": test.target.route_id,
        },
        "rate": test.rate,
        "sample_by": test.sample_by,
        "salt": test.salt,
        "filters": {
            "include_roles": list(test.filters.include_roles),
            "exclude_roles": list(test.filters.exclude_roles),
            "exclude_users": list(test.filters.exclude_users),
            "exclude_projects": list(test.filters.exclude_projects),
            "exclude_organizations": list(test.filters.exclude_organizations),
            "research_consent_only": test.filters.research_consent_only,
            "stream": test.filters.stream,
            "source": test.filters.source,
            "max_prompt_chars": test.filters.max_prompt_chars,
        },
        "caps": {
            "max_in_flight": test.caps.max_in_flight,
            "daily_budget_usd": test.caps.daily_budget_usd,
            "daily_requests": test.caps.daily_requests,
            "timeout_s": test.caps.timeout_s,
        },
        "priority": test.priority,
        "store_text": test.store_text,
        "state": test.state,
        "expires_at": _iso(test.expires_at),
        "allow_shared_capacity": test.allow_shared_capacity,
        "version": test.version,
        "created_at": _iso(test.created_at),
        "created_by": test.created_by,
        "updated_at": _iso(test.updated_at),
        "updated_by": test.updated_by,
    }
    return json.dumps(payload, sort_keys=True)


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a number a mirror test can hold")


def _object(value: Any, name: str, keys: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{name} must be a JSON object")
    unknown = sorted(set(value) - keys)
    if unknown:
        _fail(f"{name} has unknown keys: {', '.join(unknown)}")
    missing = sorted(keys - set(value))
    if missing:
        _fail(f"{name} is missing keys: {', '.join(missing)}")
    return value


def _parse_moment(value: Any, name: str, *, optional: bool = False) -> datetime | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        _fail(f"{name} must be an ISO 8601 date and time")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO 8601 date and time") from exc
    return _moment(moment, name)


def decode_test(raw: Any) -> TrafficMirrorTest:
    """Read a stored value back into a test.

    Raises:
        ValueError: The value is not a test this release can run exactly as it
            was written: not JSON, another schema version, an unknown or
            missing key, or a field of the wrong type or out of range.
    """
    try:
        payload = (
            json.loads(raw, parse_constant=_refuse_constant)
            if isinstance(raw, str | bytes)
            else raw
        )
    except json.JSONDecodeError as exc:
        raise ValueError("mirror test setting is not valid JSON") from exc
    payload = _object(payload, "mirror test", _TEST_KEYS)
    version = payload["v"]
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        _fail(
            f"mirror test schema version {version!r} is not supported (expected {SCHEMA_VERSION})"
        )
    # Below the highest a test may hold, so a stop of this row can be written.
    _integer(payload["version"], "version", 1, MAX_VERSION - 1)
    target = _object(payload["target"], "target", _TARGET_KEYS)
    filters = _object(payload["filters"], "filters", _FILTER_KEYS)
    caps = _object(payload["caps"], "caps", _CAP_KEYS)
    return TrafficMirrorTest(
        test_id=payload["test_id"],
        name=payload["name"],
        notes=payload["notes"],
        source_model=payload["source_model"],
        target=MirrorTarget(
            mode=target["mode"], model=target["model"], route_id=target["route_id"]
        ),
        rate=payload["rate"],
        sample_by=payload["sample_by"],
        salt=payload["salt"],
        filters=MirrorFilters(**filters),
        caps=MirrorCaps(**caps),
        priority=payload["priority"],
        store_text=payload["store_text"],
        state=payload["state"],
        expires_at=_parse_moment(payload["expires_at"], "expires_at"),  # type: ignore[arg-type]
        allow_shared_capacity=payload["allow_shared_capacity"],
        version=payload["version"],
        created_at=_parse_moment(payload["created_at"], "created_at", optional=True),
        created_by=payload["created_by"],
        updated_at=_parse_moment(payload["updated_at"], "updated_at", optional=True),
        updated_by=payload["updated_by"],
    )


# -- running, saving and widening --------------------------------------------


def inactive_reason(test: TrafficMirrorTest, now: datetime) -> str | None:
    """Why *test* copies nothing of its own accord (``stopped``, ``expired``), or None."""
    if test.state != "running":
        return "stopped"
    if test.expires_at <= now:
        return "expired"
    return None


def validate_for_save(test: TrafficMirrorTest, *, now: datetime) -> None:
    """Check what a save needs beyond a valid test: a running test ends in time.

    Raises:
        ValueError: A running test has already expired, or would run longer
            than :data:`MAX_EXPIRY`.
    """
    if test.state != "running":
        return
    if test.expires_at <= now:
        _fail("expires_at must be in the future for a running test")
    if test.expires_at > now + MAX_EXPIRY + timedelta(minutes=1):
        _fail(f"a test may run for at most {MAX_EXPIRY.days} days")


def _loosened_ids(old: Iterable[str], new: Iterable[str]) -> bool:
    """An exclusion list stopped excluding something."""
    return bool(set(old) - set(new))


def _wider_cap(old: float | None, new: float | None) -> bool:
    """A cap (None is none) went up or away."""
    if new is None:
        return old is not None
    return old is not None and new > old


def filters_widened(old: MirrorFilters, new: MirrorFilters) -> bool:
    """Whether *new* lets through a request *old* kept out."""
    if old.include_roles and (
        not new.include_roles or set(new.include_roles) - set(old.include_roles)
    ):
        return True
    for name in ("exclude_roles", "exclude_users", "exclude_projects", "exclude_organizations"):
        if _loosened_ids(getattr(old, name), getattr(new, name)):
            return True
    if old.research_consent_only and not new.research_consent_only:
        return True
    if _STREAM_SETS[new.stream] - _STREAM_SETS[old.stream]:
        return True
    if _SOURCE_SETS[new.source] - _SOURCE_SETS[old.source]:
        return True
    return _wider_cap(old.max_prompt_chars, new.max_prompt_chars)


def widens(
    old: TrafficMirrorTest | None, new: TrafficMirrorTest, *, now: datetime
) -> tuple[str, ...]:
    """How saving *new* over *old* (None: a new test) copies more, or elsewhere.

    Empty when the save only narrows or keeps what is copied: stopping,
    deleting, lowering a rate or a cap, adding an exclusion, or editing a
    stopped test. A save that widens asks the administrator to confirm. Starting
    a test (or editing an expired one so it runs again) is one reason; for a
    test that was running, each wider aspect is one: ``target``, ``source``,
    ``sampling``, ``rate``, ``filters``, ``caps``, ``expiry``, ``priority``,
    ``text`` and ``shared_capacity``.
    """
    if inactive_reason(new, now) is not None:
        return ()
    if old is None or inactive_reason(old, now) is not None:
        return ("start",)
    reasons: list[str] = []
    if new.target != old.target:
        reasons.append("target")
    if new.source_model != old.source_model:
        reasons.append("source")
    if new.sample_by != old.sample_by or new.salt != old.salt:
        reasons.append("sampling")
    if new.rate > old.rate:
        reasons.append("rate")
    if filters_widened(old.filters, new.filters):
        reasons.append("filters")
    if (
        new.effective_max_in_flight > old.effective_max_in_flight
        or _wider_cap(old.caps.daily_budget_usd, new.caps.daily_budget_usd)
        or _wider_cap(old.caps.daily_requests, new.caps.daily_requests)
        or new.caps.timeout_s > old.caps.timeout_s
    ):
        reasons.append("caps")
    if new.expires_at > old.expires_at:
        reasons.append("expiry")
    if new.priority == "faithful" and old.priority != "faithful":
        reasons.append("priority")
    if new.store_text and not old.store_text:
        reasons.append("text")
    if new.allow_shared_capacity and not old.allow_shared_capacity:
        reasons.append("shared_capacity")
    return tuple(reasons)


# -- the snapshot -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrafficMirrorRecord:
    """A stored test plus the audit fields of the row it was read from."""

    test: TrafficMirrorTest
    updated_at: datetime | None = None
    updated_by: str | None = None


class TrafficMirrorResolver:
    """Hold every mirror test for synchronous reads on the request path.

    Local writes and reloads are fenced by one generation counter, as
    :class:`~serving.config.offload_routes.OffloadRouteResolver` does: a reload
    publishes its result only if no admin write and no newer reload happened
    while its query was in flight, so a slow read can never bring back a test
    that was just stopped. A fenced reload is dropped; the next one picks up
    what it missed.

    Two admin writes in one process can finish in another order than they
    committed. :meth:`set_test` therefore never replaces a newer version of the
    same test (one ``created_at``) with an older one, and drops a write that
    began before :meth:`clear_test` dropped that test (its ``token``, from
    :meth:`write_token`): a save that lost the race to a delete must not bring
    the test back.

    A row that does not decode is kept aside with the reason (shown by the
    admin list, so it can be deleted) and never runs.
    """

    def __init__(self, store: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._store = store
        self._clock = clock
        self._records: dict[str, TrafficMirrorRecord] = {}
        self._invalid: dict[str, str] = {}
        self._by_source: dict[str, tuple[TrafficMirrorTest, ...]] = {}
        self._generation = 0
        #: The generation at which each test id was last dropped locally.
        self._cleared: dict[str, int] = {}
        self._loaded_at: float | None = None
        self._lock = RLock()

    def _reindex(self) -> None:
        by_source: dict[str, list[TrafficMirrorTest]] = {}
        for test_id in sorted(self._records):
            test = self._records[test_id].test
            if test.state == "running":
                by_source.setdefault(test.source_model, []).append(test)
        self._by_source = {model: tuple(tests) for model, tests in by_source.items()}

    async def load_all(self) -> bool:
        """Reload every test and return whether the published snapshot changed."""
        with self._lock:
            self._generation += 1
            generation = self._generation

        rows = await self._store.list_settings()
        loaded: dict[str, TrafficMirrorRecord] = {}
        invalid: dict[str, str] = {}
        for row in rows:
            test_id = id_from_setting_key(str(row["key"]))
            if test_id is None:
                continue
            try:
                test = decode_test(row.get("value"))
                if test.test_id != test_id:
                    _fail(f"the row holds test {test.test_id!r}")
            except ValueError as exc:
                invalid[test_id] = str(exc)
                continue
            loaded[test_id] = TrafficMirrorRecord(
                test=test, updated_at=row.get("updated_at"), updated_by=row.get("updated_by")
            )

        with self._lock:
            if generation != self._generation:
                return False
            newly_invalid = {
                test_id: reason
                for test_id, reason in invalid.items()
                if self._invalid.get(test_id) != reason
            }
            changed = loaded != self._records or invalid != self._invalid
            self._records = loaded
            self._invalid = invalid
            self._reindex()
            self._loaded_at = self._clock()
        for test_id, reason in sorted(newly_invalid.items()):
            logger.warning("Mirror test %s is unreadable and will not run: %s", test_id, reason)
        return changed

    def ready(self) -> bool:
        """Whether a reload succeeded within :data:`STALE_AFTER_SECONDS`."""
        with self._lock:
            loaded_at = self._loaded_at
        return loaded_at is not None and self._clock() - loaded_at <= STALE_AFTER_SECONDS

    def tests_for_model(self, model_id: str, *, now: datetime) -> tuple[TrafficMirrorTest, ...]:
        """The running, unexpired tests copying *model_id*'s requests, by test id.

        Empty while the snapshot is stale.
        """
        if not self.ready():
            return ()
        with self._lock:
            tests = self._by_source.get(model_id, ())
        return tuple(test for test in tests if test.expires_at > now)

    def get_record(self, test_id: str) -> TrafficMirrorRecord | None:
        """The test stored as *test_id*, with its row's audit fields."""
        with self._lock:
            return self._records.get(test_id)

    def list_records(self) -> dict[str, TrafficMirrorRecord]:
        """A copy of every readable test."""
        with self._lock:
            return dict(self._records)

    def invalid_records(self) -> dict[str, str]:
        """Every unreadable test, with why it could not be read."""
        with self._lock:
            return dict(self._invalid)

    def write_token(self) -> int:
        """Mark the start of an admin write, for :meth:`set_test`'s ``token``."""
        with self._lock:
            return self._generation

    def set_test(
        self,
        test: TrafficMirrorTest,
        *,
        updated_at: datetime | None = None,
        updated_by: str | None = None,
        token: int | None = None,
    ) -> None:
        """Publish a test after a successful admin write.

        Ignored when the test was dropped locally since ``token`` (taken before
        the write began), or when a newer version of the same test is already
        published. A reload settles what either leaves out.
        """
        with self._lock:
            if token is not None and self._cleared.get(test.test_id, -1) > token:
                return
            held = self._records.get(test.test_id)
            if (
                held is not None
                and held.test.created_at == test.created_at
                and held.test.version > test.version
            ):
                return
            self._generation += 1
            records = dict(self._records)
            records[test.test_id] = TrafficMirrorRecord(
                test=test, updated_at=updated_at, updated_by=updated_by
            )
            self._records = records
            self._invalid = {k: v for k, v in self._invalid.items() if k != test.test_id}
            self._reindex()

    def clear_test(self, test_id: str) -> None:
        """Drop a test after an admin delete, or a write whose outcome is unknown."""
        with self._lock:
            self._generation += 1
            self._cleared[test_id] = self._generation
            if test_id in self._records or test_id in self._invalid:
                self._records = {k: v for k, v in self._records.items() if k != test_id}
                self._invalid = {k: v for k, v in self._invalid.items() if k != test_id}
                self._reindex()

    async def stored_test_ids(self) -> set[str] | None:
        """Every test id with a row, readable or not; None when the rows cannot be read."""
        try:
            rows = await self._store.list_settings()
        except Exception:
            logger.warning("Could not list the stored mirror tests", exc_info=True)
            return None
        ids = (id_from_setting_key(str(row["key"])) for row in rows)
        return {test_id for test_id in ids if test_id is not None}


def running_tests_by_source(
    tests: Iterable[TrafficMirrorTest], *, now: datetime
) -> Mapping[str, list[str]]:
    """The ids of the running, unexpired tests of each source model."""
    by_source: dict[str, list[str]] = {}
    for test in tests:
        if inactive_reason(test, now) is None:
            by_source.setdefault(test.source_model, []).append(test.test_id)
    return by_source
