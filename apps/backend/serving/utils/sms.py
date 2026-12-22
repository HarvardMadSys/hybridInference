"""Select a verification-message provider without coupling account policy to it."""

from serving.config.settings import settings
from serving.utils.delivery import get_sms_provider, report_delivery


def is_sms_enabled() -> bool:
    """Require an explicit opt-in and a configured delivery provider."""
    if not settings.sms_auth_enabled:
        return False
    provider = get_sms_provider(settings.sms_provider)
    return provider is not None and provider.is_configured()


def send_verification_sms(phone: str, code: str) -> bool:
    """Dispatch one verification message using the selected provider.

    Each attempt is reported (:func:`~serving.utils.delivery.report_delivery`),
    so a provider that stops sending raises an alert instead of only failing
    the sign-ins that wait for a code. A provider says only whether it sent,
    so every failure counts as the transport's.
    """
    if not is_sms_enabled():
        return False
    name = settings.sms_provider
    provider = get_sms_provider(name)
    if provider is None:
        return False
    try:
        sent = bool(provider.send(phone, code))
    except Exception:
        report_delivery("sms", name, sent=False, reason=f"The {name} SMS provider raised an error.")
        raise
    report_delivery(
        "sms",
        name,
        sent=sent,
        reason=None if sent else f"The {name} SMS provider did not send the message.",
    )
    return sent
