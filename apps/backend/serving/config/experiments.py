"""Experiments: how each is stored, when a change widens it, and the snapshot the gateway reads.

An experiment runs a sampled share of one model's requests a second time, as a
*shadow* of the request the user made, with one part of the gateway changed:
the experiment's *variant*. It throws the shadow's answer away and records both
outcomes side by side (:mod:`serving.storage.experiment_store`). The user's
answer always comes from their own request; the shadow changes nothing they
see, pay or wait for.

A variant's *kind* names the part of the gateway it changes. Each kind is one
class in :data:`VARIANT_KINDS`, which reads and writes its stored form and
checks itself against the rest of the experiment. Two kinds exist: ``engine``
(:class:`EngineVariant`) sends the shadow to another route, to another model's
routes, or through another model's router; ``prompt`` (:class:`PromptVariant`)
adds text to the shadow's system prompt or last user message before it runs,
and sends it to an engine target as ``engine`` does.

Each experiment is one ``site_settings`` row, ``experiment:<experiment_id>``,
holding the JSON :func:`encode_experiment` writes. :func:`decode_experiment`
reads it strictly: an unknown key or kind, a missing key, a value of the wrong
type or out of range, or another schema version makes the row unreadable, and
an unreadable experiment never runs. A process that does not understand a row
written by a newer release therefore runs nothing for it, rather than
something else.

Each process keeps the experiments in an :class:`ExperimentResolver`, warmed at
boot, updated by the admin endpoints after each write, and reloaded every few
seconds so a change made by another process converges. When no reload has
succeeded for :data:`STALE_AFTER_SECONDS`, the resolver offers no experiment at
all: a process that cannot see an experiment being stopped must not go on
running it.

Three global settings sit beside the experiments
(:data:`EXPERIMENT_SETTINGS_KEYS`): the kill switch, the in-flight cap per
process and how long results are kept. They are runtime settings, kept off the
general Settings page; the Experiments API edits them.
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
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, TypeAlias

from serving.config.settings import VALID_ROLES
from serving.exceptions import UserFacingError
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

logger = get_logger(__name__)

EXPERIMENT_SETTING_PREFIX = "experiment:"
EXPERIMENT_VALUE_TYPE = "json"

#: The global kill switch: no request is copied while it is off.
EXPERIMENTS_ENABLED_KEY = "experiments_enabled"
#: Copies one process runs at once, across every experiment.
MAX_IN_FLIGHT_KEY = "experiments_max_in_flight"
#: Days a result is kept.
RETENTION_DAYS_KEY = "experiments_retention_days"
EXPERIMENT_SETTINGS_KEYS = frozenset(
    {EXPERIMENTS_ENABLED_KEY, MAX_IN_FLIGHT_KEY, RETENTION_DAYS_KEY}
)

SCHEMA_VERSION = 1
EXPERIMENT_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,46}[a-z0-9])?$")
#: Ids an experiment cannot take: they name other paths of the Experiments API.
RESERVED_EXPERIMENT_IDS = frozenset({"settings"})
SALT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: How long an experiment runs when nobody says, and the longest it may be set to run.
DEFAULT_EXPIRY = timedelta(days=7)
#: Where the results of an experiment with no usable creation time begin.
RESULTS_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MAX_EXPIRY = timedelta(days=30)
#: Experiments a deployment may hold, and running experiments one source model may have.
MAX_EXPERIMENTS = 50
#: The highest version an experiment may hold. A stored row must be below it, so that
#: the next save or stop of what was read can always be written.
MAX_VERSION = 2**53
MAX_RUNNING_PER_SOURCE = 3
#: Seconds without a successful reload after which no experiment runs.
STALE_AFTER_SECONDS = 60.0

MAX_LIST_ITEMS = 500
MAX_ID_CHARS = 128
MAX_MODEL_CHARS = 256
MAX_NAME_CHARS = 120
MAX_NOTES_CHARS = 2000
MAX_PROMPT_CHARS_LIMIT = 100_000_000
#: The longest text a prompt variant adds to one part of the prompt.
MAX_PROMPT_EDIT_CHARS = 2000

#: How an engine variant picks the upstream (:class:`EngineTarget`).
MODES = ("route", "router")
#: Where a prompt variant puts its text in the part of the prompt it changes (:class:`PromptEdit`).
PROMPT_EDIT_PLACES = ("start", "end")
#: The APIs whose requests an experiment can run in shadow: ``chat``
#: (``/v1/chat/completions``), ``completions`` (``/v1/completions`` and
#: ``/completion``), ``responses`` (``/v1/responses``) and ``messages``
#: (``/v1/messages``).
SURFACES = ("chat", "completions", "messages", "responses")
#: The API whose requests are served without a router: the Messages execution
#: picks its own route (``serving.servers.routers.anthropic_messages``), so a
#: router target cannot serve its shadows.
SURFACE_MESSAGES = "messages"
SAMPLE_UNITS = ("conversation", "caller", "request")
STREAM_FILTERS = ("any", "stream", "non_stream")
SOURCE_FILTERS = ("interactive", "batch", "any")
PRIORITIES = ("lowest", "faithful")
STATES = ("running", "stopped")

MAX_IN_FLIGHT_RANGE = (1, 64)
TIMEOUT_RANGE = (1.0, 900.0)
DAILY_REQUESTS_RANGE = (1, 10_000_000)
DAILY_BUDGET_RANGE = (0.0, 100_000.0)
#: The in-flight cap an experiment that may share capacity with production is held to
#: unless it sets a lower one.
SHARED_CAPACITY_MAX_IN_FLIGHT = 2

_SOURCE_SETS = {"interactive": {"interactive"}, "batch": {"batch"}, "any": {"interactive", "batch"}}
_STREAM_SETS = {"stream": {True}, "non_stream": {False}, "any": {True, False}}


# -- field checks -------------------------------------------------------------


class ExperimentFieldError(UserFacingError, ValueError):
    """An experiment, or one of its fields, broke a rule this module checks.

    Its message is written here: it names the field and the rule, quoting only
    the value the caller gave, so it may be shown to whoever sent the field;
    :func:`serving.exceptions.scrub_error_for_user` passes it through. Any other
    ``ValueError`` is not ours to show.
    """


def _fail(message: str) -> None:
    raise ExperimentFieldError(message)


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
        # What encode_experiment writes; a moment whose offset carries it past the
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


# -- the variant --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EngineTarget:
    """Where an engine variant sends the shadow.

    ``route``: one route of ``model`` (``route_id``), run on its own, whatever
    its weight; with no ``route_id``, a weighted pick among the model's live
    routes, which only a model other than the source may leave out.
    ``router``: ``model``'s own router, which picks among its routes as it does
    for that model's own traffic. ``model`` must then be another model, and the
    experiment cannot take Messages requests, which no router serves.
    """

    mode: str
    model: str
    route_id: str | None = None

    def __post_init__(self) -> None:
        _choice(self.mode, "variant.target.mode", MODES)
        _text(self.model, "variant.target.model", MAX_MODEL_CHARS)
        if self.route_id is not None:
            _text(self.route_id, "variant.target.route_id", MAX_ID_CHARS)
        if self.mode == "router" and self.route_id is not None:
            _fail("a router target takes no route_id: the target model's router picks the route")


_ENGINE_VARIANT_KEYS = frozenset({"kind", "target"})
_ENGINE_TARGET_KEYS = frozenset({"mode", "model", "route_id"})
_PROMPT_VARIANT_KEYS = frozenset({"kind", "target", "system", "user"})
_PROMPT_EDIT_KEYS = frozenset({"at", "text"})


def _target_surfaces(target: EngineTarget) -> tuple[str, ...]:
    """The APIs a shadow sent to *target* can serve: all but Messages for a router target."""
    if target.mode == "router":
        return tuple(surface for surface in SURFACES if surface != SURFACE_MESSAGES)
    return SURFACES


def _refuse_unserved(target: EngineTarget, surfaces: Iterable[str]) -> None:
    unserved = sorted(set(surfaces) - set(_target_surfaces(target)))
    if unserved:
        _fail(
            f"a {target.mode} target cannot take requests from: {', '.join(unserved)}. "
            "The Messages API is served without a router"
        )


def _encode_target(target: EngineTarget) -> dict[str, Any]:
    return {"mode": target.mode, "model": target.model, "route_id": target.route_id}


def _decode_target(payload: Any) -> EngineTarget:
    target = _object(payload, "variant.target", _ENGINE_TARGET_KEYS)
    return EngineTarget(mode=target["mode"], model=target["model"], route_id=target["route_id"])


@dataclass(frozen=True, slots=True)
class EngineVariant:
    """Send the shadow to another engine: a route, a model's routes or a model's router.

    Everything before the upstream call runs as it did for the user's request;
    only where the shadow is sent changes.
    """

    kind: ClassVar[str] = "engine"

    target: EngineTarget

    def __post_init__(self) -> None:
        if not isinstance(self.target, EngineTarget):
            _fail("variant.target must be an EngineTarget")

    def surfaces(self) -> tuple[str, ...]:
        """The APIs whose requests a shadow of this variant can serve.

        Every API, but a router target cannot serve Messages requests: the
        Messages execution picks its own route and calls no router.
        """
        return _target_surfaces(self.target)

    def check(self, source_model: str, surfaces: Iterable[str] = ()) -> None:
        """Refuse a target that would only repeat the user's own dispatch, or cannot serve an API.

        Args:
            source_model: The model whose requests the experiment copies.
            surfaces: The APIs whose requests it takes (``filters.surfaces``).

        Raises:
            ValueError: A router target on the source model or taking Messages
                requests, or a target on the source model that names no route.
        """
        _refuse_unserved(self.target, surfaces)
        if self.target.model != source_model:
            return
        if self.target.mode == "router":
            _fail("a router target must be another model than the source")
        if self.target.route_id is None:
            _fail("a target on the source model needs the route_id to send the shadow to")

    def encode(self) -> dict[str, Any]:
        """The stored form: the kind and the target."""
        return {"kind": self.kind, "target": _encode_target(self.target)}

    @classmethod
    def decode(cls, payload: Mapping[str, Any]) -> EngineVariant:
        """Read the stored form back, as strictly as :func:`decode_experiment` reads a row."""
        _object(payload, "variant", _ENGINE_VARIANT_KEYS)
        return cls(target=_decode_target(payload["target"]))


@dataclass(frozen=True, slots=True)
class PromptEdit:
    """Text a prompt variant adds to one part of the shadow's prompt, and where.

    ``at`` is ``start`` or ``end`` (:data:`PROMPT_EDIT_PLACES`): the text goes
    before or after what that part already says. ``text`` is kept exactly as
    written. :class:`PromptVariant` checks both, naming the part.
    """

    at: str
    text: str


def _check_edit(edit: Any, name: str) -> None:
    """Refuse an edit that is not one, puts its text nowhere known, or adds no text."""
    if edit is None:
        return
    if not isinstance(edit, PromptEdit):
        _fail(f"{name} must be a PromptEdit")
    _choice(edit.at, f"{name}.at", PROMPT_EDIT_PLACES)
    _text(edit.text, f"{name}.text", MAX_PROMPT_EDIT_CHARS)
    if not edit.text.strip():
        _fail(f"{name}.text must not be only whitespace")


def _encode_edit(edit: PromptEdit | None) -> dict[str, Any] | None:
    return None if edit is None else {"at": edit.at, "text": edit.text}


def _decode_edit(payload: Any, name: str) -> PromptEdit | None:
    if payload is None:
        return None
    edit = _object(payload, name, _PROMPT_EDIT_KEYS)
    return PromptEdit(at=edit["at"], text=edit["text"])


@dataclass(frozen=True, slots=True)
class PromptVariant:
    """Add text to the shadow's prompt, and send the shadow to an engine target.

    ``system`` adds its text to the system prompt and ``user`` to the last user
    message; at least one is set. Only the shadow's prompt changes. The user's
    request runs as they sent it, and its outcome is the control the shadow's
    is compared with. Where each API keeps those parts of a prompt, and how the
    text joins them, is :mod:`serving.experiments.prompts`.

    ``target`` is an engine variant's, with its rules, but for one: a route
    target on the source model may name no route. Each shadow then takes a
    weighted pick among the source's own routes, which for an engine variant
    would be an A/A test, but here the prompt differs.
    """

    kind: ClassVar[str] = "prompt"

    target: EngineTarget
    system: PromptEdit | None = None
    user: PromptEdit | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.target, EngineTarget):
            _fail("variant.target must be an EngineTarget")
        _check_edit(self.system, "variant.system")
        _check_edit(self.user, "variant.user")
        if self.system is None and self.user is None:
            _fail(
                "a prompt variant adds text to the system prompt (variant.system), "
                "the last user message (variant.user), or both"
            )

    def surfaces(self) -> tuple[str, ...]:
        """The APIs whose requests a shadow of this variant can serve, as for an engine variant."""
        return _target_surfaces(self.target)

    def check(self, source_model: str, surfaces: Iterable[str] = ()) -> None:
        """Refuse a target that cannot serve an API, or a router target on the source model.

        Args:
            source_model: The model whose requests the experiment copies.
            surfaces: The APIs whose requests it takes (``filters.surfaces``).

        Raises:
            ValueError: A router target on the source model or taking Messages requests.
        """
        _refuse_unserved(self.target, surfaces)
        if self.target.model == source_model and self.target.mode == "router":
            _fail("a router target must be another model than the source")

    def encode(self) -> dict[str, Any]:
        """The stored form: the kind, the target and both edits, an edit not set as null."""
        return {
            "kind": self.kind,
            "target": _encode_target(self.target),
            "system": _encode_edit(self.system),
            "user": _encode_edit(self.user),
        }

    @classmethod
    def decode(cls, payload: Mapping[str, Any]) -> PromptVariant:
        """Read the stored form back, as strictly as :func:`decode_experiment` reads a row."""
        _object(payload, "variant", _PROMPT_VARIANT_KEYS)
        return cls(
            target=_decode_target(payload["target"]),
            system=_decode_edit(payload["system"], "variant.system"),
            user=_decode_edit(payload["user"], "variant.user"),
        )


#: The variants an experiment may hold. A new kind joins this union and
#: :data:`VARIANT_KINDS`.
Variant: TypeAlias = EngineVariant | PromptVariant

#: Every kind of variant, by the name stored in ``variant.kind``. A stored kind
#: missing here makes the experiment unreadable, so a process never runs a kind
#: it does not know.
VARIANT_KINDS: Mapping[str, type[Variant]] = MappingProxyType(
    {EngineVariant.kind: EngineVariant, PromptVariant.kind: PromptVariant}
)


def decode_variant(payload: Any) -> Variant:
    """Read a stored variant: its kind's class reads the rest.

    Raises:
        ValueError: Not an object, an unknown kind, or a field the kind refuses.
    """
    if not isinstance(payload, dict):
        _fail("variant must be a JSON object")
    kind = payload.get("kind")
    variant_type = VARIANT_KINDS.get(kind) if isinstance(kind, str) else None
    if variant_type is None:
        _fail(f"variant.kind must be one of {', '.join(VARIANT_KINDS)}")
    return variant_type.decode(payload)


# -- the experiment -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExperimentFilters:
    """Which sampled requests may run in shadow.

    ``surfaces`` names the APIs (:data:`SURFACES`) whose requests may.
    ``include_roles`` empty means every role. Users, projects and organizations
    can only be excluded. ``research_consent_only`` takes only requests made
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
    surfaces: tuple[str, ...] = SURFACES

    def __post_init__(self) -> None:
        surfaces = _ids(self.surfaces, "filters.surfaces")
        unknown = sorted(set(surfaces) - set(SURFACES))
        if unknown:
            _fail(f"filters.surfaces names unknown surfaces: {', '.join(unknown)}")
        if not surfaces:
            _fail("filters.surfaces must name at least one surface")
        object.__setattr__(self, "surfaces", surfaces)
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
class ExperimentCaps:
    """How much an experiment may copy. A cap of None is no cap.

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
class Experiment:
    """One experiment, as stored.

    A sample is ``rate`` of the requests to ``source_model``, picked by a keyed
    hash of the ``sample_by`` unit with ``salt``: lowering the rate keeps a
    subset of the requests already picked, and experiments sharing a salt pick
    the same ones. Each sample runs again in shadow with ``variant`` applied.
    ``priority`` ``lowest`` sends the shadow upstream at the lowest priority;
    ``faithful`` at the user's. ``store_text`` asks for the prompt and both
    answers to be kept, which happens only where the deployment stores full
    content. ``allow_shared_capacity`` lets the shadow share a provider key or
    an engine with production traffic, which it can then slow.
    """

    experiment_id: str
    name: str
    source_model: str
    variant: Variant
    rate: float
    salt: str
    expires_at: datetime
    sample_by: str = "conversation"
    filters: ExperimentFilters = field(default_factory=ExperimentFilters)
    caps: ExperimentCaps = field(default_factory=ExperimentCaps)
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
        if not isinstance(self.experiment_id, str) or not EXPERIMENT_ID_RE.fullmatch(
            self.experiment_id
        ):
            _fail(
                "experiment_id must be 1-48 lowercase letters, digits or hyphens, "
                "starting and ending with a letter or digit"
            )
        if self.experiment_id in RESERVED_EXPERIMENT_IDS:
            _fail(f"experiment_id {self.experiment_id!r} is reserved")
        _text(self.name, "name", MAX_NAME_CHARS)
        _text(self.notes, "notes", MAX_NOTES_CHARS, allow_empty=True)
        _text(self.source_model, "source_model", MAX_MODEL_CHARS)
        if not isinstance(self.variant, tuple(VARIANT_KINDS.values())):
            _fail(f"variant must be one of the kinds {', '.join(VARIANT_KINDS)}")
        if not isinstance(self.filters, ExperimentFilters):
            _fail("filters must be ExperimentFilters")
        if not isinstance(self.caps, ExperimentCaps):
            _fail("caps must be ExperimentCaps")
        self.variant.check(self.source_model, self.filters.surfaces)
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
        """Where this experiment's results begin: when it was created.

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
        """The per-process in-flight cap the experiment runs with."""
        if self.allow_shared_capacity:
            return min(self.caps.max_in_flight, SHARED_CAPACITY_MAX_IN_FLIGHT)
        return self.caps.max_in_flight


def setting_key(experiment_id: str) -> str:
    """The ``site_settings`` key holding one experiment."""
    if not experiment_id:
        raise ExperimentFieldError("experiment_id must not be empty")
    return f"{EXPERIMENT_SETTING_PREFIX}{experiment_id}"


def id_from_setting_key(key: str) -> str | None:
    """The experiment a setting key holds, or None for other keys."""
    if not key.startswith(EXPERIMENT_SETTING_PREFIX):
        return None
    return key[len(EXPERIMENT_SETTING_PREFIX) :] or None


def new_salt() -> str:
    """A fresh salt, so a new experiment samples independently of every other."""
    return secrets.token_urlsafe(12)


# -- storage format -----------------------------------------------------------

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
        "surfaces",
    }
)
_CAP_KEYS = frozenset({"max_in_flight", "daily_budget_usd", "daily_requests", "timeout_s"})
_EXPERIMENT_KEYS = frozenset(
    {
        "v",
        "experiment_id",
        "name",
        "notes",
        "source_model",
        "variant",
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


def encode_experiment(experiment: Experiment) -> str:
    """The stored ``site_settings`` value of *experiment*: every field, keys sorted."""
    payload: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "experiment_id": experiment.experiment_id,
        "name": experiment.name,
        "notes": experiment.notes,
        "source_model": experiment.source_model,
        "variant": experiment.variant.encode(),
        "rate": experiment.rate,
        "sample_by": experiment.sample_by,
        "salt": experiment.salt,
        "filters": {
            "include_roles": list(experiment.filters.include_roles),
            "exclude_roles": list(experiment.filters.exclude_roles),
            "exclude_users": list(experiment.filters.exclude_users),
            "exclude_projects": list(experiment.filters.exclude_projects),
            "exclude_organizations": list(experiment.filters.exclude_organizations),
            "research_consent_only": experiment.filters.research_consent_only,
            "stream": experiment.filters.stream,
            "source": experiment.filters.source,
            "max_prompt_chars": experiment.filters.max_prompt_chars,
            "surfaces": list(experiment.filters.surfaces),
        },
        "caps": {
            "max_in_flight": experiment.caps.max_in_flight,
            "daily_budget_usd": experiment.caps.daily_budget_usd,
            "daily_requests": experiment.caps.daily_requests,
            "timeout_s": experiment.caps.timeout_s,
        },
        "priority": experiment.priority,
        "store_text": experiment.store_text,
        "state": experiment.state,
        "expires_at": _iso(experiment.expires_at),
        "allow_shared_capacity": experiment.allow_shared_capacity,
        "version": experiment.version,
        "created_at": _iso(experiment.created_at),
        "created_by": experiment.created_by,
        "updated_at": _iso(experiment.updated_at),
        "updated_by": experiment.updated_by,
    }
    return json.dumps(payload, sort_keys=True)


def _refuse_constant(name: str) -> Any:
    raise ExperimentFieldError(f"{name} is not a number an experiment can hold")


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
        raise ExperimentFieldError(f"{name} must be an ISO 8601 date and time") from exc
    return _moment(moment, name)


def decode_experiment(raw: Any) -> Experiment:
    """Read a stored value back into an experiment.

    Raises:
        ValueError: The value is not an experiment this release can run exactly
            as it was written: not JSON, another schema version, an unknown or
            missing key, a variant of an unknown kind, or a field of the wrong
            type or out of range.
    """
    try:
        payload = (
            json.loads(raw, parse_constant=_refuse_constant)
            if isinstance(raw, str | bytes)
            else raw
        )
    except json.JSONDecodeError as exc:
        raise ExperimentFieldError("experiment setting is not valid JSON") from exc
    payload = _object(payload, "experiment", _EXPERIMENT_KEYS)
    version = payload["v"]
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        _fail(f"experiment schema version {version!r} is not supported (expected {SCHEMA_VERSION})")
    # Below the highest an experiment may hold, so a stop of this row can be written.
    _integer(payload["version"], "version", 1, MAX_VERSION - 1)
    filters = _object(payload["filters"], "filters", _FILTER_KEYS)
    caps = _object(payload["caps"], "caps", _CAP_KEYS)
    return Experiment(
        experiment_id=payload["experiment_id"],
        name=payload["name"],
        notes=payload["notes"],
        source_model=payload["source_model"],
        variant=decode_variant(payload["variant"]),
        rate=payload["rate"],
        sample_by=payload["sample_by"],
        salt=payload["salt"],
        filters=ExperimentFilters(**filters),
        caps=ExperimentCaps(**caps),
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


def inactive_reason(experiment: Experiment, now: datetime) -> str | None:
    """Why *experiment* runs nothing of its own accord (``stopped``, ``expired``), or None."""
    if experiment.state != "running":
        return "stopped"
    if experiment.expires_at <= now:
        return "expired"
    return None


def validate_for_save(experiment: Experiment, *, now: datetime) -> None:
    """Check what a save needs beyond a valid experiment: a running one ends in time.

    Raises:
        ValueError: A running experiment has already expired, or would run
            longer than :data:`MAX_EXPIRY`.
    """
    if experiment.state != "running":
        return
    if experiment.expires_at <= now:
        _fail("expires_at must be in the future for a running experiment")
    if experiment.expires_at > now + MAX_EXPIRY + timedelta(minutes=1):
        _fail(f"an experiment may run for at most {MAX_EXPIRY.days} days")


def _loosened_ids(old: Iterable[str], new: Iterable[str]) -> bool:
    """An exclusion list stopped excluding something."""
    return bool(set(old) - set(new))


def _wider_cap(old: float | None, new: float | None) -> bool:
    """A cap (None is none) went up or away."""
    if new is None:
        return old is not None
    return old is not None and new > old


def filters_widened(old: ExperimentFilters, new: ExperimentFilters) -> bool:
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
    if set(new.surfaces) - set(old.surfaces):
        return True
    return _wider_cap(old.max_prompt_chars, new.max_prompt_chars)


def widens(old: Experiment | None, new: Experiment, *, now: datetime) -> tuple[str, ...]:
    """How saving *new* over *old* (None: a new experiment) runs more, or something else.

    Empty when the save only narrows or keeps what runs in shadow: stopping,
    deleting, lowering a rate or a cap, adding an exclusion, or editing a
    stopped experiment. A save that widens asks the administrator to confirm.
    Starting an experiment (or editing an expired one so it runs again) is one
    reason; for an experiment that was running, each wider aspect is one:
    ``variant``, ``source``, ``sampling``, ``rate``, ``filters``, ``caps``,
    ``expiry``, ``priority``, ``text`` and ``shared_capacity``.
    """
    if inactive_reason(new, now) is not None:
        return ()
    if old is None or inactive_reason(old, now) is not None:
        return ("start",)
    reasons: list[str] = []
    if new.variant != old.variant:
        reasons.append("variant")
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
class ExperimentRecord:
    """A stored experiment plus the audit fields of the row it was read from."""

    experiment: Experiment
    updated_at: datetime | None = None
    updated_by: str | None = None


class ExperimentResolver:
    """Hold every experiment for synchronous reads on the request path.

    Local writes and reloads are fenced by one generation counter, as
    :class:`~serving.config.offload_routes.OffloadRouteResolver` does: a reload
    publishes its result only if no admin write and no newer reload happened
    while its query was in flight, so a slow read can never bring back an experiment
    that was just stopped. A fenced reload is dropped; the next one picks up
    what it missed.

    Two admin writes in one process can finish in another order than they
    committed. :meth:`set_experiment` therefore never replaces a newer version of the
    same experiment (one ``created_at``) with an older one, and drops a write that
    began before :meth:`clear_experiment` dropped that experiment (its ``token``, from
    :meth:`write_token`): a save that lost the race to a delete must not bring
    the experiment back.

    A row that does not decode is kept aside with the reason (shown by the
    admin list, so it can be deleted) and never runs.
    """

    def __init__(self, store: Any, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._store = store
        self._clock = clock
        self._records: dict[str, ExperimentRecord] = {}
        self._invalid: dict[str, str] = {}
        self._by_source: dict[str, tuple[Experiment, ...]] = {}
        self._generation = 0
        #: The generation at which each experiment id was last dropped locally.
        self._cleared: dict[str, int] = {}
        self._loaded_at: float | None = None
        self._lock = RLock()

    def _reindex(self) -> None:
        by_source: dict[str, list[Experiment]] = {}
        for experiment_id in sorted(self._records):
            experiment = self._records[experiment_id].experiment
            if experiment.state == "running":
                by_source.setdefault(experiment.source_model, []).append(experiment)
        self._by_source = {model: tuple(experiments) for model, experiments in by_source.items()}

    async def load_all(self) -> bool:
        """Reload every experiment and return whether the published snapshot changed."""
        with self._lock:
            self._generation += 1
            generation = self._generation

        rows = await self._store.list_settings()
        loaded: dict[str, ExperimentRecord] = {}
        invalid: dict[str, str] = {}
        for row in rows:
            experiment_id = id_from_setting_key(str(row["key"]))
            if experiment_id is None:
                continue
            try:
                experiment = decode_experiment(row.get("value"))
                if experiment.experiment_id != experiment_id:
                    _fail(f"the row holds experiment {experiment.experiment_id!r}")
            except ValueError as exc:
                invalid[experiment_id] = str(exc)
                continue
            loaded[experiment_id] = ExperimentRecord(
                experiment=experiment,
                updated_at=row.get("updated_at"),
                updated_by=row.get("updated_by"),
            )

        with self._lock:
            if generation != self._generation:
                return False
            newly_invalid = {
                experiment_id: reason
                for experiment_id, reason in invalid.items()
                if self._invalid.get(experiment_id) != reason
            }
            changed = loaded != self._records or invalid != self._invalid
            self._records = loaded
            self._invalid = invalid
            self._reindex()
            self._loaded_at = self._clock()
        for experiment_id, reason in sorted(newly_invalid.items()):
            logger.warning(
                "Experiment %s is unreadable and will not run: %s", experiment_id, reason
            )
        return changed

    def ready(self) -> bool:
        """Whether a reload succeeded within :data:`STALE_AFTER_SECONDS`."""
        with self._lock:
            loaded_at = self._loaded_at
        return loaded_at is not None and self._clock() - loaded_at <= STALE_AFTER_SECONDS

    def experiments_for_model(self, model_id: str, *, now: datetime) -> tuple[Experiment, ...]:
        """The running, unexpired experiments copying *model_id*'s requests, by experiment id.

        Empty while the snapshot is stale.
        """
        if not self.ready():
            return ()
        with self._lock:
            experiments = self._by_source.get(model_id, ())
        return tuple(experiment for experiment in experiments if experiment.expires_at > now)

    def get_record(self, experiment_id: str) -> ExperimentRecord | None:
        """The experiment stored as *experiment_id*, with its row's audit fields."""
        with self._lock:
            return self._records.get(experiment_id)

    def list_records(self) -> dict[str, ExperimentRecord]:
        """A copy of every readable experiment."""
        with self._lock:
            return dict(self._records)

    def invalid_records(self) -> dict[str, str]:
        """Every unreadable experiment, with why it could not be read."""
        with self._lock:
            return dict(self._invalid)

    def write_token(self) -> int:
        """Mark the start of an admin write, for :meth:`set_experiment`'s ``token``."""
        with self._lock:
            return self._generation

    def set_experiment(
        self,
        experiment: Experiment,
        *,
        updated_at: datetime | None = None,
        updated_by: str | None = None,
        token: int | None = None,
    ) -> None:
        """Publish an experiment after a successful admin write.

        Ignored when the experiment was dropped locally since ``token`` (taken before
        the write began), or when a newer version of the same experiment is already
        published. A reload settles what either leaves out.
        """
        with self._lock:
            if token is not None and self._cleared.get(experiment.experiment_id, -1) > token:
                return
            held = self._records.get(experiment.experiment_id)
            if (
                held is not None
                and held.experiment.created_at == experiment.created_at
                and held.experiment.version > experiment.version
            ):
                return
            self._generation += 1
            records = dict(self._records)
            records[experiment.experiment_id] = ExperimentRecord(
                experiment=experiment, updated_at=updated_at, updated_by=updated_by
            )
            self._records = records
            self._invalid = {
                k: v for k, v in self._invalid.items() if k != experiment.experiment_id
            }
            self._reindex()

    def clear_experiment(self, experiment_id: str) -> None:
        """Drop an experiment after an admin delete, or a write whose outcome is unknown."""
        with self._lock:
            self._generation += 1
            self._cleared[experiment_id] = self._generation
            if experiment_id in self._records or experiment_id in self._invalid:
                self._records = {k: v for k, v in self._records.items() if k != experiment_id}
                self._invalid = {k: v for k, v in self._invalid.items() if k != experiment_id}
                self._reindex()

    async def stored_experiment_ids(self) -> set[str] | None:
        """Every experiment id with a row, readable or not; None when the rows cannot be read."""
        try:
            rows = await self._store.list_settings()
        except Exception:
            logger.warning("Could not list the stored experiments", exc_info=True)
            return None
        ids = (id_from_setting_key(str(row["key"])) for row in rows)
        return {experiment_id for experiment_id in ids if experiment_id is not None}


def running_experiments_by_source(
    experiments: Iterable[Experiment], *, now: datetime
) -> Mapping[str, list[str]]:
    """The ids of the running, unexpired experiments of each source model."""
    by_source: dict[str, list[str]] = {}
    for experiment in experiments:
        if inactive_reason(experiment, now) is None:
            by_source.setdefault(experiment.source_model, []).append(experiment.experiment_id)
    return by_source
