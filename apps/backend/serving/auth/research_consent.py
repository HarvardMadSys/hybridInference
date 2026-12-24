"""Consent hooks for trusted distribution extensions.

Storage, the legacy wire fields and the positive-evidence check stay here.
Deployments supply the public terms and the decisions for both account flows
and data use. No extension means no collection and no research access.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, Field, StringConstraints, TypeAdapter

from serving.auth.signup_policy import research_consent_required

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from serving.storage.base import SignupConsent

logger = logging.getLogger(__name__)

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Contact(BaseModel):
    contact: _Text
    fallback: _Text


class _Confirmation(BaseModel):
    id: _Text
    title: _Text
    body: list[_Text | Annotated[list[_Text], Field(min_length=1)] | _Contact] = Field(min_length=1)
    label: _Text


class _Screen(BaseModel):
    kicker: _Text
    title: _Text
    intro: _Text
    confirmations: list[_Text] = Field(min_length=1)
    submit: _Text


class _SignInScreen(_Screen):
    decline: _Text


class _Terms(BaseModel):
    header: _Text
    overview: _Text
    data_use: list[_Text] = Field(min_length=1)
    signup: _Screen
    sign_in: _SignInScreen
    notice: _Text
    items: list[_Confirmation] = Field(min_length=1)


@dataclass(frozen=True)
class _Policy:
    terms: dict[str, dict[str, Any]]
    refusal: str
    signup: Callable[[bool], SignupConsent | None]
    pending: Callable[[Any, dict[str, Any]], Awaitable[bool]]
    eligible: Callable[[datetime, datetime], bool]


_policy: _Policy | None = None


def register_consent_policy(
    *,
    terms: dict[str, Any],
    refusal: str,
    signup: Callable[[bool], SignupConsent | None],
    pending: Callable[[Any, dict[str, Any]], Awaitable[bool]],
    eligible: Callable[[datetime, datetime], bool],
) -> None:
    """Register once at startup. Publish only validated, plain-text fields."""
    global _policy
    if _policy is not None:
        raise ValueError("A consent policy is already registered")
    if not refusal.strip() or not all(map(callable, (signup, pending, eligible))):
        raise ValueError("Incomplete consent policy")
    translations = TypeAdapter(dict[str, _Terms]).validate_python(terms)
    if "en" not in translations:
        raise ValueError("Consent terms need an English fallback")
    primary = translations["en"]
    ids = [item.id for item in primary.items]
    if len(ids) != len(set(ids)) or {"age", "terms"}.intersection(ids):
        raise ValueError("Consent confirmation ids must be unique")
    # Registration always includes age and terms. A returning account may
    # already have confirmed its age. Both screens must show all policy items.
    for screen in (primary.signup, primary.sign_in):
        order = screen.confirmations
        required = {"terms", *ids}
        if screen is primary.signup or "age" in order:
            required.add("age")
        if set(order) != required or len(order) != len(required):
            raise ValueError("Invalid consent screen confirmations")
    for copy in translations.values():
        if (
            [item.id for item in copy.items] != ids
            or copy.signup.confirmations != primary.signup.confirmations
            or copy.sign_in.confirmations != primary.sign_in.confirmations
        ):
            raise ValueError("Consent translations must ask for the same confirmations")
    public = {locale: copy.model_dump() for locale, copy in translations.items()}
    _policy = _Policy(public, refusal, signup, pending, eligible)


def collecting() -> bool:
    """Only a registered deployment can ask for or record consent."""
    return _policy is not None and research_consent_required()


def public_terms() -> dict[str, dict[str, Any]] | None:
    """The terms shown on sign-up, sign-in and the public terms page."""
    return _policy.terms if _policy is not None and research_consent_required() else None


def signup_refusal() -> str:
    """A stale opt-in switch alone must not silently accept a registration."""
    if _policy is None:
        return "Sign-up is unavailable until the administrator configures a consent policy."
    return _policy.refusal


def signup_consent(*, research_consent: bool) -> SignupConsent | None:
    """A closed switch never records a stale acceptance, even from an old client."""
    if not research_consent_required():
        return "terms"
    if _policy is None:
        return None
    decision = _policy.signup(research_consent)
    return "research" if research_consent and decision == "research" else None


async def consent_pending(op_store: Any, user_row: dict[str, Any]) -> bool:
    """Ask the deployment whether this account still needs to accept its terms."""
    if _policy is None or not research_consent_required():
        return False
    return await _policy.pending(op_store, user_row)


def eligible(consented_at: datetime | None, received_at: datetime) -> bool:
    """Require verifiable timestamps and explicit permission for every research use.

    Collection may stop without revoking past grants. A missing policy or a
    failed decision must never turn a research filter into an unrestricted one.
    """
    if (
        _policy is None
        or not isinstance(consented_at, datetime)
        or not isinstance(received_at, datetime)
    ):
        return False
    try:
        if consented_at.utcoffset() is None or received_at.utcoffset() is None:
            return False
        return consented_at <= received_at and _policy.eligible(consented_at, received_at) is True
    except Exception:
        logger.warning("Consent policy could not establish eligibility", exc_info=True)
        return False
