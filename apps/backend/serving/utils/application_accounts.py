"""Application accounts: an application has the gateway make accounts for its users.

An application this deployment allows (:data:`ENV_ACCOUNT_APPLICATIONS`) may
ask for an API key on an account of one of its own users, without that user
signing up here. One request, from the application's server
(``POST /v1/auth/application-accounts``), carries:

- ``application``: its name, the host of its API key authorization callback,
  as reserved models and application secrets name it;
- its secret in ``X-Application-Secret``, one of those listed for it in
  ``API_KEY_AUTHORIZATION_APPLICATION_SECRETS``, compared in constant time;
- ``handle``: a random value the application made for its user and sends
  unchanged every time (:data:`HANDLE_PATTERN`).

The gateway binds each ``(application, handle)`` to one account, which it makes
the first time, and answers an API key on it. The key is the kind an
application receives through API key authorization
(:func:`~serving.utils.key_authorization.application_key_metadata`), so it
reaches the models reserved for that application. The account keeps one such
key, the newest: each request revokes the ones before it.

The account has no email, password or phone, so nobody signs in to it here until
its user opens it (``POST /v1/auth/application-accounts/open``). It carries a login name (:data:`LOGIN_NAME_PREFIX` and random characters), as a
service account does: the mark of an account someone this deployment trusts
vouched for, which ``phone_identity_unverified`` reads. It confirmed nothing at
sign-up here (``signup_consent`` ``none``), so none of its requests is
exported for research unless its user consents after opening it. An owner who
revokes the application's key disconnects the application from the account.

A handle is matched to its binding and nothing else, never to an email or any
other account, so an application reaches only the accounts it made and those
whose owner linked them: the owner signs in here, is told on ``/authorize`` that
the application may have a key, and the application binds its handle with the
identity token of that sign-in (``POST /v1/auth/application-accounts/link``). The
handle is stored only as a SHA-256 digest. How many accounts each application
may make an hour is :data:`ENV_ACCOUNTS_PER_HOUR`.
"""

from __future__ import annotations

import hashlib
import re
import secrets

from serving.config.app_config import config_value

#: The Admin setting listing the applications that may have accounts made.
ENV_ACCOUNT_APPLICATIONS = "API_KEY_AUTHORIZATION_ACCOUNT_APPLICATIONS"

#: The Admin setting bounding how many accounts one application makes an hour.
ENV_ACCOUNTS_PER_HOUR = "API_KEY_AUTHORIZATION_ACCOUNTS_PER_HOUR"

#: Used when the setting is unset or unreadable.
DEFAULT_ACCOUNTS_PER_HOUR = 60

#: A handle: URL-safe characters, long enough to be random rather than a name.
HANDLE_PATTERN = re.compile(r"[A-Za-z0-9_-]{32,128}")

#: How the login name of an account an application made begins.
LOGIN_NAME_PREFIX = "app-"


def _entries(raw: str) -> list[str]:
    """The comma-separated items of a setting, trimmed and lowercased, blanks dropped."""
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def account_applications() -> frozenset[str]:
    """The applications that may have accounts made; empty turns the endpoint off."""
    return frozenset(_entries(config_value(ENV_ACCOUNT_APPLICATIONS) or ""))


def validate_account_applications_setting(raw: str) -> None:
    """Refuse a value of :data:`ENV_ACCOUNT_APPLICATIONS` with an entry that can never match.

    The registry's validator: each entry must name an application as its
    secret does, by the host of its callback.

    Raises:
        ValueError: An entry is not a host as the consent page shows it.
    """
    # Imported here: the settings registry imports this module's validator,
    # and reserved_models reads settings.
    from serving.reserved_models import application_problem

    for number, entry in enumerate(_entries(raw), start=1):
        problem = application_problem(entry)
        if problem is not None:
            raise ValueError(f"entry {number} {problem}")


def accounts_per_hour() -> int:
    """How many accounts one application may make an hour; 0 makes none."""
    try:
        value = int(str(config_value(ENV_ACCOUNTS_PER_HOUR)).strip())
    except (TypeError, ValueError):
        return DEFAULT_ACCOUNTS_PER_HOUR
    return max(value, 0)


def valid_handle(handle: object) -> bool:
    """Whether *handle* is a well-formed handle."""
    return isinstance(handle, str) and bool(HANDLE_PATTERN.fullmatch(handle))


def handle_hash(handle: str) -> str:
    """The SHA-256 of *handle*, hex: all that is stored of it."""
    return hashlib.sha256(handle.encode("ascii")).hexdigest()


def new_login_name() -> str:
    """A login name for an account an application made: the prefix and 20 random characters."""
    return f"{LOGIN_NAME_PREFIX}{secrets.token_hex(10)}"


def key_notes(application: str) -> str:
    """The note stored on a key an application had made for an account it made."""
    return f"Created for an account {application} made"
