"""Models reserved for an application that holds its users' API keys.

An application listed for API key authorization (:mod:`serving.utils.key_authorization`),
such as a coding agent, receives an ordinary API key on each user's own
account. A deployment may want a few models to be offered through that
application and nowhere else. Two settings say so:

    API_KEY_AUTHORIZATION_RESERVED_MODELS=agent.example.org=model-a,agent.example.org=model-b
    API_KEY_AUTHORIZATION_APPLICATION_SECRETS=agent.example.org=<secret>

Each entry of :data:`ENV_RESERVED_MODELS` is ``<application>=<model>``. The
application is named the way the consent page names it and the way its keys
are named: by its callback's host (``Callback.host``, with the port only when
it is not the scheme's default). The model is a canonical model id.

**A request reaches a reserved model with two things.** One is an API key the
application created through API key authorization. A key says which
application created it in its ``metadata``
(:func:`serving.utils.key_authorization.key_metadata`), which only the
exchange and an administrator can write, and the auth lookups read it as
``key_application``. The other is the application's secret, from
:data:`ENV_APPLICATION_SECRETS`, in the :data:`SECRET_HEADER` request header.

The key alone is not enough because the user can read it: on the console's API
keys page, and wherever the application runs the user's code beside it. The
secret is the application's own. Its server adds it to the requests it sends
and never shows it to a user, so the key copied into another program reaches
every model its account may use except the reserved ones. An application with
no secret configured reaches no reserved model.

The auth dependency checks both when a request arrives and names the
application in the user context under :data:`KEY_APPLICATION_KEY`, only when
the request is attributed to the presented key. The access check
(:func:`serving.model_access.model_access_denial`) reads that name and never
sees the secret.

**A reservation offers the model through its applications, and to administrators.**
An administrator reaches every reserved model with any of their credentials, so
that whoever runs the deployment can see and try what it serves. A reserved
model is refused to every other caller: another API key of the same account, the
console's own session, an inference grant, an anonymous caller.
The application's requests are not held to the role the model requires, so a
model kept for internal accounts everywhere else is offered to every user of
the application; removing the reservation returns it to its role. Every other
rule still applies to them: the account's and the organization's disabled
models, the key's, the project's and the user tags' allowlists, and the
account's quota.

**What it does not do.** The application decides which program its server
sends requests for. One that relays whatever its users run reaches the model
for them.
"""

from __future__ import annotations

import hmac
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from serving.config.app_config import config_value
from serving.config.settings import has_role
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = get_logger(__name__)

#: The Admin setting listing ``<application>=<model>`` reservations.
ENV_RESERVED_MODELS = "API_KEY_AUTHORIZATION_RESERVED_MODELS"

#: The Admin setting listing ``<application>=<secret>`` pairs. An application
#: may have several, so that a secret can be replaced without an outage.
ENV_APPLICATION_SECRETS = "API_KEY_AUTHORIZATION_APPLICATION_SECRETS"

#: The request header an application sends its secret in.
SECRET_HEADER = "X-Application-Secret"

#: The shortest secret accepted. A shorter one is a password, not a secret.
MIN_SECRET_LENGTH = 32

#: Where the user context names the application a request comes from: the one
#: that created the presented key, when the request also carries its secret.
#: Absent for every other caller.
KEY_APPLICATION_KEY = "key_application"

#: The column the auth lookups name the application that created the key in.
KEY_APPLICATION_COLUMN = "key_application"

_SEPARATOR = "="


def _entries(raw: str) -> list[str]:
    """The comma-separated items of a setting, trimmed, blanks dropped."""
    return [item.strip() for item in raw.split(",") if item.strip()]


def _split(entry: str) -> tuple[str, str]:
    """Split an entry into its application and what is said of it.

    The application ends at the first ``=``: a host has none, and a model id
    or a secret may. An entry with no ``=`` names no application.
    """
    application, separator, value = entry.partition(_SEPARATOR)
    if not separator:
        return "", entry.strip()
    return application.strip().lower(), value.strip()


def application_problem(application: str) -> str | None:
    """Return why *application* is not a callback host as the consent page shows it."""
    # Imported here: the settings registry imports this module's validators,
    # and key_authorization reads settings.
    from serving.utils.key_authorization import parse_callback

    try:
        host = parse_callback(f"https://{application}/", allow_query=False).host
    except ValueError as exc:
        return f"names an application that {exc}"
    if host != application:
        hint = f", such as {host}" if application.startswith(host) else ""
        return (
            f"must name the application by its callback's host as the consent page shows it{hint}"
        )
    return None


def validate_reserved_models_setting(raw: str) -> None:
    """Refuse a value of :data:`ENV_RESERVED_MODELS` with an entry that says too little.

    The registry's validator: Admin refuses the value instead of storing an
    entry that would hide a model from everyone, or reserve nothing.

    Raises:
        ValueError: An entry is not ``<application>=<model>``, or its
            application is not a host as the consent page shows it.
    """
    for number, entry in enumerate(_entries(raw), start=1):
        application, model = _split(entry)
        if not application or not model:
            raise ValueError(
                f"entry {number} must be <application>=<model>, such as agent.example.org=model-a"
            )
        problem = application_problem(application)
        if problem is not None:
            raise ValueError(f"entry {number} {problem}")


def _secret_problem(secret: str) -> str | None:
    """Return why *secret* cannot be an application's secret."""
    if len(secret) < MIN_SECRET_LENGTH:
        return f"needs a secret of at least {MIN_SECRET_LENGTH} characters"
    if any(not 0x21 <= ord(char) <= 0x7E for char in secret):
        return "needs a secret of printable ASCII characters without spaces"
    return None


def validate_application_secrets_setting(raw: str) -> None:
    """Refuse a value of :data:`ENV_APPLICATION_SECRETS` with an entry that cannot be used.

    The registry's validator. The messages never quote a secret: Admin shows
    them, and logs keep them.

    Raises:
        ValueError: An entry is not ``<application>=<secret>``, its application
            is not a host as the consent page shows it, or its secret is too
            short or not sendable in a header.
    """
    for number, entry in enumerate(_entries(raw), start=1):
        application, secret = _split(entry)
        if not application or not secret:
            raise ValueError(f"entry {number} must be <application>=<secret>")
        problem = application_problem(application) or _secret_problem(secret)
        if problem is not None:
            raise ValueError(f"entry {number} {problem}")


@lru_cache(maxsize=8)
def _parse(raw: str) -> dict[str, frozenset[str]]:
    """Return ``{model: applications}`` for a raw setting value.

    Cached by the raw value, so the access check, which runs for every model a
    listing considers, parses a setting once and sees a change at once.

    An entry that cannot be read reserves its model for no application. The
    validator keeps Admin from storing one, but an environment value is not
    validated there, and reading a typo as "not reserved" would publish a model
    the deployment meant to keep back.
    """
    reserved: dict[str, set[str]] = {}
    for entry in _entries(raw):
        application, model = _split(entry)
        if not model:
            logger.warning(
                "reserved_model_entry_ignored",
                extra={"reason": f"{ENV_RESERVED_MODELS} has an entry that names no model"},
            )
            continue
        applications = reserved.setdefault(model, set())
        if application:
            applications.add(application)
        else:
            logger.warning(
                "reserved_model_without_application",
                extra={
                    "reason": f"{ENV_RESERVED_MODELS} reserves {model!r} for no application; "
                    "only administrators can use it"
                },
            )
    return {model: frozenset(applications) for model, applications in reserved.items()}


def reserved_models() -> Mapping[str, frozenset[str]]:
    """Return the applications each reserved model is reserved for, by canonical id."""
    return _parse(config_value(ENV_RESERVED_MODELS) or "")


@lru_cache(maxsize=8)
def _parse_secrets(raw: str) -> dict[str, tuple[bytes, ...]]:
    """Return ``{application: secrets}`` for a raw setting value.

    An entry that cannot be used is left out, which leaves its application
    with one secret fewer and never with a weaker one. Nothing here logs the
    entry: it holds a secret.
    """
    secrets: dict[str, list[bytes]] = {}
    for number, entry in enumerate(_entries(raw), start=1):
        application, secret = _split(entry)
        if not application or not secret or _secret_problem(secret) is not None:
            logger.warning(
                "application_secret_ignored",
                extra={"reason": f"{ENV_APPLICATION_SECRETS} entry {number} cannot be used"},
            )
            continue
        secrets.setdefault(application, []).append(secret.encode())
    return {application: tuple(values) for application, values in secrets.items()}


def _secret_matches(application: str, presented: Any) -> bool:
    """Whether *presented* is one of *application*'s secrets.

    Compared in constant time, against every secret of the application, so the
    time taken says nothing about which one matched or how much of it.
    """
    if not isinstance(presented, str) or not presented:
        return False
    try:
        candidate = presented.encode("ascii")
    except UnicodeEncodeError:
        return False
    secrets = _parse_secrets(config_value(ENV_APPLICATION_SECRETS) or "").get(application, ())
    matched = False
    for secret in secrets:
        matched |= hmac.compare_digest(secret, candidate)
    return matched


def application_secret_matches(application: str, presented: Any) -> bool:
    """Whether *presented* is one of *application*'s secrets, compared in constant time.

    For a request that carries no API key, which :func:`requesting_application`
    needs: an application's server asking for one
    (``serving.servers.routers.application_accounts``).
    """
    return _secret_matches(application.strip().lower(), presented)


def reserved_for(canonical_model_id: str) -> list[str]:
    """The applications a model is reserved for, sorted; empty when it is not reserved."""
    return sorted(reserved_models().get(canonical_model_id, frozenset()))


def known_applications() -> list[str]:
    """The applications a model can be reserved for: those listed for API key authorization.

    Named by their callbacks' hosts, sorted. An application whose callback was
    taken off the list can still be removed from a reservation, but no longer
    added to one: it can no longer obtain a key.
    """
    from serving.utils.key_authorization import callback_hosts

    return sorted(callback_hosts())


def application_has_secret(application: str) -> bool:
    """Whether *application* has a usable secret, without which it reaches no reserved model."""
    return bool(
        _parse_secrets(config_value(ENV_APPLICATION_SECRETS) or "").get(application.lower())
    )


def same_entries(a: str, b: str) -> bool:
    """Whether two values of the setting list the same entries in the same order.

    Spacing and blank items aside, which the setting ignores.
    """
    return _entries(a) == _entries(b)


def with_reservation(raw: str, canonical_model_id: str, applications: list[str]) -> str:
    """The setting's value with *canonical_model_id* reserved for exactly *applications*.

    Every other model's entries stay as written and in their order, unreadable
    ones included: this edits one model, not the rest. The model's own entries
    are all replaced, an entry that names no application among them (which
    reserves it for nobody), so the result says exactly what was chosen. An
    empty *applications* removes the reservation.
    """
    kept: list[str] = []
    position: int | None = None
    for entry in _entries(raw):
        if _split(entry)[1] == canonical_model_id:
            if position is None:
                position = len(kept)
            continue
        kept.append(entry)
    mine = [f"{application}{_SEPARATOR}{canonical_model_id}" for application in applications]
    if position is None:
        position = len(kept)
    return ",".join(kept[:position] + mine + kept[position:])


def key_application_of(row: Mapping[str, Any] | None) -> str | None:
    """Return the application that created the key an auth lookup describes, if any."""
    if not row:
        return None
    application = row.get(KEY_APPLICATION_COLUMN)
    return application.lower() if isinstance(application, str) and application else None


def requesting_application(row: Mapping[str, Any] | None, headers: Any) -> str | None:
    """Return the application a request comes from, or None.

    The application that created the presented key, when the request also
    carries that application's secret in :data:`SECRET_HEADER`. None for a key
    no application created, for a request without the secret or with a wrong
    one, and for an application that has no secret configured.

    Args:
        row: The auth lookup's row for the presented key.
        headers: The request's headers.
    """
    application = key_application_of(row)
    if application is None:
        return None
    try:
        presented = headers.get(SECRET_HEADER)
    except AttributeError:
        return None
    return application if _secret_matches(application, presented) else None


def is_model_reserved_for(canonical_model_id: str, user_ctx: Mapping[str, Any] | None) -> bool:
    """Return True if the request comes from an application the model is reserved for.

    Such a request is not held to the role the model requires: the deployment
    offers the model through that application to all of its users.
    """
    applications = reserved_models().get(canonical_model_id)
    if not applications:
        return False
    application = (user_ctx or {}).get(KEY_APPLICATION_KEY)
    return isinstance(application, str) and application.lower() in applications


def _is_administrator(user_ctx: Mapping[str, Any] | None) -> bool:
    """Whether the caller is signed in as an administrator.

    With user authentication off, every anonymous caller's context says
    ``role: admin`` and ``authenticated: False``: that is nobody in particular,
    and a reservation still holds for them. A console session's context has no
    ``authenticated`` at all.
    """
    if not user_ctx or user_ctx.get("authenticated") is False:
        return False
    return has_role(user_ctx.get("role") or "free", "admin")


def is_model_reserved_from(canonical_model_id: str, user_ctx: Mapping[str, Any] | None) -> bool:
    """Return True if the model is reserved for applications the request does not come from.

    False for a model no entry names. For a reserved one, the request must come
    from one of the model's applications (:func:`requesting_application`) or
    from an administrator; any other caller is refused.
    """
    applications = reserved_models().get(canonical_model_id)
    if applications is None or _is_administrator(user_ctx):
        return False
    application = (user_ctx or {}).get(KEY_APPLICATION_KEY)
    return not isinstance(application, str) or application.lower() not in applications
