"""The security notices an account's owner relies on, and the sender under them.

"Your password was changed", "your sign-in email was changed" and "your
account was deleted" are how an owner learns someone else used their session.
None had a test. What matters: each goes to the right address (an email
change notifies the address that *lost* the account), says what happened and
whom to contact, and quotes user-controlled text escaped in the HTML part.
``send_email`` itself is checked against a stand-in SMTP server.
"""

from __future__ import annotations

import ssl
from types import SimpleNamespace
from typing import TYPE_CHECKING, ClassVar

import pytest

from serving.utils import email as email_mod

if TYPE_CHECKING:
    from email.message import Message


class FakeSMTP:
    """Records what ``smtplib.SMTP`` was asked to do."""

    sent: ClassVar[list[Message]] = []
    calls: ClassVar[list[str]] = []
    fail_with: ClassVar[Exception | None] = None

    def __init__(self, host: str, port: int, timeout: float) -> None:
        type(self).calls.append(f"connect {host}:{port}")

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def starttls(self, context: ssl.SSLContext | None = None) -> None:
        # Without a context, starttls() checks neither certificate nor name.
        verifying = (
            context is not None
            and context.verify_mode == ssl.CERT_REQUIRED
            and context.check_hostname
        )
        type(self).calls.append("starttls" if verifying else "starttls (unverified)")

    def login(self, user: str, password: str) -> None:
        type(self).calls.append(f"login {user}")

    def send_message(self, msg: Message) -> None:
        if type(self).fail_with is not None:
            raise type(self).fail_with
        type(self).sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.calls, FakeSMTP.fail_with = [], [], None
    monkeypatch.setattr(email_mod.smtplib, "SMTP", FakeSMTP)
    for name, value in {
        "email_provider": "smtp",
        "smtp_host": "smtp.test",
        "smtp_port": 587,
        "smtp_user": "mailer",
        "smtp_password": "pw",
        "smtp_from_email": "noreply@acme.test",
        "smtp_from_name": "Acme",
        "frontend_url": "https://console.acme.test",
    }.items():
        monkeypatch.setattr(email_mod.settings, name, value, raising=False)
    monkeypatch.setattr(
        email_mod,
        "get_site_identity",
        lambda: SimpleNamespace(name="Acme", support_email="help@acme.test"),
    )
    return FakeSMTP


def _parts(msg: Message) -> dict[str, str]:
    return {
        part.get_content_type(): part.get_payload(decode=True).decode()
        for part in msg.walk()
        if not part.is_multipart()
    }


# --- send_email ----------------------------------------------------------------


def test_a_message_is_sent_over_tls_with_both_parts(smtp):
    assert email_mod.send_email("owner@example.com", "Hi", "<p>html</p>", "text") is True

    assert smtp.calls == ["connect smtp.test:587", "starttls", "login mailer"]
    [msg] = smtp.sent
    assert (msg["To"], msg["Subject"], msg["From"]) == (
        "owner@example.com",
        "Hi",
        "Acme <noreply@acme.test>",
    )
    assert _parts(msg) == {"text/plain": "text", "text/html": "<p>html</p>"}


@pytest.mark.parametrize("recipient", [None, "", "   "])
def test_an_account_without_an_address_sends_nothing(smtp, recipient):
    assert email_mod.send_email(recipient, "Hi", "<p>x</p>", "x") is False
    assert smtp.calls == []


def test_unconfigured_smtp_sends_nothing(smtp, monkeypatch):
    monkeypatch.setattr(email_mod.settings, "smtp_password", "")

    assert email_mod.send_email("owner@example.com", "Hi", "<p>x</p>", "x") is False
    assert smtp.calls == []


def test_a_delivery_failure_is_reported_not_raised(smtp):
    smtp.fail_with = OSError("connection reset")

    assert email_mod.send_email("owner@example.com", "Hi", "<p>x</p>", "x") is False


# --- the notices -----------------------------------------------------------------

HOSTILE = 'evil"<script>alert(1)</script>@example.com'


def _only_message(smtp) -> tuple[Message, dict[str, str]]:
    [msg] = smtp.sent
    return msg, _parts(msg)


def test_an_email_change_notifies_the_address_that_lost_the_account(smtp):
    assert email_mod.send_email_changed_email("old@example.com", "new@example.com") is True

    msg, parts = _only_message(smtp)
    assert msg["To"] == "old@example.com"
    assert msg["Subject"] == "Your Acme sign-in email was changed"
    for body in parts.values():
        assert "old@example.com" in body and "new@example.com" in body
        assert "help@acme.test" in body


@pytest.mark.parametrize(
    ("first", "verb"), [(False, "changed"), (True, "set")], ids=["changed", "first-set"]
)
def test_a_password_change_says_what_happened_and_how_to_recover(smtp, first, verb):
    assert email_mod.send_password_changed_email("owner@example.com", first_password=first)

    msg, parts = _only_message(smtp)
    assert msg["To"] == "owner@example.com"
    assert msg["Subject"] == f"Your Acme password was {verb}"
    assert 'href="https://console.acme.test/forgot-password"' in parts["text/html"]
    assert "https://console.acme.test/forgot-password" in parts["text/plain"]
    assert "signed out" in parts["text/plain"]


def test_a_bound_phone_is_named_by_its_last_four_digits_and_how_to_remove_it(smtp):
    assert email_mod.send_phone_bound_email("owner@example.com", "+8613812345678") is True

    msg, parts = _only_message(smtp)
    assert msg["To"] == "owner@example.com"
    assert msg["Subject"] == "A mobile number was added to your Acme account"
    for body in parts.values():
        assert "ending in 5678" in body
        assert "13812345678" not in body
        assert "help@acme.test" in body
    assert 'href="https://console.acme.test/dashboard/settings"' in parts["text/html"]
    assert "https://console.acme.test/dashboard/settings" in parts["text/plain"]


def test_a_member_of_an_organization_is_told_how_its_account_signs_in(smtp):
    """In place of a reset link: the account has no password."""
    assert email_mod.send_sso_sign_in_email("member@example.edu", "Example <University>")

    msg, parts = _only_message(smtp)
    assert msg["To"] == "member@example.edu"
    assert msg["Subject"] == "How to sign in to your Acme account"
    assert "has no password" in parts["text/plain"]
    assert "Example <University>" in parts["text/plain"]
    assert "https://console.acme.test/login" in parts["text/plain"]
    # The name of the organization is text, never markup.
    assert "Example &lt;University&gt;" in parts["text/html"]
    assert "<University>" not in parts["text/html"]
    assert "reset-password" not in parts["text/html"] + parts["text/plain"]


def test_a_deletion_tells_the_deleted_address(smtp):
    assert email_mod.send_account_deleted_email("owner@example.com") is True

    msg, parts = _only_message(smtp)
    assert msg["To"] == "owner@example.com"
    assert msg["Subject"] == "Your Acme account has been deleted"
    assert "revoked" in parts["text/plain"] and "help@acme.test" in parts["text/plain"]


def test_without_a_support_address_the_notice_points_at_the_administrator(smtp, monkeypatch):
    monkeypatch.setattr(
        email_mod, "get_site_identity", lambda: SimpleNamespace(name="Acme", support_email="")
    )

    email_mod.send_account_deleted_email("owner@example.com")

    _, parts = _only_message(smtp)
    assert "contact the administrator" in parts["text/plain"]


def test_a_sign_up_link_says_someone_signed_up_and_how_to_leave_it(smtp):
    """Whoever signs up types the address: the mail does not take its reader for them."""
    assert email_mod.send_verification_email("new@example.com", "tok-1", "https://api.acme.test")

    msg, parts = _only_message(smtp)
    assert msg["To"] == "new@example.com"
    assert msg["Subject"] == "Verify your email address for Acme"
    for body in parts.values():
        assert "Someone signed up for Acme with this email address. If that was you" in body
        assert "If it was not you, ignore this email and do not verify the address." in body
        assert "Welcome" not in body and "Thank you for signing up" not in body
    assert 'href="https://console.acme.test/verify-email?token=tok-1"' in parts["text/html"]
    assert "https://console.acme.test/verify-email?token=tok-1" in parts["text/plain"]


def test_a_bind_link_says_an_existing_account_asked_and_names_it(smtp):
    """Not the sign-up mail: the address's owner must be able to tell whose account it is."""
    assert email_mod.send_bind_email_verification(
        "new@example.com", "tok-1", "https://api.acme.test", account_email="mallory@example.org"
    )

    msg, parts = _only_message(smtp)
    assert msg["To"] == "new@example.com"
    assert msg["Subject"] == "Confirm adding this address to an existing Acme account"
    for body in parts.values():
        assert "existing Acme account" in body
        assert "mallory@example.org" in body
        assert "Only if that is your own account" in body
        # Opening the link adds nothing: the account confirms it, signed in.
        assert "where you are signed in to it, and confirm there" in body
        assert "added only when that account confirms it, and nothing changes" in body
        assert "signing up" not in body and "Welcome" not in body
    assert 'href="https://console.acme.test/verify-email?token=tok-1"' in parts["text/html"]
    assert "https://console.acme.test/verify-email?token=tok-1" in parts["text/plain"]


def test_a_bind_link_names_an_account_without_an_email_by_its_username(smtp):
    # The first-run administrator adding its first address.
    assert email_mod.send_bind_email_verification(
        "new@example.com",
        "tok-1",
        "https://api.acme.test",
        account_login_name="admin",
        account_phone="+8613812345678",
    )

    _, parts = _only_message(smtp)
    for body in parts.values():
        assert "the one that signs in with the username admin." in body
        assert "5678" not in body


def test_a_bind_link_names_a_phone_account_by_its_last_four_digits(smtp):
    assert email_mod.send_bind_email_verification(
        "new@example.com", "tok-1", "https://api.acme.test", account_phone="+8613812345678"
    )

    _, parts = _only_message(smtp)
    for body in parts.values():
        assert "mobile number ending in 5678" in body
        assert "13812345678" not in body


@pytest.mark.parametrize(
    "send",
    [
        lambda: email_mod.send_email_changed_email("old@example.com", HOSTILE),
        lambda: email_mod.send_email_changed_email(HOSTILE, "new@example.com"),
        lambda: email_mod.send_account_deleted_email(HOSTILE),
        lambda: email_mod.send_bind_email_verification(
            "new@example.com", "tok-1", "https://api.acme.test", account_email=HOSTILE
        ),
    ],
    ids=["new-address", "old-address", "deleted-address", "binding-account"],
)
def test_an_address_is_escaped_in_the_html(smtp, send):
    send()

    _, parts = _only_message(smtp)
    assert "<script>" not in parts["text/html"]
    assert "&lt;script&gt;" in parts["text/html"]


def test_a_signup_notice_shows_every_signup_field_as_text(smtp):
    """The admins' new-signup notice quotes an anonymous form.

    Sent from the deployment's own domain, an unescaped display name could
    plant a link or a tracking pixel in it; the use case was escaped, the name
    was not.
    """
    name = '<a href="https://evil.test/login">Verify</a>'
    user_id = 'u-1"><img src=x>'
    assert email_mod.send_new_registration_admin_email(
        "admin@acme.test",
        user_email=HOSTILE,
        user_name=name,
        user_id=user_id,
        use_case="line one\n<b>line two</b>",
    )

    msg, parts = _only_message(smtp)
    assert msg["To"] == "admin@acme.test"
    html = parts["text/html"]
    for raw in (name, "<script>", "<img", "<b>"):
        assert raw not in html
    assert "&lt;a href=&quot;https://evil.test/login&quot;&gt;Verify&lt;/a&gt;" in html
    assert "&lt;script&gt;" in html
    assert "u-1&quot;&gt;&lt;img src=x&gt;" in html
    assert "line one<br>&lt;b&gt;line two&lt;/b&gt;" in html
    # The plain-text part is text already: it shows what was submitted, each
    # further line of it indented.
    text = parts["text/plain"]
    assert f"Email: {HOSTILE}" in text
    assert f"Name: {name}" in text
    assert f"User ID: {user_id}" in text
    assert "line one\n    <b>line two</b>" in text


#: Lines a signup could carry to pass for the notice's own: a review link ahead
#: of the real one, and a second "User ID:".
FORGED_LINES = ("Review at: https://evil.test/approve", "User ID: 01FORGED")


@pytest.mark.parametrize(
    "line_break",
    ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"],
    ids=["lf", "crlf", "cr", "vt", "ff", "nel", "line separator", "paragraph separator"],
)
def test_a_signup_notice_never_lets_a_users_text_start_a_line(smtp, line_break):
    """Each further line of what a user supplied is indented in the plain-text part.

    The use case keeps its line breaks, and a line of it used to start a line
    of the notice, where it could pass for one of the notice's own, such as a
    review link ahead of the real one. Every field the user supplied is held
    to that, at every break a mail client may start a line at.
    """
    forged = line_break.join(("", *FORGED_LINES))
    assert email_mod.send_new_registration_admin_email(
        "admin@acme.test",
        user_email=f"new@example.com{forged}",
        user_name=f"Ada{forged}",
        user_id="01REAL",
        use_case=f"Research{forged}",
    )

    _, parts = _only_message(smtp)
    lines = parts["text/plain"].splitlines()
    # The notice's own lines are the only ones that start with its labels ...
    assert [line for line in lines if line.startswith("Review at:")] == [
        "Review at: https://console.acme.test/dashboard/admin"
    ]
    assert [line for line in lines if line.startswith("User ID:")] == ["User ID: 01REAL"]
    # ... and what the user wrote is all still there, under its field.
    for forged_line in FORGED_LINES:
        assert lines.count(f"    {forged_line}") == 3
    assert "Use case: Research" in lines


def test_a_rejection_reason_is_shown_as_text(smtp):
    reason = "Please reapply from your <work> address & mention the lab"
    assert email_mod.send_rejection_email("owner@example.com", reason)

    _, parts = _only_message(smtp)
    assert "<work>" not in parts["text/html"]
    assert "from your &lt;work&gt; address &amp; mention the lab" in parts["text/html"]
    assert f"Reason: {reason}" in parts["text/plain"]
