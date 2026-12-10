"""Site identity for backend-embedded user-facing content.

Transactional emails, broadcast templates, the docs-assistant system prompt,
quota help text, and OpenRouter attribution headers all carry the operator's
identity. This module gives them a single resolution chain instead of
hardcoded strings:

1. explicit settings (``SITE_NAME``, ``SITE_PUBLIC_BASE_URL``,
   ``SITE_DOCS_URL``, ``SITE_SUPPORT_EMAIL``, ``SITE_QUOTA_NOTE``), stored in
   the database or set in the environment;
2. the database site document (``distribution.display_name`` plus the
   ``site`` section), matching ``GET /site-config``;
3. a neutral default that names no distribution.

A deployment supplies its own identity through ``SITE_*``, which
``deploy/docker/docker-compose.yml`` pins for both staging and production (and
``.env`` still overrides), so a configured site's rendered output is unchanged
by the neutral default. The manifest's versioned branding document supplies
``docs_url`` while ``SITE_DOCS_URL`` remains the higher-precedence operational
override. The path and active/dark selectors are retired.
"""

from __future__ import annotations

from dataclasses import dataclass

from serving.config.app_config import config_value
from serving.config.branding import validate_public_https_base_url
from serving.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class SiteIdentity:
    """Operator identity rendered into backend-produced content."""

    name: str
    public_base_url: str
    docs_url: str
    support_email: str
    #: What users who run out of quota or want more are told, in place of an
    #: invitation to email ``support_email``. Settings only: no manifest field.
    quota_note: str = ""


# Step 3 of the migration: the upstream default names no distribution.
# A deployment supplies its own through SITE_* (deploy/docker/docker-compose.yml
# pins them, and .env still overrides), so a configured site renders unchanged.
#
# public_base_url and support_email are empty rather than invented: a
# deployment that has not declared them has none, and consumers phrase around
# the gap instead of printing a placeholder address.
NEUTRAL_DEFAULT = SiteIdentity(
    name="HybridInference",
    public_base_url="",
    docs_url="",
    support_email="",
)


def _pick(env_key: str, manifest_value: str | None, legacy: str) -> str:
    env_value = (config_value(env_key) or "").strip()
    if env_value:
        return env_value
    if manifest_value and manifest_value.strip():
        return manifest_value.strip()
    return legacy


def _pick_docs_url(manifest_value: str | None) -> str:
    """Resolve the docs URL without publishing an invalid env override."""
    env_value = (config_value("SITE_DOCS_URL") or "").strip()
    if env_value:
        try:
            return validate_public_https_base_url(env_value)
        except ValueError:
            logger.error(
                "Ignoring invalid SITE_DOCS_URL; expected an empty or path-joinable HTTPS URL"
            )

    candidate = manifest_value.strip() if manifest_value and manifest_value.strip() else ""
    # A manifest branding document has already passed this validator. Retain
    # the check here so mocked/custom config providers cannot publish a shape
    # the runtime console must reject.
    try:
        return validate_public_https_base_url(candidate)
    except ValueError:
        logger.error("Ignoring invalid manifest docs URL; expected a path-joinable HTTPS URL")
        return NEUTRAL_DEFAULT.docs_url


def get_site_identity() -> SiteIdentity:
    """Resolve the identity from explicit settings, site documents and neutral defaults.

    Resolved per call (no cache): the values feed rendered content, not hot
    request paths, and per-call resolution keeps tests and env changes simple.

    An invalid site document is passed over, as if none were stored: the
    explicit settings still apply, then the neutral default. OpenRouter
    attribution and every email read the identity, and an administrator's
    mistake in the site document must not fail them. The distribution module
    logs the problem once per configuration change.
    """
    # Imported lazily to keep this module import-cycle-free and importable in
    # isolation (e.g. by offline tools).
    from serving.config.distribution import DistributionConfigError, get_distribution_config

    manifest_name: str | None = None
    manifest_base_url: str | None = None
    manifest_docs_url: str | None = None
    manifest_support: str | None = None
    try:
        config = get_distribution_config()
    except DistributionConfigError:
        config = None
    if config is not None:
        manifest_name = config.distribution.display_name
        manifest_base_url = config.site.public_base_url
        manifest_support = config.site.support_email
        branding = getattr(config, "branding_config", None)
        if branding is not None:
            manifest_docs_url = branding.links.docs_url

    return SiteIdentity(
        name=_pick("SITE_NAME", manifest_name, NEUTRAL_DEFAULT.name),
        public_base_url=_pick(
            "SITE_PUBLIC_BASE_URL", manifest_base_url, NEUTRAL_DEFAULT.public_base_url
        ),
        docs_url=_pick_docs_url(manifest_docs_url),
        support_email=_pick("SITE_SUPPORT_EMAIL", manifest_support, NEUTRAL_DEFAULT.support_email),
        quota_note=_pick("SITE_QUOTA_NOTE", None, NEUTRAL_DEFAULT.quota_note),
    )
