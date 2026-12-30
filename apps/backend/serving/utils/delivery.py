"""Delivery transports: the gateway's built-in names and the providers extensions register.

The built-in email transports (:data:`BUILTIN_EMAIL_PROVIDERS`) are sent by
``serving.utils.email`` itself; every other transport is registered here by a
module listed in ``BACKEND_EXTENSIONS``.
"""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


@dataclass(frozen=True)
class EmailMessage:
    """Rendered account mail and optional scalar data for template transports."""

    to_email: str
    subject: str
    html_body: str
    text_body: str | None = None
    template: str = "notice"
    template_data: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        """Keep message metadata immutable after dispatch."""
        if self.template_data is not None:
            object.__setattr__(self, "template_data", MappingProxyType(dict(self.template_data)))


#: Why a message was not sent, as far as alerting cares:
#:
#: ``"recipient"``  this address alone: it bounced or is suppressed. The
#:                  provider took the gateway's request, so the transport works.
#: ``"settings"``   the transport's settings: missing, or credentials, an
#:                  account or a sender the provider refuses. No later message
#:                  goes out until an administrator changes them.
#: ``"transport"``  anything else: the provider was unreachable, rate-limiting
#:                  or failing, or refused a message without saying whose fault
#:                  it was. It may pass on its own.
DeliveryFailure = Literal["recipient", "settings", "transport"]


@dataclass(frozen=True)
class EmailDelivery:
    """What one send did: whether the transport took the message, and if not, why.

    ``reason`` is written for the administrator who has to fix the
    configuration: a sentence the gateway composed, naming at most a host, a
    port, the sender address or a provider's error code. It never carries the
    message, a credential, or free text a server sent back.
    """

    sent: bool
    reason: str | None = None
    #: What kind of failure an unsent message was (:data:`DeliveryFailure`), so
    #: an alert can tell a transport nobody can send through from one address
    #: that bounced. ``None`` when sent, and from a transport that does not say;
    #: :func:`report_delivery` reads that as ``"transport"``.
    failure: DeliveryFailure | None = None
    #: Whether the provider reported the address itself as undeliverable, so
    #: sending to it again is pointless. Narrower than a ``"recipient"``
    #: failure, which includes refusals that may pass, such as a full mailbox.
    address_invalid: bool = False


#: The structured log event every email and SMS send reports. The
#: ``outbound_delivery`` alert rule reads it: a failed send is returned to its
#: caller, not raised, so no other rule ever sees one.
DELIVERY_EVENT = "outbound_delivery"

_logger = logging.getLogger(__name__)
# A delivered message is reported at INFO, and it alone resets the alert's count
# and closes it, so LOG_LEVEL=WARNING must not filter it out before the alerting
# handler sees it.
_logger.setLevel(logging.INFO)


def report_delivery(
    channel: Literal["email", "sms"],
    provider: str,
    *,
    sent: bool,
    failure: DeliveryFailure | None = None,
    reason: str | None = None,
) -> None:
    """Log one send's outcome as a structured :data:`DELIVERY_EVENT` record.

    The record names the channel, the transport and the outcome, and for a
    failure its kind and the administrator's ``reason``. It never names the
    recipient or carries the message.
    """
    kind = None if sent else (failure or "transport")
    _logger.log(
        logging.INFO if sent else logging.WARNING,
        "%s delivery through %s: %s",
        channel,
        provider,
        "sent" if sent else f"not sent ({kind})",
        extra={
            "event": DELIVERY_EVENT,
            "delivery_channel": channel,
            "delivery_provider": provider,
            "delivery_sent": sent,
            "delivery_failure": kind,
            "delivery_reason": None if sent else reason,
        },
    )


@dataclass(frozen=True)
class EmailProvider:
    """Synchronous configuration check and email transport."""

    is_configured: Callable[[], bool]
    send: Callable[[EmailMessage], bool]


@dataclass(frozen=True)
class SmsProvider:
    """Synchronous configuration check and verification-code transport."""

    is_configured: Callable[[], bool]
    send: Callable[[str, str], bool]


#: The email transports the gateway provides itself, in the order the console
#: offers them: SMTP, and Cloudflare Email Sending's REST API. Neither is assumed;
#: an administrator selects one and configures it.
BUILTIN_EMAIL_PROVIDERS: tuple[str, ...] = ("smtp", "cloudflare")

#: Names an extension cannot register: the built-in transports, and the SMS
#: choice that turns phone delivery off.
_RESERVED_NAMES = frozenset({*BUILTIN_EMAIL_PROVIDERS, "none"})

_email_providers: dict[str, EmailProvider] = {}
_sms_providers: dict[str, SmsProvider] = {}
_PROVIDER_NAME = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)


def _validate_provider(
    name: str, is_configured: Callable[..., object], send: Callable[..., object]
) -> None:
    if not _PROVIDER_NAME.fullmatch(name):
        raise ValueError(f"Invalid delivery provider name: {name!r}")
    if name in _RESERVED_NAMES:
        raise ValueError(f"Delivery provider name is reserved: {name!r}")
    for callback in (is_configured, send):
        if (
            not callable(callback)
            or inspect.iscoroutinefunction(callback)
            or inspect.iscoroutinefunction(getattr(callback, "__call__", None))  # noqa: B004 - reject async callable objects
        ):
            raise TypeError(
                "Delivery providers require synchronous configuration and send callables"
            )


def _invalidate_config_choices() -> None:
    from serving.config.app_config_registry import invalidate_config_registry

    invalidate_config_registry()


def register_email_provider(
    name: str,
    *,
    is_configured: Callable[[], bool],
    send: Callable[[EmailMessage], bool],
) -> None:
    """Register an extension-owned email transport without replacing another."""
    _validate_provider(name, is_configured, send)
    if name in _email_providers:
        raise ValueError(f"Email provider already registered: {name!r}")
    _email_providers[name] = EmailProvider(is_configured=is_configured, send=send)
    _invalidate_config_choices()


def register_sms_provider(
    name: str,
    *,
    is_configured: Callable[[], bool],
    send: Callable[[str, str], bool],
) -> None:
    """Register an extension-owned verification transport without replacement."""
    _validate_provider(name, is_configured, send)
    if name in _sms_providers:
        raise ValueError(f"SMS provider already registered: {name!r}")
    _sms_providers[name] = SmsProvider(is_configured=is_configured, send=send)
    _invalidate_config_choices()


def email_provider_names() -> tuple[str, ...]:
    """Return the built-in and explicitly registered email provider choices."""
    return (*BUILTIN_EMAIL_PROVIDERS, *sorted(_email_providers))


def sms_provider_names() -> tuple[str, ...]:
    """Return the disabled choice and explicitly registered SMS providers."""
    return ("none", *sorted(_sms_providers))


def get_email_provider(name: str) -> EmailProvider | None:
    """Look up an extension email provider without enabling a fallback."""
    return _email_providers.get(name)


def get_sms_provider(name: str) -> SmsProvider | None:
    """Look up an extension SMS provider without enabling a fallback."""
    return _sms_providers.get(name)
