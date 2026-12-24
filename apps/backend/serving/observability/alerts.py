"""Alert delivery to the configured Slack or WeCom webhook.

Every backend alert passes through :func:`alert_slack`, which keeps the dedupe,
cooldown, snooze and recovery-ordering logic in one place. The channels
themselves sit behind :class:`AlertSink`: the configured webhook selects the
sink, and the message is rendered for its markup so Slack keeps its existing
mrkdwn and WeCom gets its own.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import enum
import functools
import logging
import platform
import socket
import threading
import time
import traceback
import weakref
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from urllib.parse import urlparse

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable


from serving.config.app_config import config_value
from serving.observability import alert_runtime, report_only
from serving.observability.alert_history import hooks as _history
from serving.observability.alert_history.capture import DeliveryOutcome
from serving.observability.alert_transitions import (
    ThresholdTransitionTracker,
)
from serving.observability.alert_types import ADMIN_ACTIVITY_ALERT_TYPES, alert_type_of
from serving.utils import context as req_ctx
from serving.utils.secret_urls import UrlRedaction, posting_to, url_redaction

log = logging.getLogger(__name__)

_HOST = socket.gethostname()
_DEDUPE_LOCK = asyncio.Lock()
_LAST_FIRED: dict[str, float] = defaultdict(float)
#: Keyed by dedupe key, each event fires when that key's send finishes. A
#: resolution waits on it instead of being dropped; see ``alert_slack``.
_IN_FLIGHT: dict[str, asyncio.Event] = {}

#: Consecutive failed *firing* deliveries per dedupe key, cleared by a success.
#: A count rather than a flag because the cooldown guard spends exactly one
#: free retry on it — see ``alert_slack``. Resolutions are not counted here:
#: they bypass the cooldown, so they never compete for that retry.
_FAILED_DELIVERIES: dict[str, int] = {}

#: Keys whose open incident has had a firing delivered. Written by
#: ``alert_slack`` and cleared when the incident closes; read only to tell an
#: incident the channel has seen apart from one a mute or snooze kept out of it.
_ANNOUNCED: set[str] = set()

#: Keys whose open incident an operator's silence has kept entirely out of the
#: channel: at least one firing was held back by a type mute, the global
#: snooze or the report-only policy, and none was delivered. Such an incident closes without a message —
#: see ``_closes_silently``. An incident announced before the silence began
#: never lands here, so its close is still posted.
_MUTED_UNANNOUNCED: set[str] = set()

#: How long a resolution waits for an in-flight send of the same key, and how
#: many times. Bounded so a hung sink cannot pin the caller — the alert path
#: runs on the request loop for the health checks.
_RESOLUTION_WAIT_SEC = 10.0
_RESOLUTION_WAIT_ATTEMPTS = 2

# Hostnames that always indicate a non-deployed (local/dev) gateway.
_LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"))


def _detect_ip() -> str:
    """Best-effort primary IPv4 of this host. Empty string when undetectable.

    Opens a UDP socket and inspects the local address chosen for an external
    route — this resolves the outbound interface without sending any packet.
    Falls back to a hostname lookup, then to an empty string.
    """
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        finally:
            sock.close()
    except Exception:
        try:
            return socket.gethostbyname(_HOST)
        except Exception:
            return ""


# Static host identity, resolved once off the event loop. ``socket.getfqdn()``
# may issue a blocking reverse-DNS lookup, so a background daemon thread warms
# this at import time; alerts that fire before it lands use non-blocking
# defaults rather than stalling the loop.
_STATIC_HOST_FACTS: tuple[str, str, str, str] | None = None


def _resolve_static_host_facts() -> None:
    global _STATIC_HOST_FACTS
    try:
        _STATIC_HOST_FACTS = (_HOST, socket.getfqdn(), _detect_ip(), platform.platform())
    except Exception:
        log.debug("static host-fact resolution failed", exc_info=True)


threading.Thread(target=_resolve_static_host_facts, name="alert-host-facts", daemon=True).start()


def _static_host_facts() -> tuple[str, str, str, str]:
    """Return resolved host identity, or non-blocking defaults if not yet ready."""
    facts = _STATIC_HOST_FACTS
    if facts is None:
        # platform.platform() and the cached hostname are cheap and never block.
        return _HOST, _HOST, "", platform.platform()
    return facts


def _base_url() -> tuple[str, bool]:
    """Resolve the gateway's public base URL and whether it was set explicitly.

    Prefers a per-call ``BASE_URL`` read (database row, then environment) so
    runtime changes are picked up, then falls back to settings. The boolean is
    ``True`` only when the value came from an explicit source (stored setting,
    env var or ``.env``) rather than the built-in field default — which is
    needed to tell a real production deploy apart from a local run that
    inherits the default URL.
    """
    env_url = config_value("BASE_URL")
    if env_url:
        return env_url, True
    try:
        from serving.config.settings import get_settings

        settings = get_settings()
        explicit = "base_url" in settings.model_fields_set
        if not explicit:
            # The built-in default is only a Settings fallback. Showing it in
            # alerts makes local/test gateways look like production.
            return "", False
        return (settings.base_url or ""), True
    except Exception:
        return "", False


def _detect_environment(base_url: str, *, explicit: bool) -> str:
    """Resolve the deployment environment for an alert.

    Honors an explicit ``DEPLOYMENT_ENV``/``ENVIRONMENT`` override, otherwise
    infers from the base URL host. ``explicit`` indicates whether ``base_url``
    was configured (vs the built-in default); an unconfigured base URL is
    treated as a local run rather than assumed to be production.
    """
    override = (config_value("DEPLOYMENT_ENV") or config_value("ENVIRONMENT") or "").strip()
    if override:
        return override
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        # Malformed base URL (e.g. an unclosed IPv6 literal). Never let a bad
        # config value abort the alert that is being formatted.
        return "unknown"
    if host in _LOCAL_HOSTS:
        return "local"
    if "staging" in host:
        return "staging"
    if not explicit or not host:
        # No configured base URL — almost certainly a local/dev process, not
        # production. Deployments set BASE_URL or DEPLOYMENT_ENV.
        return "local"
    # An explicitly configured public host is that operator's production. This
    # used to match one domain by name, which labelled every other deployment
    # "unknown" and put a distribution's hostname in upstream alerting logic.
    return "production"


def server_info() -> dict[str, str]:
    """Describe the gateway server emitting an alert.

    Combines static host identity (hostname, FQDN, IP, platform) with the
    current deployment environment and public base URL.
    """
    host, fqdn, ip, plat = _static_host_facts()
    base_url, explicit = _base_url()
    return {
        "hostname": host,
        "fqdn": fqdn,
        "ip": ip,
        "platform": plat,
        "base_url": base_url,
        "environment": _detect_environment(base_url, explicit=explicit),
    }


def _monotonic() -> float:
    return time.monotonic()


#: Tasks currently inside an alert call, with their nesting depth. Read by
#: alert history at shutdown, which waits (bounded) for every one of them —
#: request handlers, background alert tasks, scheduler jobs — before it seals.
_ACTIVE_CALLS: dict[asyncio.Task[Any], int] = {}


def _tracked(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Count the calling task as active for the duration of ``fn``."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        task = asyncio.current_task()
        if task is not None:
            _ACTIVE_CALLS[task] = _ACTIVE_CALLS.get(task, 0) + 1
        try:
            return await fn(*args, **kwargs)
        finally:
            if task is not None:
                depth = _ACTIVE_CALLS.get(task, 1) - 1
                if depth <= 0:
                    _ACTIVE_CALLS.pop(task, None)
                else:
                    _ACTIVE_CALLS[task] = depth

    return wrapper


def active_alert_tasks() -> set[asyncio.Task[Any]]:
    """Tasks inside :func:`alert_slack`, :func:`alert_on_transition` or the sweep."""
    return {task for task in _ACTIVE_CALLS if not task.done()}


def reset_dedupe_state() -> None:
    """Test helper — clears the in-memory dedupe state."""
    _LAST_FIRED.clear()
    _IN_FLIGHT.clear()
    _FAILED_DELIVERIES.clear()
    _ANNOUNCED.clear()
    _MUTED_UNANNOUNCED.clear()


class AlertSeverity(str, enum.Enum):  # noqa: UP042 -- StrEnum changes str()/format(); convert after review
    """Severity of an outgoing Slack alert."""

    CRITICAL = "critical"
    ERROR = "error"
    WARN = "warn"
    INFO = "info"


_EMOJI = {
    AlertSeverity.CRITICAL: "\U0001f6a8",  # rotating-light
    AlertSeverity.ERROR: "❌",  # cross-mark
    AlertSeverity.WARN: "⚠️",  # warning-sign
    AlertSeverity.INFO: "\u2139\ufe0f",  # information-source
}


def escape_slack_text(text: str) -> str:
    """Escape Slack mrkdwn control characters in untrusted text.

    Slack interprets ``<...>`` sequences specially (e.g. ``<!channel>`` pings a
    channel, ``<@U…>`` mentions a user). Any caller-controlled value that is
    interpolated into an alert must escape ``&``, ``<`` and ``>`` per Slack's
    guidelines so it renders literally instead of injecting mentions or links.
    ``&`` is escaped first to avoid double-encoding the others.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_wecom_text(text: str) -> str:
    """Neutralise mention and link syntax in WeCom markdown.

    WeCom renders ``<@userid>`` as a mention and ``[label](url)`` as a link,
    so caller-controlled text must not retain either syntax. Full-width
    variants are used rather than HTML entities because WeCom's markdown does
    not promise entity decoding; they display as the same characters while
    carrying no mention or link syntax.
    """
    return (
        text.replace("<", "\uff1c")
        .replace(">", "\uff1e")
        .replace("[", "\uff3b")
        .replace("]", "\uff3d")
    )


def _slack_bold(text: str) -> str:
    """Wrap ``text`` in Slack mrkdwn bold."""
    return f"*{text}*"


def _slack_italic(text: str) -> str:
    """Wrap ``text`` in Slack mrkdwn italics."""
    return f"_{text}_"


def _wecom_bold(text: str) -> str:
    """Wrap ``text`` in WeCom markdown bold."""
    return f"**{text}**"


def _plain_text(text: str) -> str:
    """Return ``text`` unchanged — WeCom has no italic marker here."""
    return text


#: Longest request id rendered into an alert. The value is whatever the client
#: sent, so it needs a bound: an id long enough to push the server block out of
#: Slack's message limit would cost the page the very fields an operator reads
#: first. Comfortably above the 24 hex characters the gateway generates itself.
_REQUEST_ID_MAX_LEN = 128


def _current_request_id() -> str | None:
    """Sanitised request id of the request being served, or ``None``.

    ``X-Request-ID`` is a *client-supplied* header that ``RequestIdMiddleware``
    propagates verbatim, so what lands in the request context is whatever the
    caller chose to send — not something the gateway generated. Treat it as
    hostile: collapse it to one line (a newline would otherwise let a caller
    forge bullets of their own in the card) and bound its length. Do not
    "simplify" either step away on the assumption that this is a hex token.

    Mrkdwn escaping is deliberately *not* done here. ``_format_message`` escapes
    every context value it renders, at that single choke point precisely so no
    producer can forget; escaping again would double-encode an ``&`` in the id.
    ``endpoint_health._format_affected_callers`` leaves it alone for the same
    reason. The escape still has to happen — an id of ``<!channel>`` would
    otherwise ping the alert channel on the caller's behalf — it just happens
    once, there.

    ``None`` outside a request — the rules engine, the failed-request alerter
    and the stale sweep all alert from background tasks with no request context,
    and an alert about aggregate behaviour has no single request to point at.
    """
    value = req_ctx.get().get("request_id")
    if not isinstance(value, str):
        return None
    # Same idiom as ``endpoint_health._detail_str``.
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    return cleaned[:_REQUEST_ID_MAX_LEN]


def _format_message(
    severity: AlertSeverity,
    title: str,
    context: dict[str, Any],
    status: Literal["firing", "resolved"] = "firing",
    *,
    bold: Callable[[str], str] = _slack_bold,
    italic: Callable[[str], str] = _slack_italic,
    escape: Callable[[str], str] = escape_slack_text,
) -> str:
    """Render an alert as channel markdown.

    The content and line order are shared by both sinks; only the markup and
    escaping differ. Slack is the default so existing callers keep the exact
    mrkdwn they produced before. ``bold`` wraps emphasis, ``italic`` styles the
    timestamp line (identity for a channel without italics), and ``escape``
    neutralises caller-controlled context values.
    """
    ts = dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    info = server_info()
    # Titles are written as breach statements ("Provider circuit opened"), so a
    # resolution rendered with the breach's own severity emoji is indis-
    # tinguishable from the outage. The webhook carries only this text, so the
    # recovery has to be said in it.
    safe_title = escape(title)
    heading = (
        f"{_EMOJI[severity]} {bold(safe_title)}"
        if status == "firing"
        else f"✅ {bold('Recovered:')} {safe_title}"
    )
    lines = [heading, italic(f"{ts} · {info['environment']}")]
    if context:
        lines.append("")
        for k, v in context.items():
            label = k.replace("_", " ").title()
            # Escaped here rather than at each call site. Context now routinely
            # carries text the *caller being alerted about* chose — a client IP
            # taken from a spoofable ``X-Forwarded-For`` hop, a request path, the
            # first characters of a presented key — and one rule forgetting to
            # escape is all it takes to let a scanner post ``<!channel>`` into the
            # alert channel. Doing it in the single place every alert passes
            # through means a new rule cannot reintroduce that.
            lines.append(f"• {bold(f'{label}:')} {escape(str(v))}")
    lines.append("")
    lines.append(bold("Server"))
    host_line = f"{info['hostname']} ({info['ip']})" if info["ip"] else info["hostname"]
    lines.append(f"• {bold('Host:')} {host_line}")
    if info["fqdn"] and info["fqdn"] != info["hostname"]:
        lines.append(f"• {bold('FQDN:')} {info['fqdn']}")
    if info["platform"]:
        lines.append(f"• {bold('Platform:')} {info['platform']}")
    if info["base_url"]:
        lines.append(f"• {bold('Base URL:')} {info['base_url']}")
    return "\n".join(lines)


def redact_webhook_urls(text: str) -> str:
    """Scrub every configured alert webhook URL out of ``text``, for a log line.

    A webhook URL is the credential itself, and an exception raised around a
    post can quote it: an HTTP client's error names the request URL (an
    aiohttp ``ClientResponseError`` does in its repr). :func:`_post_json`
    scrubs the URL it holds from its own lines. This is for a line rendered
    further away -- a post that raised past the sender, a shutdown flush -- and
    scrubs each webhook the ``alerts.runtime`` group configures, in every
    spelling :func:`serving.utils.secret_urls.url_redaction` knows, leaving the
    host and a fingerprint.
    """
    try:
        config = alert_runtime.current()
        urls = {
            config.slack_alerts_webhook_url.strip(),
            config.slack_webhook_url.strip(),
            config.wecom_alerts_webhook_url.strip(),
        }
    except Exception:
        # Nothing to match against: say nothing rather than risk the secret.
        return "[withheld: the alert channel configuration could not be read]"
    # Longest first, so a URL that extends another is not cut by the shorter one.
    for url in sorted(urls, key=len, reverse=True):
        if url:
            text = url_redaction(url).scrub(text)
    return text


async def _post_json(
    webhook_url: str,
    payload: dict[str, Any],
    *,
    channel: str,
    dedupe_key: str = "",
) -> tuple[httpx.Response | None, str, UrlRedaction]:
    """POST ``payload`` to ``webhook_url`` and return ``(response, failure_key, redaction)``.

    The shared half of the two senders: the request, the non-2xx check and the
    transport-failure line. ``failure_key`` is ``""`` when the post got a 2xx,
    the status string for a refusal, and ``"exception"`` for a transport error.
    The response is returned so a channel that reports application failures over
    a 2xx (WeCom's ``errcode``) can finish the decision itself, and the
    ``redaction`` so it can name the sink without re-deriving the hash.

    ``webhook_url`` is deliberately never logged. It is a bearer credential —
    whoever holds it can post to the channel — and this line exists to be read
    by people who do not need it. The post runs inside :func:`posting_to` and
    every line about it — httpx's own included — names the sink as
    ``scheme://host/#<fingerprint>`` instead.
    """
    with posting_to(webhook_url) as redaction:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(webhook_url, json=payload)
        except Exception as exc:
            # A connection that was never made sent nothing; anything later
            # (a read timeout, a reset) may have delivered the message.
            _history.note_delivery(
                "not_sent"
                if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout)
                else "unknown",
                error_code=f"transport:{type(exc).__name__.lower()}"[:100],
            )
            # Rendered and scrubbed here rather than handed to ``log.exception``:
            # a transport that words its error in terms of the request puts the
            # URL in the traceback, and the traceback is formatted inside the
            # handler, long after the last point at which the whole string is in
            # our hands.
            log.error(
                "%s webhook post failed: alert=%s sink=%s\n%s",
                channel,
                dedupe_key or "-",
                redaction.display,
                redaction.scrub(traceback.format_exc()),
            )
            return None, "exception", redaction
        if 200 <= resp.status_code < 300:
            _history.note_delivery("accepted", status=resp.status_code)
            return resp, "", redaction
        failure_key = str(resp.status_code)
        _history.note_delivery(
            "rejected", error_code=f"http_{resp.status_code}", status=resp.status_code
        )
        # A refusal raises nothing, so without this line a webhook that had been
        # revoked failed in complete silence: it answered every post with 404,
        # the caller saw a bare ``False``, and the sole trace was httpx's INFO
        # line for the request, which nobody greps. Two weeks of alerts went
        # that way.
        log.warning(
            "%s webhook post rejected: status=%s alert=%s sink=%s",
            channel,
            resp.status_code,
            dedupe_key or "-",
            redaction.display,
        )
        return resp, failure_key, redaction


async def _post_to_slack(webhook_url: str, message: str, *, dedupe_key: str = "") -> bool:
    """Post ``{"text": message}`` to Slack incoming webhook. Returns True on 2xx."""
    _, failure_key, _ = await _post_json(
        webhook_url,
        {"text": message},
        channel="slack",
        dedupe_key=dedupe_key,
    )
    return not failure_key


#: WeCom caps ``markdown.content`` at 4096 bytes. A longer body is rejected
#: outright, so the message is cut rather than the alert being lost.
_WECOM_CONTENT_LIMIT_BYTES = 4096
_WECOM_ELLIPSIS = "…"


def _truncate_utf8(text: str, limit: int = _WECOM_CONTENT_LIMIT_BYTES) -> str:
    """Return ``text`` cut to at most ``limit`` UTF-8 bytes.

    An overlong value is cut on a character boundary and gets an ellipsis,
    which is counted inside the limit so the result is still sendable. Decoding
    with ``errors="ignore"`` drops only the partial character at the cut.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    budget = max(0, limit - len(_WECOM_ELLIPSIS.encode("utf-8")))
    return encoded[:budget].decode("utf-8", errors="ignore") + _WECOM_ELLIPSIS


def _fit_wecom_card(message: str) -> str:
    """Return ``message`` within WeCom's limit, saying how many of its lines are cut.

    The last detail, which counts what a long card does not list, and the server
    block stay: the lines before them are cut, from the end. A message whose
    last detail is itself long is cut at its end.
    """
    if len(message.encode("utf-8")) <= _WECOM_CONTENT_LIMIT_BYTES:
        return message
    details, _, server = message.rpartition("\n\n")
    details, _, last = details.rpartition("\n")

    def card(start: str) -> str:
        cut = details.count("\n") - start.count("\n") + 1
        return f"{start}\n• {_wecom_bold('Lines Cut To Fit:')} {cut}\n{last}\n\n{server}"

    room = _WECOM_CONTENT_LIMIT_BYTES - len(card("").encode("utf-8"))
    if room < _WECOM_CONTENT_LIMIT_BYTES // 2:
        return _truncate_utf8(message)
    return card(_truncate_utf8(details, room))


async def _post_to_wecom(webhook_url: str, message: str, *, dedupe_key: str = "") -> bool:
    """Post a WeCom group-bot markdown message. Returns True only on success.

    WeCom answers transport failures and application failures differently: a
    refused request is a non-2xx, while a rejected bot/key or a throttled robot
    is a 2xx whose JSON ``errcode`` is non-zero. The request half is shared with
    the Slack sender; only the body check below is WeCom's own.
    """
    payload = {"msgtype": "markdown", "markdown": {"content": _fit_wecom_card(message)}}
    resp, failure_key, redaction = await _post_json(
        webhook_url,
        payload,
        channel="wecom",
        dedupe_key=dedupe_key,
    )
    if failure_key or resp is None:
        return False
    sink = redaction.display
    try:
        body = resp.json()
    except Exception:
        _history.note_delivery("unknown", error_code="wecom_non_json", status=resp.status_code)
        log.warning(
            "wecom webhook post rejected: non-JSON response alert=%s sink=%s",
            dedupe_key or "-",
            sink,
        )
        return False
    errcode = body.get("errcode") if isinstance(body, dict) else None
    # Only an integer zero confirms delivery. Missing, null or non-integer: the
    # response cannot confirm delivery, so it is a failure rather than a success.
    if isinstance(errcode, int) and not isinstance(errcode, bool) and errcode == 0:
        _history.note_delivery("accepted", status=resp.status_code)
        return True
    if isinstance(errcode, int) and not isinstance(errcode, bool):
        _history.note_delivery(
            "rejected", error_code=f"wecom_errcode_{errcode}"[:100], status=resp.status_code
        )
    else:
        _history.note_delivery(
            "unknown", error_code="wecom_errcode_missing", status=resp.status_code
        )
    log.warning(
        "wecom webhook post rejected: errcode=%s alert=%s sink=%s",
        errcode,
        dedupe_key or "-",
        sink,
    )
    return False


@runtime_checkable
class AlertSink(Protocol):
    """One outbound alert channel."""

    name: str

    def render(
        self,
        severity: AlertSeverity,
        title: str,
        context: dict[str, Any],
        status: Literal["firing", "resolved"] = "firing",
    ) -> str:
        """Render one alert in the channel's markup."""
        ...

    async def post(self, message: str, *, dedupe_key: str) -> bool:
        """Deliver a message."""
        ...


async def post_detailed(sink: AlertSink, message: str, *, dedupe_key: str) -> DeliveryOutcome:
    """Deliver through ``sink`` and say what happened.

    ``DeliveryOutcome.accepted`` is exactly the bool :meth:`AlertSink.post`
    returns, so a caller converting back gets the old contract unchanged. A
    sink without a ``post_detailed`` of its own is wrapped.
    """
    detailed = getattr(sink, "post_detailed", None)
    if detailed is not None:
        return await detailed(message, dedupe_key=dedupe_key)
    return await _history.post_detailed(sink, message, dedupe_key=dedupe_key)


@dataclass(frozen=True)
class SlackSink:
    """Slack incoming-webhook channel."""

    webhook_url: str
    name: str = field(default="slack", init=False)

    def render(
        self,
        severity: AlertSeverity,
        title: str,
        context: dict[str, Any],
        status: Literal["firing", "resolved"] = "firing",
    ) -> str:
        """Render the alert as Slack mrkdwn, exactly as before this abstraction."""
        return _format_message(
            severity,
            title,
            context,
            status,
            bold=_slack_bold,
            italic=_slack_italic,
            escape=escape_slack_text,
        )

    async def post(self, message: str, *, dedupe_key: str) -> bool:
        """Post ``{"text": message}`` to this webhook."""
        return await _post_to_slack(self.webhook_url, message, dedupe_key=dedupe_key)

    async def post_detailed(self, message: str, *, dedupe_key: str) -> DeliveryOutcome:
        """Post, and report accepted / rejected / not_sent / unknown."""
        return await _history.post_detailed(self, message, dedupe_key=dedupe_key)


@dataclass(frozen=True)
class WeComSink:
    """WeCom group-bot webhook channel."""

    webhook_url: str
    name: str = field(default="wecom", init=False)

    def render(
        self,
        severity: AlertSeverity,
        title: str,
        context: dict[str, Any],
        status: Literal["firing", "resolved"] = "firing",
    ) -> str:
        """Render the alert as WeCom markdown: bold, no italics, brackets neutralised."""
        return _format_message(
            severity,
            title,
            context,
            status,
            bold=_wecom_bold,
            italic=_plain_text,
            escape=escape_wecom_text,
        )

    async def post(self, message: str, *, dedupe_key: str) -> bool:
        """Post a markdown card to this webhook."""
        return await _post_to_wecom(self.webhook_url, message, dedupe_key=dedupe_key)

    async def post_detailed(self, message: str, *, dedupe_key: str) -> DeliveryOutcome:
        """Post, and report accepted / rejected / not_sent / unknown."""
        return await _history.post_detailed(self, message, dedupe_key=dedupe_key)


def configured_sink() -> AlertSink | None:
    """Return the one channel selected by the configured webhooks, or ``None``.

    A deployment alerts through exactly one channel. Slack keeps its existing
    ``SLACK_ALERTS_WEBHOOK_URL`` then ``SLACK_WEBHOOK_URL`` resolution; WeCom
    is selected by ``WECOM_ALERTS_WEBHOOK_URL``. Configuring both is invalid
    (:meth:`serving.config.settings.Settings.broken_rules` rejects it), so this
    raises instead of fanning out. A blank value — whitespace only — is no
    channel, the same rule the failed-request alerter and bootstrap use, so a
    ``" "`` webhook cannot select a channel that can never deliver.

    The channel comes from the ``alerts.runtime`` configuration in force
    (:mod:`serving.observability.alert_runtime`): validated as one value, the
    Slack fallback included, and replaced only as a whole. Each call takes the
    configuration in force at that moment, so a recovery, or a retry of one,
    goes to the channel configured then rather than the one its incident
    opened on.
    """
    return alert_runtime.current().sink()


async def _type_muted(key: str) -> bool:
    """Whether an admin has muted the alert type ``key`` belongs to. Never raises.

    Fails open, like the snooze lookup: a mute that cannot be read mutes
    nothing, because the cost of that is one alert someone wanted silenced and
    the cost of the reverse is an outage nobody hears about.
    """
    try:
        from serving.observability.alert_mutes import is_alert_type_muted

        return await is_alert_type_muted(alert_type_of(key))
    except Exception:
        log.debug("alert mute check failed; sending alert", exc_info=True)
        return False


def _held_category(key: str, context: Any) -> str | None:
    """The report-only category a firing on ``key`` is held under, or None. Never raises.

    Nothing is held while alert history is not captured: the report is read from
    it, so a held alert would be counted nowhere. Fails open, like the mute: an
    alert that cannot be judged is sent.
    """
    try:
        if _history.active() is None:
            return None
        return report_only.held_category(key, context if isinstance(context, dict) else None)
    except Exception:
        log.debug("report-only check failed; sending alert", exc_info=True)
        return None


async def _wait_for_in_flight(key: str) -> bool:
    """Wait, within the resolution bound, for a send already running on ``key`` to finish.

    True once none is; False if the bound ran out with one still running.
    """
    for _ in range(_RESOLUTION_WAIT_ATTEMPTS):
        async with _DEDUPE_LOCK:
            done = _IN_FLIGHT.get(key)
        if done is None:
            return True
        try:
            await asyncio.wait_for(done.wait(), timeout=_RESOLUTION_WAIT_SEC)
        except TimeoutError:
            # Keep waiting up to the attempt bound. A firing send that tries the
            # relay and then falls back to the webhook takes both timeouts, so
            # giving up on the first would drop exactly the resolution this
            # wait exists to save.
            continue
    return key not in _IN_FLIGHT


@_tracked
async def alert_slack(
    severity: AlertSeverity,
    title: str,
    context: dict[str, Any] | Callable[[], dict[str, Any]],
    *,
    dedupe_key: str | None = None,
    cooldown_sec: int = 300,
    status: Literal["firing", "resolved"] = "firing",
    history_episode: str | None = None,
    fence: Callable[[], bool] | None = None,
) -> bool:
    """Send an alert to the one configured channel.

    Returns True if the channel accepted the message, False otherwise.

    ``context`` may be a callable that builds the detail: it is called only
    once the send has been admitted and is about to be rendered, so a breach
    suppressed by the cooldown or anything else costs no card.

    ``fence``, when given, is checked at the send's admission — synchronously,
    right before the in-flight marker is registered — and again after the mute
    and snooze lookups, right before the message is rendered and posted. A
    false answer at either point drops the send without touching the
    cooldown: the evaluation that asked for it was made under a configuration
    that has since been replaced. The channel is read again at admission, so
    the send uses the configuration in force when it was admitted. A post
    already under way finishes on the channel it started with.

    ``history_episode`` names the alert-history episode a *resolution* belongs
    to; the callers in this module pass it, because by the time a recovery is
    sent its episode has already ended. A firing joins whatever episode is
    open on the key. History never changes what this function decides.
    """
    # Both suppressions below exist to stop a *breach* from repeating, and
    # neither may swallow a resolution handed to this function: closing an
    # incident the channel was told about is not the noise an operator silences
    # alerts to avoid. Whether a close is *owed* at all is decided before it
    # gets here, by ``_closes_silently``: an incident that a mute or the snooze
    # kept out of the channel entirely closes without a card.
    resolution = status == "resolved"

    key = dedupe_key or f"{severity.value}:{title}"
    # Bound here, synchronously, before anything below can await: a result that
    # returns after a new breach opened must not be attributed to it.
    episode_id = history_episode or (
        _history.closed_episode(key) if resolution else _history.open_episode(key)
    )
    try:
        sink = configured_sink()
    except ValueError:
        log.exception("alert channel configuration is invalid; suppressing")
        _history.decision(
            key, episode_id=episode_id, reason="channel_config_invalid", resolution=resolution
        )
        return False
    if sink is None:
        _history.decision(key, episode_id=episode_id, reason="no_channel", resolution=resolution)
        return False
    # A resolution waits for a send already running for this key rather than
    # being dropped by the guard. Dropping it costs a repeat for a breach —
    # another evaluation follows — but for a state alert the recovery edge is
    # the only one there is, so a discarded resolution strands the incident.
    #
    # Waiting is also what keeps one key's firing and resolved in order, and that
    # only works because a *firing* registers its marker synchronously, before any
    # await that could yield: the wait loop below breaks immediately when
    # ``resolution`` is false, and ``_DEDUPE_LOCK`` is never held across an await.
    # (A resolution does suspend there — that suspension is the wait itself.) So a
    # firing always publishes its marker before the resolution that closes it can
    # look for it. Any await
    # added before that point reintroduces the inversion — the resolution finds
    # nothing to wait on, posts first, and the firing then lands after the
    # recovery it precedes, opening an incident whose only healthy edge is
    # already spent. That is why the snooze lookup runs *after* the
    # registration rather than here.
    if resolution:
        await _wait_for_in_flight(key)

    now = _monotonic()
    async with _DEDUPE_LOCK:
        # Admission. Nothing between here and the in-flight registration
        # awaits, so the configuration checked is the one the send uses.
        if fence is not None and not fence():
            _history.decision(key, episode_id=episode_id, reason="other", resolution=resolution)
            log.debug("alert %s dropped: its evaluation predates the configuration in force", key)
            return False
        try:
            sink = configured_sink()
        except ValueError:
            log.exception("alert channel configuration is invalid; suppressing")
            _history.decision(
                key, episode_id=episode_id, reason="channel_config_invalid", resolution=resolution
            )
            return False
        if sink is None:
            _history.decision(
                key, episode_id=episode_id, reason="no_channel", resolution=resolution
            )
            return False
        last = _LAST_FIRED.get(key, 0.0)
        # Two concurrent sends of the same key would duplicate rather than
        # repeat, so one of them still has to yield.
        if key in _IN_FLIGHT:
            _history.decision(key, episode_id=episode_id, reason="in_flight", resolution=resolution)
            return False
        # The cooldown is armed on the *attempt* (see the ``finally`` below), so
        # a sink that is refusing everything suppresses repeats instead of being
        # hammered once per evaluation. The single exception is the first
        # consecutive failure on a key: that alert may have been lost to a blip,
        # and a real page swallowed for a whole cooldown is its own outage, so
        # the next evaluation is let through regardless. Its attempt either
        # succeeds (the count resets) or takes the count to 2, which closes the
        # exception — a permanently broken sink costs at most two posts per
        # cooldown per key instead of one per evaluation, forever.
        retry_after_failure = _FAILED_DELIVERIES.get(key, 0) == 1
        if not resolution and last > 0.0 and now - last < cooldown_sec and not retry_after_failure:
            _history.decision(key, episode_id=episode_id, reason="cooldown")
            return False
        _IN_FLIGHT[key] = asyncio.Event()

    sent = False
    attempted = False
    muted = False
    snoozed = False
    held = False
    try:
        # Admin-controlled global snooze: pause every alert until a deadline,
        # except the administrator-activity cards (below).
        # Deliberately inside the try, after the in-flight registration: the
        # lookup awaits, and a firing that suspends here before publishing its
        # marker is exactly the inversion described above. The early return is
        # safe from here — the ``finally`` releases the marker, and ``sent`` stays
        # False so a snoozed breach does not consume its cooldown either.
        #
        # A per-type mute is the same suppression for one alert type. Both are
        # recorded for the bookkeeping in the ``finally``: an incident whose
        # firings were all muted or snoozed closes without a word, because a
        # "Recovered" card for an outage nobody was told about is the only
        # card the channel would ever see about it. Without that, a circuit
        # flapping through a snooze posted a stream of recoveries and nothing
        # else.
        if not resolution:
            # Report-only alerts (see ``serving.observability.report_only``) are
            # recorded for the daily report and never posted one by one. Judged
            # before the mute so the report still counts a muted type's firings,
            # and bookkept like a mute below, so an incident nobody was told
            # about closes without a "Recovered" card.
            if callable(context) and report_only.needs_context(key):
                context = context()
            category = _held_category(key, context)
            if category is not None:
                held = True
                _history.decision(
                    key,
                    episode_id=episode_id,
                    reason=report_only.DECISION_REASONS[category],
                )
                return False
            if await _type_muted(key):
                muted = True
                _history.decision(key, episode_id=episode_id, reason="type_muted")
                return False
            # The administrator-activity cards report what administrator
            # credentials do, snoozing included, and any of them may snooze:
            # the snooze never holds them. Only their own mute does, which an
            # administrator confirms and which ends within a day
            # (``ADMIN_ACTIVITY_ALERT_TYPES``).
            if alert_type_of(key) not in ADMIN_ACTIVITY_ALERT_TYPES:
                try:
                    from serving.observability.alert_snooze import is_snoozed

                    if await is_snoozed():
                        snoozed = True
                        _history.decision(key, episode_id=episode_id, reason="snoozed")
                        return False
                except Exception:
                    log.debug("alert snooze check failed; sending alert", exc_info=True)
        # The final admission: the mute and snooze lookups above awaited, so a
        # fenced send checks once more, synchronously, before it renders,
        # records an attempt or posts. Only a post already under way may finish
        # on a configuration that has since been replaced.
        if fence is not None and not fence():
            _history.decision(key, episode_id=episode_id, reason="other", resolution=resolution)
            log.debug("alert %s dropped: the configuration changed before it was sent", key)
            return False
        # Name the request that tripped the alert, so the page can be joined to
        # a row in ``api_logs`` instead of to a minute of traffic. Firing only:
        # a resolution's context is just the alert key, and the id of whichever
        # request happened to observe the recovery describes a *healthy*
        # request — pointing an investigation at it would be worse than saying
        # nothing. A caller that already put an id in the context knows better
        # than the ambient one, so it wins.
        #
        # Copied, never mutated: ``alert_on_transition`` hands the same dict to
        # every repeat of an incident, and a rule may hold it as its own state.
        #
        # A callable is built only now, past the cooldown, the in-flight guard,
        # the mute, the snooze and the fence: a breach that sends nothing --
        # every repeat inside the cooldown -- never pays for a card.
        if callable(context):
            context = context()
        detail = context
        if not resolution and "request_id" not in context:
            request_id = _current_request_id()
            if request_id:
                detail = {**context, "request_id": request_id}
        # Render before attempting delivery: a rendering failure then behaves
        # like it always did (no cooldown armed).
        try:
            message = sink.render(severity, title, detail, status)
        except Exception:
            _history.render_failed(key, episode_id=episode_id, resolution=resolution, sink=sink)
            raise
        handle = _history.attempt_begin(
            key,
            episode_id=episode_id,
            resolution=resolution,
            sink=sink,
            severity=severity,
            title=title,
            context=detail,
            status=status,
            sent_message=message,
        )
        attempted = True
        if handle is None:
            sent = await sink.post(message, dedupe_key=key)
            return sent
        # The same post, with its outcome explained; ``accepted`` is the bool.
        try:
            outcome = await post_detailed(sink, message, dedupe_key=key)
        except asyncio.CancelledError:
            _history.attempt_end(handle, DeliveryOutcome(False, "unknown", "cancelled"))
            raise
        except Exception:
            _history.attempt_end(handle, DeliveryOutcome(False, "unknown", "exception"))
            raise
        _history.attempt_end(handle, outcome)
        sent = outcome.accepted
        return sent
    except Exception:
        # Rendered and scrubbed rather than handed to ``log.exception``: an
        # exception a sink raised can quote the webhook it was posting to.
        log.error(
            "alert_slack post raised; suppressing\n%s",
            redact_webhook_urls(traceback.format_exc()),
        )
        return False
    finally:
        async with _DEDUPE_LOCK:
            done = _IN_FLIGHT.pop(key, None)
            if done is not None:
                done.set()
            if sent:
                # Any delivered post proves the sink answers for this key, so
                # whatever streak it was carrying is over.
                _FAILED_DELIVERIES.pop(key, None)
            elif attempted and not resolution:
                _FAILED_DELIVERIES[key] = _FAILED_DELIVERIES.get(key, 0) + 1
            if sent and not resolution:
                # The channel has seen this incident now, so its close is owed
                # to it even if the type is muted or alerts snoozed afterwards.
                _ANNOUNCED.add(key)
                _MUTED_UNANNOUNCED.discard(key)
            elif (muted or snoozed or held) and key not in _ANNOUNCED:
                _MUTED_UNANNOUNCED.add(key)
            if sent and resolution:
                # The breach is over, so the next one must page immediately
                # rather than serve out the cooldown this incident started.
                _LAST_FIRED.pop(key, None)
                _ANNOUNCED.discard(key)
            elif attempted and not resolution:
                # Armed on the attempt, not on delivery. Arming only on success
                # meant a sink that never succeeds never armed anything: the
                # same breach was re-posted at every evaluation for as long as
                # it lasted, which is how one revoked webhook produced 199 posts
                # in a fortnight and delivered none of them. A failed attempt is
                # still an attempt; the guard above spends one free retry on the
                # transient case so this cannot silently swallow a real alert.
                #
                # A *snoozed*, *muted* or short-circuited call never reaches here
                # with ``attempted`` set, so it still costs no cooldown.
                #
                # Resolutions stay out of both tables entirely, exactly as
                # before: they never consult the cooldown, so arming it on a
                # failed close would buy no suppression and would instead push
                # the window for the *next* breach out by a full cooldown from
                # the moment the close failed — a message nobody read delaying
                # a page somebody needs. The resolution retries are bounded by
                # the sweep caps below instead.
                _LAST_FIRED[key] = _monotonic()


#: Metric alerts: a quantity recomputed from a rolling window of request
#: records. Shared across every rule so one sweep closes incidents for all of
#: them, and so a rule reloaded with new config does not lose which breaches are
#: open. ``stale_after_sec`` is raised at engine start to exceed the longest
#: configured rule window — see ``alert_rules``.
_TRANSITIONS = ThresholdTransitionTracker()

#: State alerts: a condition the process already tracks (an open circuit, a
#: disconnected store). These report exactly one healthy edge ever, so by
#: default they close on it — a settling period that waited for another
#: observation would never end; and silence is not recovery, so sweeping one
#: would announce the outage as over while it is still happening. A producer
#: whose condition flaps settles explicitly instead (``settle_sec``), with the
#: close confirmed by a timer in ``_SETTLE_TIMERS``.
_STATE_TRANSITIONS = ThresholdTransitionTracker(
    clear_after_sec=0.0,
    stale_after_sec=None,
)


@dataclass(frozen=True)
class _SettleTimer:
    """A settling state incident's pending close."""

    #: The healthy edge (the tracker's ``clear_started_at``) this close confirms.
    started_at: float
    handle: asyncio.TimerHandle
    #: Builds the confirmation coroutine; kept so a shutdown can run it early.
    confirm: Callable[[], Any]


#: The timer that will confirm each settling state incident's close, by key.
#: One per key: a newer edge replaces an older edge's timer, and a breach
#: cancels it.
_SETTLE_TIMERS: dict[str, _SettleTimer] = {}

#: Confirmations those timers started, held until they finish: asyncio keeps
#: only weak references to tasks, and one collected mid-send loses its close.
_SETTLE_TASKS: set[asyncio.Task[Any]] = set()

#: How often to look for breaches nothing is evaluating any more. Well under
#: the tracker's own staleness threshold so a stale incident closes promptly
#: once it qualifies, rather than at the next multiple of a long interval.
_STALE_SWEEP_INTERVAL_SEC = 60


#: Per-key builders describing a *closing* incident, registered by
#: ``alert_on_transition`` for the rules that pass ``resolution_context``. A
#: recovery card otherwise carries only the metric identity, which is right for
#: a rate or latency rule — the numbers describe a healthy system by then — but
#: leaves an auth-failure recovery naming neither the addresses nor the accounts
#: the incident was about. Registration is keyed on the incident, so the sweep
#: and the pending-retry paths reach the same summary the transition edge would
#: have sent. One entry per open incident; dropped on a confirmed close.
_RESOLUTION_CONTEXT: dict[str, Callable[[], dict[str, Any]]] = {}

#: Summaries already built, held for the rest of the incident. A rule that
#: tallies an incident hands the tally over once and resets it — otherwise the
#: next incident inherits this one's offenders — so a builder answers usefully
#: exactly once. Three paths may each send this incident's recovery (the
#: transition edge, a failed send's retry, the stale sweep), and without this
#: whichever ran second would rebuild an emptied summary and post a recovery
#: thinner than the one that failed to send.
_RESOLUTION_DETAIL: dict[str, dict[str, Any]] = {}

#: Keys whose incident must close without a word, registered by
#: ``alert_on_transition`` for the rules that pass ``announce_resolution=False``.
#: A registry keyed on the incident rather than an argument threaded through,
#: for exactly the reason ``_RESOLUTION_CONTEXT`` is one: the sweep paths are
#: handed a bare key and have no access to the rule that owns it, so the opt-out
#: has to be reachable from the key alone or the card this suppresses would
#: simply come back out of the sweep. Only the message is suppressed — the
#: incident still closes, clearing tracker state, the staleness bound and the
#: resolution registries — so a silenced key neither stays firing forever nor
#: leaks a ``_bounds`` entry. Written on the breach edge and dropped on a close,
#: so a dynamic key leaves nothing behind and a rule that stops opting out is
#: not held silent by an earlier breach.
_SILENT_RESOLUTIONS: set[str] = set()


def _forget_resolution_detail(key: str, *, history_episode: str | None = None) -> None:
    """Drop an incident's summary, its builder and its silence. For a close.

    The ``_SILENT_RESOLUTIONS`` entry goes with them: every breached evaluation
    re-registers it, so holding it past the close would only leak one entry per
    dynamic key and keep a rule silent after it stopped asking to be. So does
    what ``alert_slack`` recorded about the incident's firings, which describes
    this incident and must not carry over to the next one on the same key.

    ``history_episode`` is the alert-history episode this close confirms; only
    that episode's retry association is released, so a late confirmation for an
    older episode cannot detach a newer one's.
    """
    _RESOLUTION_CONTEXT.pop(key, None)
    _RESOLUTION_DETAIL.pop(key, None)
    _SILENT_RESOLUTIONS.discard(key)
    _ANNOUNCED.discard(key)
    _MUTED_UNANNOUNCED.discard(key)
    _history.forget(key, episode_id=history_episode)


def _closes_silently(key: str) -> bool:
    """Whether the incident on ``key`` must close without a message.

    Two reasons, one outcome. The rule opted out of announcing its closes
    (``announce_resolution=False``), or an admin muted the alert's type or
    snoozed all alerts and that kept this whole incident out of the channel. A
    "Recovered" card for an incident nobody was told about would be the first
    and only word about it, during exactly the silence the operator asked for.
    Every close path asks this one question, because a card the transition
    edge suppresses must not come back out of the sweep.

    Silencing is safe only because nothing was delivered: there is no open
    incident on the sink's side for a missing close to strand. An incident that
    was announced before the mute or snooze began is not silenced, so it still
    gets the recovery the channel is owed.
    """
    return key in _SILENT_RESOLUTIONS or key in _MUTED_UNANNOUNCED


def _resolution_detail(key: str) -> dict[str, Any]:
    """Summary of the incident closing on ``key``, or empty. Never raises.

    A resolution is the last word on an incident; a builder that raises must not
    be able to take the recovery card down with it.
    """
    cached = _RESOLUTION_DETAIL.get(key)
    if cached is not None:
        return dict(cached)
    builder = _RESOLUTION_CONTEXT.get(key)
    if builder is None:
        return {}
    try:
        detail = builder()
    except Exception:
        log.debug("resolution context for %s failed", key, exc_info=True)
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    _RESOLUTION_DETAIL[key] = detail
    return dict(detail)


@dataclass
class _PendingResolution:
    """A resolution whose delivery failed, kept for the sweep timer to retry.

    Re-arming the tracker alone is not a retry path for every alert shape: a
    state alert (circuit breaker, store health) reports exactly one healthy
    edge and is never swept, so after a failed send nothing would ever call
    ``observe`` again and its only resolution would be lost. A metric alert
    fares little better — the re-armed key must sit through a fresh settling
    period, and only if traffic continues. Recording the failed send here lets
    the periodic sweep retry the delivery itself, independent of observations.
    """

    kind: Literal["metric", "state"]
    title: str
    #: ``time.time()`` of the send that failed, for the age cap below. Defaulted
    #: from the clock rather than to ``0.0``: a zero would read as "queued at the
    #: epoch" and the age cap would drop the entry on its first sweep, which is
    #: a silent way for a future caller to lose a resolution.
    queued_at: float = field(default_factory=time.time)
    #: Retries spent by the sweep, for the attempt cap below.
    attempts: int = 0
    #: The alert-history episode whose recovery this is, fixed when the send
    #: failed, so retries never attach to a later episode on the same key.
    history_episode: str | None = None


#: Failed resolution sends by key, retried each sweep tick. In-memory like the
#: trackers: a restart loses it, which degrades to the pre-#1076 behaviour
#: (the incident's close is never announced), never to a wrong announcement.
_PENDING_RESOLUTIONS: dict[str, _PendingResolution] = {}

#: Bounds on how long a queued resolution is retried for. A resolution can only
#: be confirmed by the sink it cannot reach, so while delivery is down every
#: entry here is retried on every tick and none of them ever leaves — the queue
#: becomes an amplifier, and it was the larger half of the 199 undelivered posts
#: the revoked webhook produced. Whichever bound trips first drops the entry:
#: the attempt count covers the normal 60-second tick, the age covers a sweep
#: that runs rarely (a mostly-idle process, a paused scheduler).
#:
#: Giving up costs this incident's "Recovered" message, which is exactly the
#: pre-#1076 behaviour and is worth far less than a channel nobody can read. A
#: recovery announced an hour after the fact is not operationally useful anyway.
_PENDING_RESOLUTION_MAX_ATTEMPTS = 10
_PENDING_RESOLUTION_MAX_AGE_SEC = 900.0

#: Stale-sweep resolution retries by key. The no-samples close at the bottom of
#: the sweep re-arms on a failed send so the *next* tick retries, which is the
#: same unbounded loop as the pending queue wearing a different hat: while the
#: sink is down the key is re-armed forever, once a minute. Counted here and
#: capped with the same attempt bound. No age bound is needed — the sweep is
#: what increments this, so attempts and elapsed time are the same clock.
_STALE_RETRY_ATTEMPTS: dict[str, int] = {}

#: Metric incidents a producer holds open while it is not evaluating them, by
#: key: the producer's own answer, asked at each sweep. A paused producer is
#: not a silent rule, so its incident is neither swept ("no recent samples")
#: nor its queued recovery retried, aged or dropped on its behalf; both wait
#: for the producer to evaluate again. Held weakly, so a replaced producer
#: releases its keys.
_HOLDS: dict[str, weakref.WeakMethod[Callable[[], bool]]] = {}


def hold_while(key: str, held: Callable[[], bool]) -> None:
    """Keep the sweep off ``key``'s incident while the bound method ``held`` says so.

    ``held`` is asked synchronously at every sweep, so it must read the
    producer's state in force then, not rely on the producer having run.
    """
    _HOLDS[key] = weakref.WeakMethod(held)  # type: ignore[arg-type]


def _hold_of(key: str) -> Callable[[], bool] | None:
    reference = _HOLDS.get(key)
    return reference() if reference is not None else None


def _held(key: str) -> bool:
    held = _hold_of(key)
    if held is None:
        return False
    try:
        return bool(held())
    except Exception:
        log.debug("alert hold check failed for %s; sweeping", key, exc_info=True)
        return False


def _hold_fence(key: str, published: Any) -> Callable[[], bool] | None:
    """The fence for a send the sweep makes on behalf of a held key, or ``None``.

    True while the configuration *published* — read when the sweep began — is
    still in force and the producer does not hold the key. The generation is
    what catches a pause and a resumption, and a check under the resumed
    configuration, all inside one await: the hold alone reads clear again by
    then. A key nothing holds is not fenced, so other rules sweep as before.
    """
    if _hold_of(key) is None:
        return None
    return lambda: alert_runtime.is_current(published) and not _held(key)


def restart_settling(key: str, *, healthy: bool = False) -> None:
    """Make the metric incident on ``key`` settle afresh from its next healthy observation.

    With ``healthy`` -- the observation about to be made is healthy -- a
    recovery card queued for a retry is dropped as well: it reports a close
    that settled before the restart (before a pause, or under an earlier
    configuration), which is no evidence now. The incident stays open and
    settles afresh, and its own close sends the recovery then. A breached
    observation leaves the queued card to the breach, which supersedes it.
    """
    pending = _PENDING_RESOLUTIONS.get(key)
    if healthy and pending is not None and _TRANSITIONS.is_firing(key):
        del _PENDING_RESOLUTIONS[key]
        _history.retry_terminated(
            key, episode_id=pending.history_episode, reason="other", attempts=pending.attempts
        )
    _TRANSITIONS.restart_settling(key)


def _cancel_settle(key: str) -> _SettleTimer | None:
    """Drop the settle timer pending for ``key``, if any, and return it."""
    entry = _SETTLE_TIMERS.pop(key, None)
    if entry is not None:
        entry.handle.cancel()
    return entry


def _schedule_settle(
    key: str,
    *,
    started_at: float,
    delay: float,
    confirm: Callable[[], Any],
) -> None:
    """Arrange for ``confirm()`` to close ``key`` after ``delay`` seconds.

    Called on the event loop, from :func:`alert_on_transition`. A healthy edge
    that already has its timer keeps it, so a repeat of the same observation
    cannot push its own close further out.
    """
    current = _SETTLE_TIMERS.get(key)
    if current is not None and current.started_at == started_at:
        return
    _cancel_settle(key)
    handle = asyncio.get_running_loop().call_later(
        max(delay, 0.0), _start_settle_confirm, key, started_at, confirm
    )
    _SETTLE_TIMERS[key] = _SettleTimer(started_at=started_at, handle=handle, confirm=confirm)


def _start_settle_confirm(key: str, started_at: float, confirm: Callable[[], Any]) -> None:
    """Timer callback: run the confirmation as a task the module keeps alive."""
    current = _SETTLE_TIMERS.get(key)
    if current is not None and current.started_at == started_at:
        del _SETTLE_TIMERS[key]
    task = asyncio.get_running_loop().create_task(confirm())
    _SETTLE_TASKS.add(task)
    task.add_done_callback(_SETTLE_TASKS.discard)


async def flush_settling() -> None:
    """Confirm every settling close now instead of when its timer fires.

    For shutdown. The timers die with the process and a fresh one knows
    nothing of these incidents, so a circuit that closed within its settle
    period would otherwise never be announced as recovered — the channel's last
    word would stay "opened". Each confirmation still asks its producer
    (``fence``) and the tracker whether the close stands, so a circuit open
    again is not announced. Run concurrently: one send per key.
    """
    entries = [entry for key in list(_SETTLE_TIMERS) if (entry := _cancel_settle(key))]
    if entries:
        await asyncio.gather(*(entry.confirm() for entry in entries))


@_tracked
async def _confirm_settled_close(
    *,
    key: str,
    started_at: float,
    title: str,
    cooldown_sec: int,
    fence: Callable[[], bool] | None,
) -> bool:
    """Close the state incident on ``key`` whose healthy edge at ``started_at`` held.

    A breach since then — or a recurrence its producer reported through
    :func:`interrupt_settle` — cancelled that clear, and the incident is left
    open for its next healthy edge to settle afresh.
    """
    try:
        if fence is not None and not fence():
            return False
        # Let a send still running on the key finish before the close is taken.
        # The incident's page can outlast a short settle period, and until the
        # tracker gives the key up a recurrence meanwhile — even one reported
        # only through ``interrupt_settle`` — still cancels this clear, so the
        # confirmation below sees it. Taken first, the close would leave that
        # recurrence nothing to cancel, and a success after it would let this
        # stale confirmation post without the new healthy edge settling.
        await _wait_for_in_flight(key)
        if fence is not None and not fence():
            return False
        if not _STATE_TRANSITIONS.confirm_clear(key, started_at=started_at):
            return False
        return await _announce_close(
            key=key,
            tracker=_STATE_TRANSITIONS,
            kind="state",
            title=title,
            cooldown_sec=cooldown_sec,
            fence=fence,
            moment=time.time(),
            ended_at=started_at,
        )
    except Exception:
        # Nothing awaits this task, so an exception here would otherwise only
        # surface as "Task exception was never retrieved".
        log.exception("settled close failed for %s", key)
        return False


def interrupt_settle(key: str) -> None:
    """Report that the state condition on ``key`` recurred without reaching the tracker.

    For a producer that holds a recurrence back before calling
    :func:`alert_on_transition` — the circuit breaker's own paging policy, for
    one. The incident's pending close is cancelled and waits for a fresh healthy
    edge; otherwise its timer would announce a recovery while the condition is
    live again. A recovery queued for a retry after a failed send is dropped for
    the same reason, exactly as a breach that reaches the tracker drops it; the
    key stays firing, so its next healthy edge settles and announces afresh.
    Synchronous, so the producer can report the recurrence at the moment it
    observes it. A key with no open incident is left alone.
    """
    _cancel_settle(key)
    _STATE_TRANSITIONS.restart_settling(key)
    superseded = _PENDING_RESOLUTIONS.pop(key, None)
    _STALE_RETRY_ATTEMPTS.pop(key, None)
    if superseded is not None:
        _history.retry_terminated(
            key,
            episode_id=superseded.history_episode,
            reason="superseded_by_new_episode",
            attempts=superseded.attempts,
        )


def reset_transition_state() -> None:
    """Drop all open-breach state. For tests and for a clean engine restart."""
    for entry in _SETTLE_TIMERS.values():
        entry.handle.cancel()
    _SETTLE_TIMERS.clear()
    for tracker_ in (_TRANSITIONS, _STATE_TRANSITIONS):
        tracker_._firing.clear()
        tracker_._bounds.clear()
    _PENDING_RESOLUTIONS.clear()
    _STALE_RETRY_ATTEMPTS.clear()
    _RESOLUTION_CONTEXT.clear()
    _RESOLUTION_DETAIL.clear()
    _SILENT_RESOLUTIONS.clear()
    _ANNOUNCED.clear()
    _MUTED_UNANNOUNCED.clear()


def _built_once(build: Callable[[], dict[str, Any]]) -> Callable[[], dict[str, Any]]:
    """Wrap a card builder so it runs at most once, for whichever reader asks first."""
    built: list[dict[str, Any]] = []

    def card() -> dict[str, Any]:
        if not built:
            built.append(build())
        return built[0]

    return card


@_tracked
async def alert_on_transition(
    *,
    key: str,
    breached: bool,
    severity: AlertSeverity,
    title: str,
    context: Callable[[], dict[str, Any]],
    cooldown_sec: int,
    kind: Literal["metric", "state"] = "metric",
    stale_after: float | None = None,
    now: float | None = None,
    resolution_context: Callable[[], dict[str, Any]] | None = None,
    announce_resolution: bool = True,
    fence: Callable[[], bool] | None = None,
    settle_sec: float = 0.0,
    defer_context: bool = False,
) -> bool:
    """Send only when the breach state changes, so incidents open and close once.

    Rules previously returned silently while healthy, which is why every alert
    was fire-only: the moment a breach ended was observable and thrown away.
    Routing that same decision through the tracker turns it into the resolution
    the control plane needs to close the incident, while a sustained breach
    still notifies exactly once.

    The tracker's only job here is the *resolution* edge. Breach reporting is
    left exactly as it was — every breached evaluation reaches the sink and its
    cooldown decides what becomes a message — because those repeats are what
    advance the incident's occurrence count and "last seen" on the control
    plane. What was missing was never the repeat, only the close.

    ``context`` is a callable so the breach detail — counters, top-N summaries —
    is not built for a healthy evaluation. A resolution carries just the
    metric identity, since breach numbers describe a healthy system by then and
    would only mislead on the recovery card.

    ``defer_context`` goes further, for a card that is costly to build: it is
    then built only when the sink admits a send (past the cooldown, the
    in-flight guard, a mute, the snooze and the fence) or when the breach opens
    an alert-history episode, instead of on every breached evaluation. A rule
    whose card rescans a window an attacker can fill sets it; without it the
    card is built once per breached evaluation and handed over as a dict.

    ``resolution_context`` is the exception a rule may opt into: a summary of
    the incident that just closed, as opposed to a reading of the metric now.
    Some incidents are about *who*, not how much — an auth-failure spike is the
    addresses and accounts behind it — and that identity is as worth having on
    the recovery card as on the breach. It is built at most once per close,
    then snapshotted for the retry path, because a rule that tallies an
    incident has to be free to reset that tally once it is reported.

    ``announce_resolution=False`` is the opposite opt-in: the incident closes,
    but nothing is said about it. It is for a rule whose *silence carries no
    information* — one that only ever observes a transition goes quiet the
    moment the transition is over, so both closes available to it (the settling
    edge here and the stale sweep's "no recent samples" card) announce nothing
    but the rule having stopped talking, while wording it as a recovery the rule
    never measured. The bookkeeping is deliberately unchanged: tracker state,
    the key's staleness bound and the resolution registries are cleared exactly
    as a delivered close clears them, so a silenced key neither stays firing
    forever nor leaks an entry. Only the message is dropped, which is why such a
    close returns ``False`` — the return says whether a message was sent, not
    whether the incident closed.

    ``fence`` is for an evaluation that read a configuration (a threshold, a
    window) before awaiting: it is checked before the tracker or any incident
    state changes, and again at the send's admission (see :func:`alert_slack`).
    False at either point leaves this call without effect on the tracker it
    had not yet touched, and no message is sent.

    ``settle_sec`` is for a *state* alert whose condition can flap, such as a
    circuit that closes on one success and reopens on the next failure. Its
    healthy edge then only starts the close: the incident stays open, and a
    timer closes it — announcing the recovery — once the condition has held
    healthy for that long. A breach in between cancels the pending close, so a
    re-trip is a repeat of the same incident, its page subject to the cooldown,
    instead of a new incident with a page and a recovery of its own. A producer
    that holds a recurrence back before reaching this function must report it
    with :func:`interrupt_settle`, or the timer would announce a recovery while
    the condition is live again. ``0`` closes on the healthy edge itself.
    """
    if settle_sec and kind != "state":
        # A metric settles through its tracker's own ``clear_after_sec`` and the
        # rule's next evaluations; a timer would only race them.
        raise ValueError("settle_sec applies to state alerts only")
    if fence is not None and not fence():
        return False
    tracker = _TRANSITIONS if kind == "metric" else _STATE_TRANSITIONS
    moment = now or time.time()
    settling = settle_sec > 0
    transition = tracker.observe(
        key,
        breached=breached,
        now=moment,
        stale_after=stale_after,
        clear_after=settle_sec if settling else None,
    )
    if breached:
        # Whatever close was settling is cancelled by this breach (``observe``
        # reset it); its timer would find nothing to confirm, so drop it now.
        _cancel_settle(key)
        # The incident is (still or again) real, so any resolution queued for a
        # retry is stale — sending it later would announce a live breach as
        # recovered.
        superseded = _PENDING_RESOLUTIONS.pop(key, None)
        _STALE_RETRY_ATTEMPTS.pop(key, None)
        # A summary built for a close that then failed to send describes an
        # incident this breach has reopened; the next close builds its own.
        _RESOLUTION_DETAIL.pop(key, None)
        # Registered on the breach, not the close: the sweep paths below are
        # handed a bare key, and a breach whose traffic then stops is resolved
        # from there rather than from another call to this function.
        if resolution_context is not None:
            _RESOLUTION_CONTEXT[key] = resolution_context
        # Same reasoning for the silence, and both directions are written on
        # purpose: a rule that stops passing ``announce_resolution=False`` must
        # not be held quiet by what an earlier breach registered.
        if announce_resolution:
            _SILENT_RESOLUTIONS.discard(key)
        else:
            _SILENT_RESOLUTIONS.add(key)
        # Built at most once. A deferred card only for a reader that uses it:
        # history when this breach opens an episode, the sink when it admits a
        # send; every other breached evaluation -- each repeat inside the
        # cooldown -- builds none.
        detail = _built_once(context)
        # History follows the observation, not the tracker: a breach after a
        # recovery whose card failed (the tracker re-armed and never left
        # "firing") is a new episode, and the old one's retry ends here.
        if superseded is not None:
            _history.retry_terminated(
                key,
                episode_id=superseded.history_episode,
                reason="superseded_by_new_episode",
                attempts=superseded.attempts,
            )
        # A breach inside an open episode is not described again.
        opens_episode = _history.active() is not None and _history.open_episode(key) is None
        _history.breach(
            key,
            severity=severity,
            title=title,
            kind=kind,
            context=detail() if opens_episode else None,
            now=moment,
        )
        # Every breached evaluation still goes to the sink, exactly as before.
        # The cooldown there decides whether it becomes a message, and under the
        # control plane each repeat is what advances the incident's occurrence
        # count and "last seen" — suppressing them here would freeze the card at
        # one occurrence and make a long outage look like a stale alert.
        return await alert_slack(
            severity,
            title,
            detail if defer_context else detail(),
            dedupe_key=key,
            cooldown_sec=cooldown_sec,
            fence=fence,
        )
    if transition != "resolved":
        started_at = tracker.settling_since(key) if settling else None
        if started_at is not None:
            # The healthy edge only started the close. Nothing else will
            # observe this key until it breaches again, so a timer finishes the
            # close once the period has passed — never the stale sweep, which
            # runs only with the rule engine while state alerts page without it.
            _schedule_settle(
                key,
                started_at=started_at,
                delay=settle_sec - (moment - started_at),
                confirm=functools.partial(
                    _confirm_settled_close,
                    key=key,
                    started_at=started_at,
                    title=title,
                    cooldown_sec=cooldown_sec,
                    fence=fence,
                ),
            )
        if not tracker.is_firing(key) and _history.open_episode(key) is not None:
            # An episode the tracker never held — a producer held its breach
            # back before it got here — ends at this healthy observation.
            _history.condition_ended(key, basis="observed_healthy", now=moment)
        return False
    _cancel_settle(key)
    return await _announce_close(
        key=key,
        tracker=tracker,
        kind=kind,
        title=title,
        cooldown_sec=cooldown_sec,
        fence=fence,
        moment=moment,
        ended_at=moment,
    )


async def _announce_close(
    *,
    key: str,
    tracker: ThresholdTransitionTracker,
    kind: Literal["metric", "state"],
    title: str,
    cooldown_sec: int,
    fence: Callable[[], bool] | None,
    moment: float,
    ended_at: float,
) -> bool:
    """Send the recovery for the close the tracker has just taken on ``key``.

    The tracker already dropped the key, on a resolved observation or a settle
    confirmation. ``ended_at`` is when the condition was first seen healthy,
    which a settled close reaches only after its settle period; ``moment`` is
    now, for the retry bookkeeping of a send that fails.
    """
    # Ended before the recovery card awaits: whatever the card's fate, the
    # condition is over, and a breach during the send opens a new episode.
    episode_id = _history.condition_ended(key, basis="observed_healthy", now=ended_at)
    if key not in _ANNOUNCED and not _closes_silently(key):
        # Whether this close is owed depends on how the incident's firing
        # fared, and that firing may still be in flight — awaiting the mute or
        # snooze lookup, say — when a quick close arrives. Decided before it
        # lands, a firing that is then muted or snoozed would leave its close
        # to post a recovery for an incident the channel never saw. An
        # announced incident is owed its close whatever happens next, so it
        # has nothing to wait for here; ``alert_slack`` still orders the send.
        await _wait_for_in_flight(key)
    if _closes_silently(key):
        _history.decision(key, episode_id=episode_id, reason="resolution_silenced", resolution=True)
        # Close it, say nothing. There is no send to confirm and so nothing to
        # retry: no ``_PendingResolution`` is queued and the key is not re-armed,
        # since a retry could only reproduce the card this close suppresses.
        # The ``is_firing`` guard is the one the delivered close uses, for the
        # same reason — ``observe`` dropped the firing state on this edge, so
        # anything present now belongs to a fresh incident that must stay
        # tracked. Any entry an earlier, announcing close left in the queue is
        # dropped here too, so the sweep cannot post on this key's behalf.
        if not tracker.is_firing(key):
            tracker.forget(key)
            _forget_resolution_detail(key, history_episode=episode_id)
        _PENDING_RESOLUTIONS.pop(key, None)
        return False
    detail = {"alert": key, **_resolution_detail(key)}
    sent = await alert_slack(
        AlertSeverity.INFO,
        # The breach's own title: ``status="resolved"`` is what renders the card
        # as a recovery, so a title that said "Recovered" too was read twice.
        title,
        detail,
        dedupe_key=key,
        cooldown_sec=cooldown_sec,
        status="resolved",
        history_episode=episode_id,
        fence=fence,
    )
    if not sent and fence is not None and not fence():
        # The healthy reading belongs to a configuration replaced while the
        # recovery waited to be sent. Neither announce it nor queue it for a
        # retry: put the incident back as it was, so the next evaluation,
        # under the configuration now in force, decides whether it is over.
        if not tracker.is_firing(key):
            tracker.rearm(key, moment)
        return False
    if sent:
        # Confirmed close — but only when no re-breach slipped in while the
        # send was in flight. ``observe`` deleted the firing state on the
        # resolved edge, so any state present *now* is a new incident opened by
        # a concurrent ``breached=True`` call; forgetting it would untrack a
        # live breach and, for a state alert, silently spend the only healthy
        # edge its close will ever get. On a clean close ``forget`` just drops
        # the staleness bound, which dynamic keys (per-user cost, per-period
        # budgets) would otherwise leak one entry each.
        if not tracker.is_firing(key):
            tracker.forget(key)
            _forget_resolution_detail(key, history_episode=episode_id)
        _PENDING_RESOLUTIONS.pop(key, None)
    elif tracker.is_firing(key):
        # The send failed, but a breach landed while it was in flight and
        # opened a new incident that owns the key now. Re-arming would
        # overwrite that incident's state, and a queued retry would announce a
        # live breach as over — the breach already cleared the queue before
        # this entry could be added. Its own close will be announced instead.
        pass
    else:
        # ``observe`` already cleared the key, so without this the only
        # resolution it will ever produce is gone and the incident stays open
        # with nothing able to close it. Re-arming alone only helps a rule that
        # keeps observing; the pending entry lets the sweep timer retry the
        # send itself, which is the sole retry path for a state alert whose
        # single healthy edge is already spent.
        tracker.rearm(key, moment)
        _PENDING_RESOLUTIONS[key] = _PendingResolution(
            kind=kind,
            title=title,
            queued_at=moment,
            history_episode=episode_id,
        )
    return sent


@_tracked
async def sweep_stale_breaches() -> None:
    """Resolve breaches that nothing is evaluating any more.

    Two classes never re-evaluate themselves: a rule whose traffic stopped
    entirely, and periodic budget checks whose incident key embeds the day or
    hour, so the previous period is never observed again. Without this both
    would hold their incident — and its principal quota — forever.

    Only metric alerts are swept. For a state alert silence means nothing was
    observed, not that the condition cleared, so sweeping one would report an
    ongoing outage as recovered. For the same reason a metric incident whose
    producer holds it (:func:`hold_while`) is skipped, with its queued recovery:
    neither is sent, retried, aged or dropped until the producer evaluates again.
    A held key is fenced against the configuration in force when the sweep
    began: one that changes during any of the sweep's awaits leaves such a key,
    or its queued recovery, as it was for the next sweep.
    """
    now = time.time()
    published = alert_runtime.acquire()

    # First, retry resolutions whose delivery failed on their transition edge.
    # This runs off observations entirely: for a state alert it is the only
    # retry there is, and for a metric alert it beats waiting out a fresh
    # settling period that may never come if traffic stopped.
    for key, pending in list(_PENDING_RESOLUTIONS.items()):
        if _PENDING_RESOLUTIONS.get(key) is not pending:
            # A re-breach cancelled this entry after the snapshot: the breach
            # is live again and this recovery would announce it as over.
            continue
        fence = _hold_fence(key, published) if pending.kind == "metric" else None
        if fence is not None and not fence():
            # Its producer is paused, or its configuration changed during an
            # earlier send: the recovery waits, untouched, for it to evaluate
            # again, which either confirms it or supersedes it.
            continue
        if fence is not None and not await _wait_for_in_flight(key):
            # A send still running on the key outlasted the wait: try again
            # next sweep, rather than let the send's own wait run a second
            # bound. Nothing about the entry has changed.
            continue
        if fence is not None and (_PENDING_RESOLUTIONS.get(key) is not pending or not fence()):
            # Superseded, paused or reconfigured during the wait. With no send
            # running on the key, nothing awaits between here and admission.
            continue
        tracker = _TRANSITIONS if pending.kind == "metric" else _STATE_TRANSITIONS
        retry_episode = pending.history_episode
        if _closes_silently(key):
            # A silent close queues nothing — it has no send that can fail — so
            # this is an entry left by an announcing close on a key that has
            # since opted out. Retrying it would post the card the opt-out
            # exists to prevent, so drop it and finish the close here instead:
            # the entry is the only thing holding the incident open, and the
            # identity check above already ruled out a live re-breach.
            _history.retry_terminated(
                key,
                episode_id=retry_episode,
                reason="resolution_silenced",
                attempts=pending.attempts,
            )
            _PENDING_RESOLUTIONS.pop(key, None)
            tracker.forget(key)
            _forget_resolution_detail(key, history_episode=retry_episode)
            continue
        pending.attempts += 1
        sent = False
        try:
            sent = await alert_slack(
                AlertSeverity.INFO,
                pending.title,
                {"alert": key, **_resolution_detail(key)},
                dedupe_key=key,
                cooldown_sec=0,
                status="resolved",
                history_episode=retry_episode,
                fence=fence,
            )
        except Exception:
            # One stuck resolution must not strand every other pending one.
            log.exception("pending resolution retry failed for %s", key)
        # Re-validate identity after the await too: a re-breach while the send
        # was in flight popped this entry, and the firing state it holds now
        # belongs to a live incident — ``forget`` would untrack it and spend
        # its future healthy edge. The stale "Recovered" text may already have
        # reached the channel (nothing can unsend it); what matters is that
        # the tracker stays correct so the next real transition re-announces
        # and eventually closes properly. The check is race-free because no
        # await sits between the send returning and this line.
        if _PENDING_RESOLUTIONS.get(key) is not pending:
            continue
        if not sent and fence is not None and not fence():
            # Paused or reconfigured while the send was prepared: nothing was
            # delivered for it, so it costs no attempt and waits as it was.
            pending.attempts -= 1
            continue
        if sent:
            _PENDING_RESOLUTIONS.pop(key, None)
            # Confirmed close: clears the re-armed firing state and the key's
            # staleness bound in one step.
            tracker.forget(key)
            _forget_resolution_detail(key, history_episode=retry_episode)
        elif (
            pending.attempts >= _PENDING_RESOLUTION_MAX_ATTEMPTS
            or now - pending.queued_at >= _PENDING_RESOLUTION_MAX_AGE_SEC
        ):
            # Give up on announcing this close. The tracker keeps its re-armed
            # firing state on purpose: the incident genuinely was never reported
            # closed, so if the condition breaches and clears again the next
            # resolved edge gets a fresh attempt. Dropping only the queue entry
            # is what stops the retry, and it is the entry — not the tracker —
            # that turns a down sink into a once-a-minute repeat of every
            # resolution ever queued.
            _PENDING_RESOLUTIONS.pop(key, None)
            _history.retry_terminated(
                key,
                episode_id=retry_episode,
                reason=(
                    "max_attempts"
                    if pending.attempts >= _PENDING_RESOLUTION_MAX_ATTEMPTS
                    else "max_age"
                ),
                attempts=pending.attempts,
            )
            # The tracker stays re-armed, so the episode keeps its retry
            # association for the stale sweep's own close of this key.
            _forget_resolution_detail(key)
            log.warning(
                "giving up on resolution delivery for %s after %d attempts",
                key,
                pending.attempts,
            )

    # A key whose producer can hold it is chosen here but stays firing until it
    # is claimed, right before its own close: the sweep awaits each send in
    # turn, and an observation the producer makes meanwhile must land on the
    # incident, not on a key the sweep has already taken. Every other key is
    # taken now, as it always was.
    marks = {
        key: _TRANSITIONS.mark(key)
        for key in _TRANSITIONS.stale(now, held=_held)
        if _hold_of(key) is not None
    }
    swept = _TRANSITIONS.sweep(now, held=lambda key: _hold_of(key) is not None)
    for key in sorted([*swept, *marks]):
        fence = _hold_fence(key, published) if key in marks else None
        if fence is not None:
            # The send would wait for this anyway. Waiting first leaves no await
            # between the checks below, the episode's end and the send's
            # admission, so a close stopped by any of them records nothing.
            # A wait that runs out defers the key to the next sweep as it is.
            if not await _wait_for_in_flight(key):
                continue
            if not fence() or not _TRANSITIONS.claim(key, marks[key]):
                # Paused or reconfigured, or the producer observed the
                # incident (or a new one opened) since it was chosen.
                continue
        elif _TRANSITIONS.is_firing(key):
            # A breach during an earlier send opened a new incident: it is not
            # this sweep's to close.
            continue
        # A rule that opted out of announcing its close opts out of this card
        # above all: "no recent samples" is the most misleading thing that can
        # be said about a key whose rule only ever speaks on a transition, since
        # having no recent samples is that rule's normal state. Everything below
        # the send still runs, so the incident closes here as it always did. An
        # incident a type mute kept out of the channel closes here silently too.
        # The sweep is the "no samples" observation. For a key the tracker had
        # re-armed after a failed recovery card the episode already ended on
        # an observed-healthy edge; this only retries that card.
        episode_id = _history.condition_ended(key, basis="no_samples", now=now)
        silent = _closes_silently(key)
        if silent:
            _history.decision(
                key, episode_id=episode_id, reason="resolution_silenced", resolution=True
            )
        sent = False
        if not silent:
            try:
                sent = await alert_slack(
                    AlertSeverity.INFO,
                    # "No recent samples" is a materially weaker claim than an
                    # observed-clear recovery: the rule stopped seeing data (idle
                    # traffic, a drained process), so the breach can no longer be
                    # evaluated. Say so, instead of wording that reads as if the
                    # metric was measured healthy. The card's own heading already
                    # says "Recovered", so the title only adds the qualifier.
                    f"{key} (no recent samples)",
                    # The rule's own summary first, then this path's reason, which
                    # must win the key if a rule happens to use the same name.
                    {
                        "alert": key,
                        **_resolution_detail(key),
                        "reason": "no samples within the rule window",
                    },
                    dedupe_key=key,
                    cooldown_sec=0,
                    status="resolved",
                    history_episode=episode_id,
                    fence=fence,
                )
            except Exception:
                # One stuck resolution must not strand every other open incident.
                log.exception("stale breach resolution failed for %s", key)
        if _TRANSITIONS.is_firing(key):
            # The metric re-breached while the send was in flight and opened a
            # fresh incident: leave its state (and the bound the new ``observe``
            # just set) alone. Forgetting would untrack the live breach;
            # re-arming would overwrite its liveness clock with a backdated one
            # and set up a premature no-samples close.
            continue
        if not sent and fence is not None and not fence():
            # Paused or reconfigured during the post itself, which was refused:
            # the incident stays open, and no retry is counted.
            _TRANSITIONS.reinstate(key, marks[key])
            continue
        if sent or silent:
            # Confirmed close: without this, dynamic keys (per-user cost,
            # per-period budgets) each leave a ``_bounds`` entry behind forever.
            # A silent close is confirmed by construction — there was no
            # delivery that could have failed, so there is nothing to re-arm
            # for and the retry counting below would only keep the key coming
            # back for a card that will never be sent.
            _STALE_RETRY_ATTEMPTS.pop(key, None)
            # Nor may a recovery still queued for the key announce it again.
            _PENDING_RESOLUTIONS.pop(key, None)
            _TRANSITIONS.forget(key)
            _forget_resolution_detail(key, history_episode=episode_id)
            continue
        attempts = _STALE_RETRY_ATTEMPTS.get(key, 0) + 1
        if attempts >= _PENDING_RESOLUTION_MAX_ATTEMPTS:
            # Same bound as the pending queue, for the same reason: re-arming
            # after a failed send puts the key back in front of the *next*
            # sweep, so while the sink is down this loop re-posts every open
            # incident once a minute for as long as the process lives. Drop the
            # key instead. Unlike the pending queue there is nothing to keep
            # armed — a swept key is one nothing is evaluating any more, so
            # leaving it firing only guarantees it comes back next tick.
            _STALE_RETRY_ATTEMPTS.pop(key, None)
            _history.retry_terminated(
                key, episode_id=episode_id, reason="max_attempts", attempts=attempts
            )
            _TRANSITIONS.forget(key)
            _forget_resolution_detail(key, history_episode=episode_id)
            log.warning(
                "giving up on no-samples resolution for %s after %d attempts",
                key,
                attempts,
            )
            continue
        _STALE_RETRY_ATTEMPTS[key] = attempts
        # The sweep already dropped the key, so leaving it dropped would
        # lose the resolution outright. Re-arm stale enough that the *next*
        # sweep retries: plain re-arming would restart the staleness clock
        # and, with a long rule window, push the retry hours out while the
        # incident stays open.
        _TRANSITIONS.rearm(key, now, retry_in=_STALE_SWEEP_INTERVAL_SEC)
