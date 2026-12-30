"""Transport boundaries keep extension-owned delivery out of base deployments."""

from unittest.mock import Mock

import pytest

from serving.config.settings import settings
from serving.utils import delivery, email, sms


@pytest.fixture(autouse=True)
def isolated_delivery_providers(monkeypatch):
    monkeypatch.setattr(delivery, "_email_providers", {})
    monkeypatch.setattr(delivery, "_sms_providers", {})
    delivery._invalidate_config_choices()
    yield
    delivery._invalidate_config_choices()


@pytest.mark.parametrize(
    ("register", "name"),
    [
        *(
            (delivery.register_email_provider, name)
            for name in ("smtp", "cloudflare", "none", "", "Acme", "acme-provider", "acme.provider")
        ),
        (delivery.register_sms_provider, "none"),
        (delivery.register_sms_provider, "Acme"),
    ],
)
def test_provider_registration_rejects_reserved_and_invalid_names(register, name):
    with pytest.raises(ValueError):
        register(name, is_configured=lambda: True, send=Mock(return_value=True))


@pytest.mark.parametrize(
    "register", [delivery.register_email_provider, delivery.register_sms_provider]
)
def test_provider_registration_cannot_replace_existing_transport(register):
    register("example", is_configured=lambda: True, send=Mock(return_value=True))
    with pytest.raises(ValueError, match="already registered"):
        register("example", is_configured=lambda: True, send=Mock(return_value=True))


@pytest.mark.parametrize(
    "register", [delivery.register_email_provider, delivery.register_sms_provider]
)
@pytest.mark.parametrize("field", ["is_configured", "send"])
def test_provider_registration_rejects_async_callbacks(register, field):
    async def asynchronous(*args):
        return True

    callbacks = {"is_configured": lambda: True, "send": Mock(return_value=True)}
    callbacks[field] = asynchronous
    with pytest.raises(TypeError, match="synchronous"):
        register("example", **callbacks)


@pytest.mark.parametrize("provider", ["smtp", "missing_extension"])
def test_unconfigured_email_never_attempts_delivery(monkeypatch, provider):
    monkeypatch.setattr(settings, "email_provider", provider)
    monkeypatch.setattr(settings, "smtp_user", "")
    monkeypatch.setattr(settings, "smtp_password", "")
    smtp = Mock()
    monkeypatch.setattr(email.smtplib, "SMTP", smtp)

    assert not email.is_email_enabled()
    assert not email.send_email("user@example.org", "subject", "<p>body</p>", "body")
    smtp.assert_not_called()


@pytest.mark.parametrize("registered,configured", [(False, False), (True, False), (True, True)])
def test_email_extension_failure_never_falls_back_to_smtp(monkeypatch, registered, configured):
    monkeypatch.setattr(settings, "email_provider", "example_mail")
    monkeypatch.setattr(settings, "smtp_user", "test-user")
    monkeypatch.setattr(settings, "smtp_password", "test-password")
    smtp = Mock()
    send = Mock(return_value=False)
    monkeypatch.setattr(email.smtplib, "SMTP", smtp)
    if registered:
        delivery.register_email_provider(
            "example_mail", is_configured=lambda: configured, send=send
        )

    assert not email.send_email("user@example.org", "subject", "<p>body</p>", "body")
    assert send.call_count == int(registered and configured)
    smtp.assert_not_called()


@pytest.mark.parametrize("recipient", [None, "   "])
def test_missing_address_never_reaches_extension(monkeypatch, recipient):
    monkeypatch.setattr(settings, "email_provider", "example_mail")
    send = Mock(return_value=True)
    delivery.register_email_provider("example_mail", is_configured=lambda: True, send=send)

    assert not email.send_email(recipient, "subject", "<p>body</p>", "body")
    send.assert_not_called()


@pytest.mark.parametrize(
    "function,args",
    [
        (email.send_account_deleted_email, ("user@example.org",)),
        (email.send_email_changed_email, ("old@example.org", "new@example.org")),
        (email.send_password_changed_email, ("user@example.org",)),
        (email.send_phone_bound_email, ("user@example.org", "+15550100")),
    ],
)
def test_notices_pass_rendered_body_to_extension(monkeypatch, function, args):
    monkeypatch.setattr(settings, "email_provider", "example_mail")
    send = Mock(return_value=True)
    delivery.register_email_provider("example_mail", is_configured=lambda: True, send=send)

    assert function(*args)
    message = send.call_args.args[0]
    assert message.to_email == args[0]
    assert message.template == "notice"
    assert message.template_data is None
    assert message.html_body and message.text_body


@pytest.mark.parametrize(
    "enabled,provider,registered,configured,expected",
    [
        (False, "example_sms", True, True, False),
        (True, "none", True, True, False),
        (True, "example_sms", False, True, False),
        (True, "example_sms", True, False, False),
        (True, "example_sms", True, True, True),
    ],
)
def test_sms_requires_opt_in_and_selected_configured_extension(
    monkeypatch, enabled, provider, registered, configured, expected
):
    monkeypatch.setattr(settings, "sms_auth_enabled", enabled)
    monkeypatch.setattr(settings, "sms_provider", provider)
    send = Mock(return_value=True)
    if registered:
        delivery.register_sms_provider("example_sms", is_configured=lambda: configured, send=send)

    assert sms.is_sms_enabled() is expected
    assert sms.send_verification_sms("+12025550123", "123456") is expected
    if expected:
        send.assert_called_once_with("+12025550123", "123456")
    else:
        send.assert_not_called()


def _delivery_records(caplog) -> list:
    return [r for r in caplog.records if getattr(r, "event", None) == delivery.DELIVERY_EVENT]


@pytest.mark.parametrize("sent", [True, False])
def test_each_sms_attempt_is_reported_without_the_number_or_code(monkeypatch, caplog, sent):
    caplog.set_level("INFO", logger="serving.utils.delivery")
    monkeypatch.setattr(settings, "sms_auth_enabled", True)
    monkeypatch.setattr(settings, "sms_provider", "example_sms")
    delivery.register_sms_provider(
        "example_sms", is_configured=lambda: True, send=Mock(return_value=sent)
    )

    sms.send_verification_sms("+12025550123", "123456")

    [record] = _delivery_records(caplog)
    assert (record.delivery_channel, record.delivery_provider) == ("sms", "example_sms")
    assert record.delivery_sent is sent
    assert record.delivery_failure == (None if sent else "transport")
    text = " ".join(str(value) for value in vars(record).values())
    assert "2025550123" not in text and "123456" not in text


def test_an_sms_provider_that_raises_is_reported_and_still_raises(monkeypatch, caplog):
    caplog.set_level("INFO", logger="serving.utils.delivery")
    monkeypatch.setattr(settings, "sms_auth_enabled", True)
    monkeypatch.setattr(settings, "sms_provider", "example_sms")
    delivery.register_sms_provider(
        "example_sms", is_configured=lambda: True, send=Mock(side_effect=RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError):
        sms.send_verification_sms("+12025550123", "123456")

    [record] = _delivery_records(caplog)
    assert (record.delivery_sent, record.delivery_failure) == (False, "transport")


def test_a_delivered_message_is_reported_when_the_root_logger_is_at_warning(caplog):
    """Only a success closes the alert, so LOG_LEVEL must not filter it out."""
    caplog.set_level("WARNING")  # the root logger, as LOG_LEVEL sets it
    caplog.handler.setLevel("NOTSET")  # but, like the alerting handler, filter nothing

    delivery.report_delivery("email", "cloudflare", sent=True)

    [record] = _delivery_records(caplog)
    assert record.delivery_sent is True


def test_sms_turned_off_is_not_reported_as_a_delivery(monkeypatch, caplog):
    caplog.set_level("INFO", logger="serving.utils.delivery")
    monkeypatch.setattr(settings, "sms_auth_enabled", False)

    assert sms.send_verification_sms("+12025550123", "123456") is False
    assert _delivery_records(caplog) == []
