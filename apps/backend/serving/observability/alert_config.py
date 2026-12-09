"""Alert document schemas and reference expansion, with an explicit legacy file reader."""

from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from serving.config.app_config import config_value
from serving.config.app_config_registry import static_entry

log = logging.getLogger(__name__)

_ENV_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}")


def _registered_default(name: str) -> str | None:
    """Return the registered default of a static setting, the value the console reports unset."""
    entry = static_entry(name)
    return entry.default if entry is not None and entry.default else None


def _expand_env(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} in strings.

    A variable resolves through ``config_value`` (the stored setting, then the
    environment), then the inline ``:-default``, then the registered default of
    a static setting that has one, and else to ``""``.
    """
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            name, inline_default = m.group(1), m.group(2)
            resolved = config_value(name)
            if resolved is None:
                resolved = (
                    inline_default if inline_default is not None else _registered_default(name)
                )
            return resolved or ""

        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


class RateRule(BaseModel):
    """Sliding-window percentage rule (e.g., failed-request rate)."""

    enabled: bool = True
    window_sec: int = 300
    threshold_pct: float = 5.0
    min_samples: int = 50
    cooldown_sec: int = 900


class CountRule(BaseModel):
    """Sliding-window count rule (e.g., auth failure spike)."""

    enabled: bool = True
    window_sec: int = 60
    threshold_count: int = 50
    cooldown_sec: int = 600


class AuthFailureSpikeConfig(CountRule):
    """Config for ``AuthFailureSpikeRule``, which is off unless asked for.

    Auth failures are internet background noise — scanners and bots retrying
    bad keys — so a spike names nothing an operator can act on. The per-IP
    blocklist (``utils/auth_failure_blocklist.py``) already refuses a repeat
    offender without anyone being paged. Only the *page* is off: every
    ``auth_failure`` log record is still emitted at the auth sites in
    ``servers/auth.py``, so an investigation loses no evidence.

    The ``enabled`` default lives here rather than on the field's
    ``default_factory`` because a factory only runs when the key is absent
    altogether. A deployment tuning just the threshold —

    .. code-block:: yaml

        rules:
          auth_failure_spike:
            threshold_count: 100

    — has pydantic build this model from that mapping, and would have
    inherited ``CountRule``'s ``enabled: True`` and quietly resumed paging.
    Overriding the default on the model makes an explicit ``enabled: true``
    the only way to turn the page back on.
    """

    enabled: bool = False


class AuthIpBlockedConfig(CountRule):
    """Config for ``AuthIpBlockedRule``, which pages when the gateway blocks a source.

    The companion to ``AuthFailureSpikeConfig``, and **on** where that one is
    off, because the two describe different things. A spike of bad keys is
    internet background noise. The blocklist actually *refusing* a source is a
    discrete decision the gateway made, at a threshold high enough
    (``auth_failure_block_threshold``, 200/day by default) that scanners rarely
    reach it -- and it names an address an operator can act on.

    It matters most when the blocked source turns out to be the deployment's
    own: a monitor, a CI job, or a service account whose credential went stale
    keeps retrying, crosses the threshold, and is then refused at
    ``servers/auth.py`` *before* its key is read, so repairing the credential
    does not bring it back inside the block window. Without this rule the first
    symptom is whatever that caller was responsible for going quiet.

    ``threshold_count: 1`` -- the default -- means any single block pages, which
    is the point. Counting over ``window_sec`` rather than firing per address
    keeps a scanner wave to one incident instead of a firing and a recovery per
    bucket. Note what ``cooldown_sec`` then implies: only the first breach
    message in that hour is delivered, so it names the block that opened the
    incident and points at ``GET /admin/auth-blocks`` for the live list, rather
    than carrying a total. Raise ``threshold_count`` to page only once a window
    holds that many blocks; set ``enabled: false`` to go back to the log record
    alone.
    """

    window_sec: int = 300
    threshold_count: int = 1
    cooldown_sec: int = 3600


class PendingPrefixCacheLeakConfig(BaseModel):
    """Config for ``PendingPrefixCacheLeakRule``.

    Fires when the number of ``routewise_prefix_cache_entry_evicted`` events
    seen over ``window_sec`` exceeds ``threshold_count``. Indicates that
    pending RouteWise prefix-cache state is not being consumed before its
    lifetime or capacity bound is reached.
    """

    enabled: bool = True
    window_sec: int = 600
    threshold_count: int = 20
    cooldown_sec: int = 3600


class LatencyRule(BaseModel):
    """Sliding-window latency rule with per-key overrides."""

    enabled: bool = True
    window_sec: int = 600
    threshold_ms: int = 30000
    min_samples: int = 30
    cooldown_sec: int = 1800
    overrides: dict[str, dict[str, int]] = Field(default_factory=dict)


class TrackedTaskFailureRateConfig(BaseModel):
    """Config for TrackedTaskFailureRateRule.

    Fires when per-task-name failure rate over ``window_sec`` exceeds
    ``threshold_pct`` and at least ``min_samples`` completions are observed.
    """

    enabled: bool = True
    window_sec: int = 300
    threshold_pct: float = 5.0
    min_samples: int = 50
    cooldown_sec: int = 1800


class RequestLogQueueSaturationConfig(BaseModel):
    """Config for ``RequestLogQueueSaturationRule``.

    Fires when at least ``threshold_count`` ``request_log_queue_saturated``
    events arrive within ``window_sec``. The producer emits that warning on the
    first dropped row, every 100th drop, and at least once per 60 seconds while
    drops continue, so this counts loss *events*, not lost rows; the warning
    carries the cumulative ``dropped_total`` for the card. The default threshold
    of 1 means the first observed loss pages, matching ``AuthIpBlockedConfig``:
    there is no background rate of discarded report rows to tolerate.

    The emit cadence plus ``cooldown_sec`` bound a sustained database stall to
    one page per cooldown. Set ``enabled: false`` to keep only the log record;
    no existing configuration key changes meaning.
    """

    enabled: bool = True
    window_sec: int = 600
    threshold_count: int = 1
    cooldown_sec: int = 1800


class ClientErrorBurstConfig(BaseModel):
    """Config for ``ClientErrorBurstRule``.

    Fires when more than ``threshold_count`` ``client_error_skip_breaker``
    events arrive within ``window_sec``. That event is the line
    ``EndpointHealth.record_failure`` (``routing/endpoint_health.py``) logs on
    its way *past* the circuit breaker: a 4xx that is not 408/429 is a malformed
    request, not evidence the endpoint is sick, so it is deliberately not
    counted against the breaker.

    That exemption is the right call and it is exactly why this rule has to
    exist. Every other rule is blind to a sustained relayed-4xx storm:
    ``fivexx_rate`` because a 400 is not a 5xx, ``failed_request_rate`` because
    a percentage threshold at ``min_samples`` needs far more failure than one
    wedged client produces, and ``circuit_open`` because these never reach the
    breaker at all. A single conversation carrying a poisoned historical tool
    call, replayed every turn, produced 306 user-visible failures over 14 days
    here and paged nobody.

    A **count**, not a percentage, for the same reason ``AuthIpBlockedConfig``
    counts: the symptom is a small absolute number of failures that never moves
    the denominator. ``threshold_count`` is how many are tolerated -- strictly
    more than it in one window is a breach, matching
    ``PendingPrefixCacheLeakConfig`` and ``AuthFailureSpikeConfig``.

    **On by default.** Unlike ``auth_failure_spike`` -- anonymous scanner noise
    with nothing to act on -- every event counted here is a request that was
    authenticated, routed, and then failed in front of a user, and the card
    names the endpoint and status to go and look at. The alerting framework as
    a whole is still off unless a deployment sets ``ALERTS_ENABLED`` /
    ``SLACK_ALERTS_WEBHOOK_URL``, so "on" here only affects a deployment that
    has already asked to be paged; with ``cooldown_sec`` at an hour the
    worst case for a noisy deployment is one message per hour.

    ``min_distinct_callers`` is how many callers the window's events must come
    from, counted by the opaque ``caller`` the event carries (one per API key,
    grant, or anonymous address). The default of 1 pages on one caller's burst,
    which is the poisoned-conversation case above -- and which also lets any one
    key, a free one included, page once per cooldown by sending malformed
    requests. A deployment that hands out keys to the public and would rather
    not be paged by one of them sets it to 2 or more, and then learns of a
    single caller's loop only from the logs.
    """

    enabled: bool = True
    window_sec: int = 600
    threshold_count: int = 12
    cooldown_sec: int = 3600
    min_distinct_callers: int = Field(default=1, ge=1)


class KeyPoolExhaustionBurstConfig(BaseModel):
    """Config for ``KeyPoolExhaustionBurstRule``, counted **per endpoint**.

    Fires when more than ``threshold_count`` ``key_pool_exhausted_skip_breaker``
    events arrive for one endpoint within ``window_sec``; each endpoint has its
    own incident and its own ``cooldown_sec``. With breaker exemption restored, this
    is the alerting surface for provider-wide key exhaustion: upstream 402/403
    responses are also breaker-exempt, so neither the original auth failures nor
    their local exhaustion echo can open the circuit.
    """

    enabled: bool = True
    window_sec: int = 600
    threshold_count: int = 12
    cooldown_sec: int = 3600


class StreamFailureRateConfig(BaseModel):
    """Config for ``StreamFailureRateRule``, counted **per model**.

    Fires when more than ``threshold_count`` ``stream_failed`` events arrive for
    one model within ``window_sec``. Window and cooldown are per model, like the
    per-provider and per-task rules.

    **``threshold_count``, not ``threshold_pct``, despite the ``_rate`` suffix
    that ``failed_request_rate`` and ``fivexx_rate`` use for percentages.** This
    is deliberate, and must not be "fixed": the ``Stream failed for model=``
    record carries no denominator. Nothing in that codepath counts the streams
    that *finished*, so a percentage would be computed against a number the rule
    cannot see -- an unseeable denominator gives a threshold that reads precise
    and can never fire. Counting what actually happened is the honest version.
    The overlay YAML sets ``threshold_count``; implementing ``threshold_pct``
    here would leave that key ignored and the rule running on a default nobody
    chose.

    A threshold as low as 8 is safe because client disconnects and
    ``TimeoutMiddleware`` deadlines never reach this log line: both arrive as
    ``asyncio.CancelledError`` / ``GeneratorExit``, which are ``BaseException``
    subclasses, so they skip the ``except Exception`` handler in
    ``servers/routers/completions_stream.py`` that emits the event and land in
    the ``_finalize_cancelled`` handler below it instead. Eight of these in ten
    minutes for one model are eight real mid-stream failures a user saw.

    **On by default**, for the same reasons as ``ClientErrorBurstConfig``.
    """

    enabled: bool = True
    window_sec: int = 600
    threshold_count: int = 8
    cooldown_sec: int = 3600


class OutboundDeliveryConfig(BaseModel):
    """Alert when the gateway's email or SMS stops reaching people.

    A failed send is returned to its caller, not raised: no request fails, no
    task fails, and nothing but an error line in the log says so. A provider
    that refuses the gateway's credentials therefore fails every verification,
    password-reset and approval message -- and every sign-in that waits for
    one -- while signups and logins keep answering 200.

    The rule reads the ``outbound_delivery`` record each send reports
    (``serving.utils.delivery.report_delivery``), per channel and transport.
    A failure of the transport's settings (missing, revoked or refused
    credentials, an account or sender the provider will not use) opens the
    alert at once, since nothing goes out until an administrator acts; any
    other failure opens it at ``consecutive_failures`` in a row. While it stays
    open each further failure is a repeat, paged at most every
    ``cooldown_sec``. A delivered message, or one refused for its address alone
    (a bounce, a suppressed recipient: the provider took the request), starts
    the close, announced once ``settle_sec`` pass without another breach.

    **On by default**: it costs nothing until a send fails, and the failure it
    reports otherwise goes unnoticed for as long as nobody reads the log.
    """

    enabled: bool = True
    consecutive_failures: int = Field(default=3, ge=1)
    cooldown_sec: int = 3600
    settle_sec: float = Field(default=300.0, ge=0)


class Rules(BaseModel):
    """Container for log-stream rules."""

    failed_request_rate: RateRule = Field(default_factory=RateRule)
    fivexx_rate: RateRule = Field(default_factory=lambda: RateRule(threshold_pct=2.0))
    p95_latency_per_provider: LatencyRule = Field(default_factory=LatencyRule)
    # Off unless a deployment sets ``enabled: true`` under
    # ``rules.auth_failure_spike``; see AuthFailureSpikeConfig for why, and for
    # why the default sits on that model rather than on this factory.
    auth_failure_spike: AuthFailureSpikeConfig = Field(default_factory=AuthFailureSpikeConfig)
    # On by default, unlike auth_failure_spike above: this fires on the block
    # itself, not on the failures leading to it. See AuthIpBlockedConfig.
    auth_ip_blocked: AuthIpBlockedConfig = Field(default_factory=AuthIpBlockedConfig)
    prefix_cache_pending_leak: PendingPrefixCacheLeakConfig = Field(
        default_factory=PendingPrefixCacheLeakConfig
    )
    tracked_task_failure_rate: TrackedTaskFailureRateConfig = Field(
        default_factory=TrackedTaskFailureRateConfig
    )
    # On by default: any discarded api_logs row is a bounded report-data gap,
    # and the producer's own warning cadence keeps a stall from paging in a
    # storm. See RequestLogQueueSaturationConfig.
    request_log_queue_saturation: RequestLogQueueSaturationConfig = Field(
        default_factory=RequestLogQueueSaturationConfig
    )
    # Both on by default: these watch authenticated, routed requests that failed
    # in front of a user, and nothing else in this file can see either symptom.
    # See ClientErrorBurstConfig and StreamFailureRateConfig.
    client_error_burst: ClientErrorBurstConfig = Field(default_factory=ClientErrorBurstConfig)
    key_pool_exhaustion_burst: KeyPoolExhaustionBurstConfig = Field(
        default_factory=KeyPoolExhaustionBurstConfig
    )
    stream_failure_rate: StreamFailureRateConfig = Field(default_factory=StreamFailureRateConfig)
    # On by default: a failed email or SMS is returned, not raised, so nothing
    # else here sees it. See OutboundDeliveryConfig.
    outbound_delivery: OutboundDeliveryConfig = Field(default_factory=OutboundDeliveryConfig)


class StateChange(BaseModel):
    """State-change alert configuration.

    Read by ``serving.observability.state_alert_policy``, which the two state
    alert sites — the circuit breaker and the health route — consult on every
    page. ``enabled: false`` stops the page being raised at all;
    ``cooldown_sec`` is the spacing between repeats of one key's page.
    """

    enabled: bool = True
    cooldown_sec: int = 300


class CircuitOpenStateChange(StateChange):
    """Circuit-open page configuration.

    ``page_on_usage_limit`` narrows the inherited ``enabled`` to one trip cause.
    Turn it off where subscription plans running dry is routine: that page names
    nothing an operator can act on, and the breaker re-arms itself once the
    provider's window resets. Trips for every other reason still page — which is
    the difference from ``enabled: false``, which silences all of them.

    ``settle_sec`` is how long a circuit must stay closed before its incident
    closes and the recovery is posted. A partially failing endpoint closes on
    one success and reopens on the next failure, many times a minute under
    concurrent traffic; closing the incident on every such close made each cycle
    a new incident, with its own page and its own "Recovered" card. A reopen
    within the period is the same incident instead, so it repeats its page only
    at ``cooldown_sec``. ``0`` restores closing on the first success.
    """

    page_on_usage_limit: bool = True
    settle_sec: float = Field(default=120.0, ge=0)


class StateChanges(BaseModel):
    """Container for state-change alert configurations."""

    circuit_open: CircuitOpenStateChange = Field(default_factory=CircuitOpenStateChange)
    db_disconnect: StateChange = Field(default_factory=StateChange)


class UserOverrun(BaseModel):
    """User cost overrun ticker config."""

    enabled: bool = True
    check_interval_sec: int = 300
    cooldown_sec: int = 86400
    #: **Parsed, never consulted.** ``UserCostOverrunJob`` now measures spend
    #: against each account's own ``api_keys.quota_daily_cost_usd``, because
    #: that is the only limit anything enforces. A per-role threshold cannot
    #: express it: caps differ between keys of the same role, and the gate
    #: stops spending at the cap, so any role threshold above it is unreachable
    #: while one below it fires on users who were never refused anything.
    #:
    #: The field stays anyway, rather than being deleted: every deployment's
    #: ``alerts.yaml`` still sets it, and the value would then be swallowed by
    #: pydantic's default ``extra="ignore"`` — an operator would go on tuning a
    #: number that no longer exists, with nothing to tell them. Keeping it
    #: parsed and documented as inert is the honest version of that. Deleting
    #: it from a deployment's YAML is safe and changes nothing.
    thresholds_per_role: dict[str, float] = Field(
        default_factory=lambda: {
            "free": 5.0,
            "pro": 50.0,
            "internal": 500.0,
        }
    )


class ProviderHourlySpend(BaseModel):
    """Per-provider hourly spend ticker config."""

    enabled: bool = True
    check_interval_sec: int = 300
    cooldown_sec: int = 3600
    budgets: dict[str, float] = Field(default_factory=dict)


class CostSection(BaseModel):
    """Container for cost-related ticker configs."""

    user_overrun: UserOverrun = Field(default_factory=UserOverrun)
    provider_hourly_spend: ProviderHourlySpend = Field(default_factory=ProviderHourlySpend)


class AdminActivity(BaseModel):
    """The hourly administrator-activity monitor (``serving.admin.admin_activity_monitor``).

    **On by default**: it reads only administrators' sign-ins and audited
    actions, and pages at most twice an hour, and only when something
    happened. ``lookback_days`` is how far back an address counts as one an
    account has used: an administrator signing in from an address none of
    their sign-ins or actions came from in that time is reported.
    """

    enabled: bool = True
    lookback_days: int = Field(default=30, ge=1, le=365)


#: The alert categories the daily report can take over from paging.
ReportOnlyCategory = Literal["client_error", "concurrency", "credential"]


class DailyReport(BaseModel):
    """The daily alert report (``serving.admin.daily_alert_report``).

    **On by default.** Once a day, at ``hour_utc``, one card summarizes the
    alerts since the last report from alert history: the ones held back for it
    (``report_only``) and every other alert type, paged or not.

    ``report_only`` names the categories that are no longer paged one by one
    and appear only in the report (see
    :mod:`serving.observability.report_only`):

    * ``concurrency``: a provider circuit that opened because the upstream
      refused the gateway for too many concurrent requests.
    * ``credential``: an upstream refused the gateway's own credential
      (``upstream_auth``), a provider circuit opened because the credential
      was rejected or the account ran out of balance, and key-pool exhaustion
      bursts, which only those refusals cause.
    * ``client_error``: bursts of client errors relayed from upstreams
      (``client_error_burst``), which are mostly the callers' doing.

    A held alert has to be counted somewhere, so nothing is held while the
    report is off or alert history is not captured: those alerts then page as
    before. An empty ``report_only`` keeps every alert paging and the report
    still goes out.
    """

    enabled: bool = True
    hour_utc: int = Field(default=13, ge=0, le=23)
    report_only: list[ReportOnlyCategory] = Field(
        default_factory=lambda: ["client_error", "concurrency", "credential"]
    )


class AlertConfig(BaseModel):
    """Top-level alert config."""

    rules: Rules = Field(default_factory=Rules)
    state_changes: StateChanges = Field(default_factory=StateChanges)
    cost: CostSection = Field(default_factory=CostSection)
    admin_activity: AdminActivity = Field(default_factory=AdminActivity)
    daily_report: DailyReport = Field(default_factory=DailyReport)


def alert_config_from_data(raw: dict[str, Any]) -> AlertConfig:
    """Validate a parsed alert document using the existing setting-reference rules."""
    return AlertConfig.model_validate(_expand_env(raw))
