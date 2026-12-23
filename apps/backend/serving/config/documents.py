"""Validated application documents stored with the other administrator settings.

There are no runtime file fallbacks. Secrets belong in separate secret settings;
catalogs refer to them with ``${NAME}``, so the normal configuration export can
carry a complete, editable catalog without disclosing credentials.

A key names a credential when one of its words is a credential's (``api_key``,
``token``, ``password``, ``secret``, ``authorization``, ``headers``) or its
last word is ``cookie`` or ``cookies``: a browser session's cookie signs in as
whoever it was copied from. A document saved before cookies counted may hold
one inline. It stays in force (:func:`validate` with ``in_force``), but no write
stores one again (:func:`inline_cookies`), and the Settings tab, backups and the
audit log never show it (:func:`withhold_inline_cookies`). The public site
configuration, which holds no credential at all, keeps the rule it had before
cookies counted: a key there named like a cookie is not refused
(:func:`_credentials`).
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from datetime import date
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

DOCUMENT_KEYS = {
    "models": "MODEL_CATALOG",
    "routing": "ROUTING_POLICY",
    "alerts": "ALERT_RULES",
    "distribution": "SITE_CONFIGURATION",
    "branding": "SITE_BRANDING",
    "sso": "SSO_PROVIDERS",
}
KEY_KINDS = {key: kind for kind, key in DOCUMENT_KEYS.items()}
_REFERENCE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_CREDENTIAL = re.compile(r"(^|_)(api_keys?|token|password|secret|authorization|headers)(_|$)", re.I)
# The last word only: ``session_cookie_url``, where a cookie is copied from, and
# ``cookie_name`` hold none.
_COOKIE = re.compile(r"(^|_)cookies?$", re.I)
# Per-token latency/price rates (e.g. ``per_token_ms``, ``per_input_token_ms``
# in nimbus router parameters) name an LLM token unit, not a bearer token.
_TOKEN_UNIT_METRIC = re.compile(
    r"(^|_)per_(?:[a-z0-9]+_)*token_(ms|s|sec|seconds|usd|cny)$", re.IGNORECASE
)


def _names_credential(key: object) -> bool:
    """Return whether one of a key's words is a credential's, not an LLM token metric's."""
    normalized = str(key).replace("-", "_")
    matches = list(_CREDENTIAL.finditer(normalized))
    if not matches:
        return False
    metric = _TOKEN_UNIT_METRIC.search(normalized)
    return any(
        match.group(2).lower() != "token" or metric is None or match.start(2) < metric.start()
        for match in matches
    )


def _is_cookie_key(key: object) -> bool:
    """Return whether a document key names a cookie: its last word is ``cookie`` or ``cookies``."""
    return _COOKIE.search(str(key).replace("-", "_")) is not None


def _is_credential_key(key: object) -> bool:
    """Return whether a document key names a credential, a cookie included."""
    return _names_credential(key) or _is_cookie_key(key)


def _credential_kind(key: object, outer: str | None) -> str | None:
    """What the values under *key* are, inside a value that is *outer*.

    ``credential`` under a key that names one, ``cookie`` under a cookie's key
    and no other credential's, else what the enclosing value is.
    """
    if outer == "credential" or _names_credential(key):
        return "credential"
    if _is_cookie_key(key):
        return "cookie"
    return outer


_TITLES = {
    "models": "model catalog",
    "routing": "routing policy",
    "alerts": "alert rules document",
    "distribution": "site configuration",
    "branding": "site branding",
    "sso": "single sign-on providers document",
}


class DocumentError(ValueError):
    """Why a document cannot be saved, in words an administrator can be shown.

    The message names where the problem is -- a field, a model, a route -- and
    what kind of problem it is, never a value from the document: a credential
    typed into the wrong field must not travel on, to the Settings tab or the
    log, in the error that refuses it.
    """


#: How many of a Pydantic error's reasons :func:`describe_validation_error` names.
_REASONS_SHOWN = 3


def describe_validation_error(exc: ValidationError) -> str:
    """Name the fields a Pydantic error is about and what is wrong, never their input.

    Each reason is a JSON pointer and the message, as Admin words a refused
    setting (``app_config._validator_problem``): ``/timeout value must be
    non-negative``.
    """
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    reasons = []
    for error in errors[:_REASONS_SHOWN]:
        location = "/".join(str(part) for part in error.get("loc") or ())
        message = str(error.get("msg") or "invalid value").removeprefix("Value error, ")
        reasons.append(f"/{location} {message}" if location else message)
    if len(errors) > _REASONS_SHOWN:
        reasons.append(f"{len(errors) - _REASONS_SHOWN} more")
    return "; ".join(reasons)


def parse(text: str) -> dict[str, Any]:
    """Read a JSON object; blank means an intentionally empty document."""
    try:
        value = json.loads(text) if text.strip() else {}
    except (ValueError, TypeError):
        raise DocumentError("must be a valid JSON object") from None
    if not isinstance(value, dict):
        raise DocumentError("must be a JSON object")
    return value


def without_model(document: dict[str, Any], model_id: str) -> tuple[dict[str, Any], bool]:
    """Return *document* without the model whose ``id`` is *model_id*.

    Every matching entry is removed. Any other key — an ``auto`` section, a
    block carried over from an older catalog — stays. The input is not changed.

    Returns:
        The catalog to store, and whether *model_id* was in it.
    """
    models = document.get("models")
    if not isinstance(models, list):
        return document, False
    kept = [
        model for model in models if not (isinstance(model, dict) and model.get("id") == model_id)
    ]
    if len(kept) == len(models):
        return document, False
    return {**document, "models": kept}, True


def encode(value: dict[str, Any]) -> str:
    """Encode JSON, preserving legacy YAML dates and rejecting non-finite numbers.

    Keys keep the document's own order. A route's ``reasoning_effort_map``
    publishes its levels in that order; sorting the keys would reorder them on
    every save that goes through here.
    """

    def scalar(item: Any) -> str:
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError("Unsupported application document value")

    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=scalar)


def get(kind: str, *, configured: bool = False) -> dict[str, Any]:
    """Return the stored application document; never read a configuration file."""
    from serving.config import app_config

    key = DOCUMENT_KEYS[kind]
    if kind in ("distribution", "branding") and app_config.validation_problem(key):
        raise ValueError("Invalid public site configuration")
    reader = app_config.configured_value if configured else app_config.config_value
    return parse(reader(key) or "")


#: Why a write refuses a credential typed inline: where it is, never its value.
_INLINE = "{path} must reference a separate secret setting as ${{NAME}}"

#: What the Settings tab shows in place of a cookie a document holds inline. Not
#: a ``${NAME}`` reference, so a save that keeps it is refused, naming where it is.
WITHHELD_COOKIE = "(withheld: store this cookie as a secret setting and write ${NAME} here)"


def _is_reference(value: Any) -> bool:
    return isinstance(value, str) and _REFERENCE.fullmatch(value) is not None


class _ObjectPairs(list[tuple[str, Any]]):
    """Raw JSON object ``(key, value)`` pairs, preserving duplicate keys for credential scans."""


def _parse_document_and_duplicates(text: str) -> tuple[dict[str, Any], bool]:
    """Parse *text* into a JSON object in one pass, noting whether any object repeated a key."""
    if not text.strip():
        return {}, False
    duplicates = False

    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal duplicates
        result = dict(pairs)
        if len(result) != len(pairs):
            duplicates = True
        return result

    try:
        value = json.loads(text, object_pairs_hook=hook)
    except (ValueError, TypeError):
        raise DocumentError("must be a valid JSON object") from None
    if not isinstance(value, dict):
        raise DocumentError("must be a JSON object")
    return value, duplicates


def _parse_pairs(text: str) -> _ObjectPairs:
    """Parse *text* preserving every ``(key, value)`` pair when duplicate keys exist."""
    value = json.loads(text, object_pairs_hook=_ObjectPairs) if text.strip() else _ObjectPairs()
    if not isinstance(value, _ObjectPairs):
        raise DocumentError("must be a JSON object")
    return value


def _credentials(
    value: Any,
    *,
    path: str = "",
    kind: str | None = None,
    references: bool = True,
    in_force: bool = False,
) -> None:
    """Refuse a credential stored inline instead of in a secret setting.

    With *references* false the document holds no credentials at all, not even
    a ``${NAME}`` reference: nothing would expand it. That is the public site
    configuration, whose rule predates cookies and stays as it was: a value
    under a key named like a cookie (and like no other credential), such as a
    section's cookie policy, is left to its schema, which ignores a key it does
    not define. Refused, a site configuration stored or set in the environment
    before cookies counted would stop applying, and with it the site's identity
    and its restrictions. With *in_force*, a cookie typed inline is let through
    (:func:`validate`).
    """
    if isinstance(value, (_ObjectPairs, dict)):
        items = value if isinstance(value, _ObjectPairs) else value.items()
        for key, item in items:
            _credentials(
                item,
                path=f"{path}/{key}",
                kind=_credential_kind(key, kind),
                references=references,
                in_force=in_force,
            )
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _credentials(
                item, path=f"{path}/{index}", kind=kind, references=references, in_force=in_force
            )
    elif kind and value:
        if not references:
            if kind == "cookie":
                return
            raise DocumentError(f"{path} names a credential, and this document holds none")
        if not _is_reference(value) and not (in_force and kind == "cookie"):
            raise DocumentError(_INLINE.format(path=path))


def _scan_inline_cookies(
    value: Any, found: list[str], path: str = "", kind: str | None = None
) -> None:
    """Record every inline cookie in *value*, including shadowed duplicate JSON keys."""
    if isinstance(value, (_ObjectPairs, dict)):
        items = value if isinstance(value, _ObjectPairs) else value.items()
        for key, item in items:
            _scan_inline_cookies(item, found, f"{path}/{key}", _credential_kind(key, kind))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _scan_inline_cookies(item, found, f"{path}/{index}", kind)
    elif kind == "cookie" and value and not _is_reference(value):
        found.append(path)


def _without_inline_cookies(
    value: Any, found: list[str], path: str = "", kind: str | None = None
) -> Any:
    """*value* with each cookie it holds inline replaced, and their places added to *found*."""
    if isinstance(value, dict):
        return {
            key: _without_inline_cookies(item, found, f"{path}/{key}", _credential_kind(key, kind))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _without_inline_cookies(item, found, f"{path}/{index}", kind)
            for index, item in enumerate(value)
        ]
    if kind == "cookie" and value and not _is_reference(value):
        found.append(path)
        return WITHHELD_COOKIE
    return value


def _cookies_inline(key: str, text: str | None) -> tuple[Any, list[str], bool]:
    """The document *text* stored as *key* with its inline cookies withheld, and where they were.

    ``(None, [], False)`` when *key* is no document that may hold a credential
    reference, or *text* is not a JSON object.
    """
    kind = KEY_KINDS.get(key)
    if kind is None or kind in ("distribution", "branding") or not (text or "").strip():
        return None, [], False
    try:
        value, duplicates = _parse_document_and_duplicates(text or "")
    except DocumentError:
        return None, [], False
    scrubbed_found: list[str] = []
    scrubbed = _without_inline_cookies(value, scrubbed_found)
    if not duplicates:
        return scrubbed, scrubbed_found, False
    raw_found: list[str] = []
    _scan_inline_cookies(_parse_pairs(text or ""), raw_found)
    return scrubbed, raw_found or scrubbed_found, True


@functools.lru_cache(maxsize=64)
def _inline_cookies_cached(key: str, text: str) -> tuple[str, ...]:
    return tuple(_cookies_inline(key, text)[1])


def inline_cookies(key: str, text: str | None) -> tuple[str, ...]:
    """Where the document *text*, stored as *key*, holds a cookie inline: JSON pointers.

    A cookie under a key that names no other credential (``session_cookies``,
    ``cookie``), typed in rather than referenced as ``${NAME}``. Never a value.
    Empty for any other setting, and for a document that holds none.
    """
    if not text:
        return ()
    return _inline_cookies_cached(key, text)


def inline_cookie_problem(key: str, text: str | None) -> str | None:
    """Why the document *text* cannot be stored as *key*: the first cookie it holds inline."""
    found = inline_cookies(key, text)
    if not found:
        return None
    more = f" ({len(found) - 1} more)" if len(found) > 1 else ""
    return _INLINE.format(path=found[0]) + more


@functools.lru_cache(maxsize=64)
def withhold_inline_cookies(key: str, text: str) -> str:
    """*text*, the document stored as *key*, with each cookie or shadowed duplicate key withheld.

    Each inline cookie becomes :data:`WITHHELD_COOKIE`, and duplicate JSON keys
    are collapsed via re-encoding so shadowed keys never travel to the console.
    *text* itself when it holds neither.
    """
    value, found, duplicates = _cookies_inline(key, text)
    if value is None:
        return text
    return encode(value) if (found or duplicates) else text


@functools.lru_cache(maxsize=32)
def _cached_catalog_entry_problem(
    text: str,
    default_router: str | None,
    _adapter_kinds: frozenset[str],
    _processor_names: frozenset[str],
) -> str | None:
    try:
        value = parse(text)
    except DocumentError:
        return None
    from serving.servers.registry import catalog_entry_problems

    problems = catalog_entry_problems(value, default_router=default_router)
    return _shown_problems(problems)


def _shown_problems(problems: list[str]) -> str | None:
    """Join the first :data:`_REASONS_SHOWN` *problems* and count the rest; None for none."""
    shown = problems[:_REASONS_SHOWN]
    if len(problems) > _REASONS_SHOWN:
        shown.append(f"{len(problems) - _REASONS_SHOWN} more")
    return "; ".join(shown) or None


def catalog_entry_problem(
    key: str, text: str | None, *, default_router: str | None = None
) -> str | None:
    """Return why individual entries in a stored ``MODEL_CATALOG`` cannot be saved or served.

    Empty for any other setting, for a blank or unreadable document (which
    :func:`validate` already refuses at the top level), and when every entry
    passes ``check_model_entry``. Names up to :data:`_REASONS_SHOWN` entries so
    Admin can flag each offending model card at once.
    """
    if key != "MODEL_CATALOG" or not (text or "").strip():
        return None
    from serving.adapters.processors import _PROCESSOR_MAP
    from serving.servers.registry import ADAPTER_FACTORIES

    return _cached_catalog_entry_problem(
        text or "",
        default_router,
        frozenset(ADAPTER_FACTORIES),
        frozenset(_PROCESSOR_MAP),
    )


def catalog_price_problem(text: str | None, stored: str | None = None) -> str | None:
    """Return why the model catalog *text* holds prices that cannot charge a request.

    An entry the catalog *stored* holds unchanged is not reported.
    """
    from serving.servers.registry import catalog_price_problems

    try:
        document = parse(text or "")
    except DocumentError:
        return None  # Refused by validate().
    try:
        before = parse(stored or "")
    except DocumentError:
        before = {}
    return _shown_problems(catalog_price_problems(document, before))


@functools.lru_cache(maxsize=32)
def _cached_catalog_in_force_error(text: str) -> str | None:
    try:
        value, duplicates = _parse_document_and_duplicates(text)
        if duplicates:
            _credentials(_parse_pairs(text), in_force=True)
        check("models", value, in_force=True)
    except DocumentError as exc:
        return str(exc)
    return None


def validate(key: str, text: str, *, in_force: bool = False) -> None:
    """Validate a document without upstream I/O or mutating the running router.

    With *in_force*, judge a document already stored or set in the environment,
    which the gateway keeps serving, rather than one being saved: a cookie it
    holds inline (:func:`inline_cookies`) is accepted, and individual invalid
    entries in ``MODEL_CATALOG`` are isolated per model at registration rather
    than dropping the entire catalog. Every other rule is the same.

    Raises:
        DocumentError: Naming where the problem is and what kind it is, never
            a value from the document, so Admin can show the message as it is.
    """
    if key == "MODEL_CATALOG" and in_force:
        problem = _cached_catalog_in_force_error(text)
        if problem is not None:
            raise DocumentError(problem)
        return
    kind = KEY_KINDS[key]
    value, duplicates = _parse_document_and_duplicates(text)
    if duplicates and kind not in ("distribution", "branding"):
        _credentials(_parse_pairs(text), in_force=in_force)
    check(kind, value, in_force=in_force)
    if duplicates and kind == "distribution":
        _credentials(_parse_pairs(text), references=False)


def check(kind: str, value: dict[str, Any], *, in_force: bool = False) -> None:
    """Validate a document of *kind* that has already been read, as :func:`validate` does.

    The model catalog is held to the registry's own rules
    (``serving.servers.registry.check_models_document``): what registration
    accepts is accepted here, so a catalog carried over from YAML -- anchor
    blocks, a route without a kind, an alias two models claim -- stays usable,
    and what it refuses is refused here, with the same reason.

    Raises:
        DocumentError: As :func:`validate`.
    """
    from serving.servers.registry import RegistryConfigError

    try:
        _check(kind, value, in_force=in_force)
    except DocumentError:
        raise
    except ValidationError as exc:
        raise DocumentError(describe_validation_error(exc)) from None
    except RegistryConfigError as exc:
        # Worded for this: the model, the route and the field, never a value.
        raise DocumentError(str(exc)) from None
    except (TypeError, ValueError) as exc:
        if isinstance(exc.__cause__, ValidationError):
            raise DocumentError(describe_validation_error(exc.__cause__)) from None
        # Any other message may quote the document; say only which one it is.
        raise DocumentError(f"not a valid {_TITLES[kind]}") from None
    try:
        encode(value)
    except (TypeError, ValueError):
        raise DocumentError("numbers must be finite: JSON has no NaN or Infinity") from None


def _check(kind: str, value: dict[str, Any], *, in_force: bool = False) -> None:
    # Branding's schema is closed, and its api_key_env_var is a displayed
    # variable name, not a secret. The site configuration is checked below.
    if kind not in ("distribution", "branding"):
        _credentials(value, in_force=in_force)
    if kind == "models":
        from serving.servers.registry import check_models_document

        check_models_document(value, in_force=in_force)
    elif kind == "routing":
        from routing.config import routing_config_from_data

        routing_config_from_data(value)
    elif kind == "alerts":
        from serving.observability.alert_config import alert_config_from_data

        alert_config_from_data(value)
    elif kind == "distribution":
        from serving.accounting import declared_currency_problem
        from serving.config.distribution import DistributionConfig

        currency = "USD"
        if value:
            # Its root refuses a key it does not define; a section ignores one.
            config = DistributionConfig.model_validate(value)
            if any(config.paths.model_dump().values()) or config.site.branding:
                raise DocumentError(
                    "file paths are retired; configure application documents in Admin"
                )
            currency = config.accounting.currency
        if problem := declared_currency_problem(currency):
            raise DocumentError(problem)
        # A public document: no credential belongs in it, not even under a
        # key a section ignores. A key named like a cookie is not refused
        # here, as before cookies counted (see _credentials).
        _credentials(value, references=False)
    elif kind == "branding":
        from serving.config.branding import BrandingConfig

        if value:
            BrandingConfig.model_validate(value)
    elif kind == "sso":
        from serving.config.sso import SsoProvidersDocument

        SsoProvidersDocument.model_validate(value)


def separate_secrets(
    value: dict[str, Any], namespace: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Replace legacy embedded credentials with stable secret-setting references.

    Names depend only on the document and field path, never on secret contents.
    The caller stores both the returned document and secrets in one transaction.
    """
    secrets: dict[str, str] = {}

    def visit(item: Any, path: str, credential: bool = False) -> Any:
        if isinstance(item, dict):
            return {
                key: visit(
                    val,
                    f"{path}/{key}",
                    credential or _is_credential_key(key),
                )
                for key, val in item.items()
            }
        if isinstance(item, list):
            return [visit(val, f"{path}/{index}", credential) for index, val in enumerate(item)]
        if credential and isinstance(item, str) and item and not _REFERENCE.fullmatch(item):
            suffix = hashlib.sha256(f"{namespace}:{path}".encode()).hexdigest()[:20].upper()
            name = f"CATALOG_SECRET_{suffix}"
            secrets[name] = item
            return "${" + name + "}"
        return item

    return visit(value, ""), secrets


def resolve_credentials(value: Any, resolver: Callable[[str], str]) -> Any:
    """Expand whole-value references in nested credential fields for adapter use.

    Non-credential metadata and template strings stay literal. The caller owns
    missing-setting behavior so optional routes keep their existing semantics.
    """

    def visit(item: Any, credential: bool = False) -> Any:
        if isinstance(item, dict):
            return {
                key: visit(val, credential or _is_credential_key(key)) for key, val in item.items()
            }
        if isinstance(item, list):
            return [visit(val, credential) for val in item]
        if credential and isinstance(item, str) and _REFERENCE.fullmatch(item):
            return resolver(item[2:-1])
        return item

    return visit(value)
