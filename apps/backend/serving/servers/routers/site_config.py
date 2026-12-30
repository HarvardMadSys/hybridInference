"""Public site-config endpoint: distribution identity for frontends.

Serves distribution metadata, feature flags, and validated public branding
from the active manifest (``serving.config.distribution``), while public site
fields use the shared environment-over-manifest identity resolver. Local file
paths remain private; only the branding document's explicitly public fields
are returned.

Two deployment-state flags ride along at the top level, where an older
console's parser ignores them: ``setup.required`` (first-run setup is pending,
so the console sends every route to ``/setup``) and
``configuration.incomplete`` (a required setting has no value, no model is
configured, or the site document does not validate). Neither names a setting.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from serving.accounting import get_accounting_policy
from serving.analytics.site_reports import site_reports
from serving.auth.join_codes import join_codes_enabled
from serving.auth.research_consent import public_terms
from serving.auth.signup_policy import is_public_signup_enabled, research_consent_required
from serving.config.app_config import get_config_health
from serving.config.distribution import DistributionConfigError, get_active_distribution_config
from serving.config.settings import get_settings
from serving.config.site_identity import get_site_identity
from serving.config.sso import enabled_providers
from serving.experiments.feature import experiments_default_on, feature_enabled
from serving.routing_runtime.view import resolve_active_live_routing_table
from serving.setup_state import refresh_setup_state
from serving.utils.identity_tokens import public_email_clients, public_identity_clients
from serving.utils.sms import is_sms_enabled

router = APIRouter()

_NEUTRAL: dict[str, Any] = {
    "schema_version": 1,
    "distribution": {"id": "neutral", "display_name": "", "release": ""},
    "site": {"public_base_url": "", "support_email": ""},
    "features": {"routers": [], "public_signup": None, "rag": None},
    "branding": None,
}


async def _deployment_state(
    router_exec: Any = None, *, services: Any = None, site_invalid: bool = False
) -> dict[str, Any]:
    """Return the top-level ``setup`` and ``configuration`` flags.

    An invalid site document leaves the configuration incomplete too: the
    console then sends an administrator to Admin Settings to correct it.
    """
    active_table = resolve_active_live_routing_table(services, router_exec)
    if active_table is not None:
        no_models = not active_table.has_any_bundle()
    else:
        routes = getattr(router_exec, "routes", None)
        no_models = (
            isinstance(routes, dict)
            and not routes
            and not getattr(router_exec, "embedding_routes", {})
        )
    return {
        "setup": {"required": await refresh_setup_state()},
        "configuration": {
            "incomplete": site_invalid or no_models or get_config_health().incomplete
        },
        "accounting": {"currency": get_accounting_policy().currency},
    }


# Feature flags that are off unless a deployment turns them on, each newer than
# some console still in use. Consoles read a missing one as off.
# Advertise consent collection only when the switch and policy are active.
_OPT_IN_FEATURES = frozenset(
    {"public_stats", "phone_auth", "openinfra", "research_consent", "rag_public", "experiments"}
)
# Feature flags that are on unless a deployment turns them off, each newer than
# some console still in use. Consoles read a missing one as on.
_OPT_OUT_FEATURES = frozenset({"organizations"})


def _public_features(features: dict[str, Any]) -> dict[str, Any]:
    """Drop each opt-in flag that is off, and each opt-out flag that is on.

    Consoles parse ``features`` strictly, so an older console would reject the
    whole document, and with it every page, over a key it does not know.
    Omitting an opt-in flag (``public_stats``, ``phone_auth``, ``openinfra``,
    ``rag_public``, ``experiments``) while it is off, and an opt-out flag (``organizations``) while it is on,
    keeps such a console working: it only ever sees the key on a deployment
    that changed the feature from its default, which needs a console that
    knows the feature anyway.
    """
    return {
        k: v
        for k, v in features.items()
        if (k not in _OPT_IN_FEATURES or v is True) and (k not in _OPT_OUT_FEATURES or v is False)
    }


@router.get("/site-config")
async def get_site_config(request: Request = None) -> dict[str, Any]:
    """Return the active distribution and its resolved public site identity.

    Read-only and unauthenticated: this is the same information the public
    site renders. Falls back to a neutral document of identical shape when
    no distribution manifest is configured, so clients never need to
    special-case its absence. Public signup always reports the effective
    backend policy, including environment and runtime settings. ``setup``
    and ``configuration`` are always present, manifest or not.

    A site document that does not validate gets the neutral document too, not
    an error: every console page reads this one, Admin Settings included, where
    the document is corrected. Public signup and RAG are reported off, as their
    APIs close them, since the document may have carried those restrictions,
    and the configuration is reported incomplete.
    """
    try:
        config = get_active_distribution_config()
        site_invalid = False
    except DistributionConfigError:
        # The distribution module logs it, once per configuration change.
        config, site_invalid = None, True
    public_signup = False if site_invalid else await is_public_signup_enabled()
    terms = public_terms()
    research_consent = terms is not None
    if research_consent_required() and not research_consent:
        public_signup = False
    services = getattr(request.app.state, "services", None) if request is not None else None
    deployment_state = await _deployment_state(
        getattr(services, "router", None), services=services, site_invalid=site_invalid
    )
    # Older consoles ignore new top-level fields but reject unknown features.
    # Keep a deployment default out of the strict site document and distinguish
    # it from both the effective policy and the sampling switch.
    deployment_state["experiments_policy"] = {
        "default_on": experiments_default_on(),
        "enabled": feature_enabled(),
    }
    # Keep the effective flag outside the strict features object for older consoles.
    if not join_codes_enabled():
        deployment_state["join_codes_enabled"] = False
    if terms is not None:
        deployment_state["consent_terms"] = terms
    clients = public_identity_clients()
    if clients:
        deployment_state["identity_clients"] = clients
    email_clients = public_email_clients()
    if email_clients:
        deployment_state["identity_email_clients"] = email_clients
    phone_auth_enabled = is_sms_enabled()
    panels = site_reports().panels()
    if panels:
        deployment_state["report_panels"] = panels
    phone_policy = (
        {"phone_auth_policy": {"default_country_code": get_settings().sms_default_country_code}}
        if phone_auth_enabled
        else {}
    )
    # A top-level key, like the phone policy: ``features`` is parsed strictly by
    # consoles, and one that predates single sign-on must ignore this, not fail
    # on it. It says only that single sign-on is offered, never by whom.
    sso = {"sso": {"enabled": True}} if enabled_providers() else {}
    if config is None:
        return {
            **_NEUTRAL,
            "features": _public_features(
                {
                    **_NEUTRAL["features"],
                    # The RAG API answers 503 meanwhile; the console hides it.
                    **({"rag": False} if site_invalid else {}),
                    "public_signup": public_signup,
                    "phone_auth": phone_auth_enabled,
                    "research_consent": research_consent,
                }
            ),
            **deployment_state,
            **phone_policy,
            **sso,
        }
    site_identity = get_site_identity()
    branding = config.branding_config
    return {
        "schema_version": config.schema_version,
        "distribution": config.distribution.model_dump(),
        "site": {
            "public_base_url": site_identity.public_base_url,
            "support_email": site_identity.support_email,
        },
        "features": _public_features(
            {
                **config.features.model_dump(exclude={"join_codes"}),
                "public_stats": config.features.public_stats
                and site_reports().public_stats is not None,
                "public_signup": public_signup,
                "phone_auth": phone_auth_enabled,
                "research_consent": research_consent,
            }
        ),
        "branding": (
            branding.public_payload(docs_url=site_identity.docs_url)
            if branding is not None
            else None
        ),
        **deployment_state,
        **phone_policy,
        **sso,
    }
