"""Research consent: what sign-up records, and which accounts the console must ask.

The ``signup_research_consent`` setting
(:func:`~serving.auth.signup_policy.research_consent_required`) decides whether
the deployment asks for consent to research use of its requests. Whatever it
says, every way an account is created records what that account confirmed
(``users.signup_consent``, see :data:`~serving.storage.base.SignupConsent`).
While the setting is on:

- Sign-up by email or phone refuses a request without ``research_consent``,
  whatever the console showed, and records the consent with the new account
  (``research``, with ``users.research_consent_at``).
- An account without consent is asked at sign-in. This covers one that signed
  up while the setting was off or before consent was recorded, and one that
  single sign-on or first-run setup created. ``/user/me`` reports
  ``research_consent_required``, and the console shows the research terms
  before any of its pages except Admin. Accepting records the consent
  (``POST /user/research-consent``); declining signs the account out.

API keys keep working either way: the gateway never refuses a request for want
of consent. A research export (``research_consent=true`` on
``/admin/export/requests``) takes only the requests an account sent at or after
its consent, so an account that never consented stays out of it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from serving.auth.signup_policy import research_consent_required

if TYPE_CHECKING:
    from serving.storage.base import SignupConsent

#: The refusal of a sign-up that lacks research consent while it is asked for.
SIGNUP_REFUSAL = (
    "This deployment asks for consent to research participation and research data "
    "sharing. Reload the page to see its terms, and confirm every item to create an account."
)


def signup_consent(*, research_consent: bool) -> SignupConsent | None:
    """What a sign-up that accepted the terms records, or None to refuse it.

    The decision is :func:`research_consent_required`, the value ``/site-config``
    gives the console, so the server asks for research consent exactly when it
    tells the console to. A sign-up that carries consent while the deployment
    does not ask for it records ``terms``: the terms in force are the neutral
    ones, and consent is recorded only to the research terms.
    """
    if not research_consent_required():
        return "terms"
    return "research" if research_consent else None


async def consent_pending(op_store: Any, user_row: dict[str, Any]) -> bool:
    """Whether the console must ask *user_row*'s account for research consent.

    True only while the deployment asks for it and the account has not given
    it. *user_row* may come from a cache that predates a consent recorded by
    another process, so a "not yet" in it is checked against the database
    before the account is asked again; an account that has consented, and
    every account while the setting is off, costs no read.
    """
    if not research_consent_required():
        return False
    if user_row.get("research_consent_at") is not None:
        return False
    return await op_store.get_research_consent_at(user_row["id"]) is None
