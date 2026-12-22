"""Tests for the backend site-identity resolution chain."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

import serving.config.distribution as distribution_module
from serving.config.site_identity import NEUTRAL_DEFAULT, get_site_identity
from serving.rag.pipeline import system_prompt
from serving.utils.email import render_broadcast_template, render_markdown_email

_ENV_KEYS = (
    "SITE_NAME",
    "SITE_PUBLIC_BASE_URL",
    "SITE_DOCS_URL",
    "SITE_SUPPORT_EMAIL",
    "SITE_QUOTA_NOTE",
)


@pytest.fixture(autouse=True)
def _clean_site_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _force_manifest(
    monkeypatch,
    *,
    display_name: str,
    base_url: str,
    support: str,
    branding_config=None,
) -> None:
    config = SimpleNamespace(
        distribution=SimpleNamespace(display_name=display_name),
        site=SimpleNamespace(
            public_base_url=base_url,
            support_email=support,
        ),
        branding_config=branding_config,
    )
    monkeypatch.setattr(distribution_module, "get_distribution_config", lambda: config)


def test_defaults_name_no_distribution():
    # An unconfigured deployment is nobody's: it carries the product name and
    # no borrowed URLs or contact address. FreeInference's identity arrives
    # through SITE_* (pinned in docker-compose), not from this module.
    identity = get_site_identity()
    assert identity == NEUTRAL_DEFAULT
    assert identity.name == "HybridInference"
    assert identity.public_base_url == ""
    assert identity.support_email == ""
    assert "freeinference" not in str(identity).lower()


def test_env_overrides_win(monkeypatch):
    monkeypatch.setenv("SITE_NAME", "AcmeLLM")
    monkeypatch.setenv("SITE_DOCS_URL", "https://docs.acme.example")
    identity = get_site_identity()
    assert identity.name == "AcmeLLM"
    assert identity.docs_url == "https://docs.acme.example"
    # Untouched fields keep the legacy defaults.
    assert identity.support_email == NEUTRAL_DEFAULT.support_email


def test_site_configuration_supplies_identity(monkeypatch):
    _force_manifest(
        monkeypatch,
        display_name="Acme",
        base_url="https://acme.example",
        support="help@acme.example",
    )
    identity = get_site_identity()
    assert identity.name == "Acme"
    assert identity.public_base_url == "https://acme.example"
    assert identity.support_email == "help@acme.example"


def test_env_beats_site_configuration(monkeypatch):
    _force_manifest(
        monkeypatch,
        display_name="Acme",
        base_url="https://acme.example",
        support="help@acme.example",
    )
    monkeypatch.setenv("SITE_NAME", "EnvName")
    assert get_site_identity().name == "EnvName"


def test_branding_supplies_docs_url_but_env_still_wins(monkeypatch):
    _force_manifest(
        monkeypatch,
        display_name="Acme",
        base_url="https://acme.example",
        support="help@acme.example",
        branding_config=SimpleNamespace(
            links=SimpleNamespace(docs_url="https://manifest-docs.acme.example")
        ),
    )

    assert get_site_identity().docs_url == "https://manifest-docs.acme.example"

    monkeypatch.setenv("SITE_DOCS_URL", "https://override-docs.acme.example")
    assert get_site_identity().docs_url == "https://override-docs.acme.example"


@pytest.mark.parametrize(
    "invalid_docs_url",
    [
        "http://insecure.example",
        "https://docs.acme.example?language=en",
        "https://docs.acme.example#install",
    ],
)
def test_invalid_docs_env_falls_back_to_valid_manifest_value(monkeypatch, invalid_docs_url):
    _force_manifest(
        monkeypatch,
        display_name="Acme",
        base_url="https://acme.example",
        support="help@acme.example",
        branding_config=SimpleNamespace(
            links=SimpleNamespace(docs_url="https://manifest-docs.acme.example")
        ),
    )
    monkeypatch.setenv("SITE_DOCS_URL", invalid_docs_url)

    assert get_site_identity().docs_url == "https://manifest-docs.acme.example"


def test_email_content_follows_identity(monkeypatch):
    monkeypatch.setenv("SITE_NAME", "Acme")
    html, _text = render_markdown_email("hello")
    assert "active Acme account." in html
    rendered = render_broadcast_template("quota_change", {"new_quota": "$5"})
    assert rendered["subject"] == "Your Acme quota has been updated"
    assert "active Acme account." in rendered["body_html"]


def test_broadcast_template_vars_cannot_spoof_site_name(monkeypatch):
    monkeypatch.setenv("SITE_NAME", "Acme")
    rendered = render_broadcast_template("quota_change", {"new_quota": "$5", "site_name": "Evil"})
    assert "Evil" not in rendered["body_html"]


def test_rag_system_prompt_follows_identity(monkeypatch):
    monkeypatch.setenv("SITE_NAME", "Acme")
    monkeypatch.setenv("SITE_DOCS_URL", "https://docs.acme.example")
    prompt = system_prompt()
    assert prompt.startswith("You are the Acme documentation assistant.")
    assert "https://docs.acme.example" in prompt
    assert "freeinference" not in prompt.lower()


def test_openrouter_attribution_follows_a_configured_identity(monkeypatch):
    """A configured deployment attributes as itself, headers included."""
    from serving.adapters.base import ModelConfig
    from serving.adapters.openrouter import OpenRouterAdapter

    monkeypatch.setenv("SITE_NAME", "Acme Inference")
    monkeypatch.setenv("SITE_PUBLIC_BASE_URL", "https://acme.example")

    adapter = OpenRouterAdapter(
        ModelConfig(id="m", name="m", provider="openrouter", base_url="https://x/v1", api_key="k")
    )
    headers = adapter._build_headers()

    assert headers["HTTP-Referer"] == "https://acme.example"
    assert headers["X-Title"] == "Acme Inference"


def test_quota_contact_follows_a_configured_identity(monkeypatch):
    """A configured deployment names its own support address in quota errors."""
    from serving.servers.auth import _quota_contact

    monkeypatch.setenv("SITE_SUPPORT_EMAIL", "help@acme.example")
    assert _quota_contact() == "help@acme.example"


def test_quota_note_is_empty_by_default_and_follows_the_setting(monkeypatch):
    """Unset, quota help invites an email; set, it says the deployment's note."""
    from serving.schemas_auth import QuotaInfo
    from serving.servers.auth import _quota_note

    monkeypatch.setenv("SITE_SUPPORT_EMAIL", "help@acme.example")
    assert get_site_identity().quota_note == ""
    unset = QuotaInfo(has_key=True)
    assert unset.quota_note == ""
    assert unset.increase_request_message == (
        "Need more quota? Email help@acme.example and explain your use case."
    )

    monkeypatch.setenv("SITE_QUOTA_NOTE", "Quotas adjust with load.")
    assert _quota_note() == "Quotas adjust with load."
    noted = QuotaInfo(has_key=True)
    assert noted.quota_note == "Quotas adjust with load."
    assert noted.increase_request_message == "Quotas adjust with load."


def test_usage_insights_targets_the_configured_gateway(monkeypatch):
    """Analysis calls follow the operator's own public base URL."""
    from serving.servers.routers.admin.usage_insights import _analysis_base_url

    monkeypatch.setenv("SITE_PUBLIC_BASE_URL", "https://acme.example")
    assert _analysis_base_url() == "https://acme.example/v1"


def test_no_module_hardcodes_openrouter_attribution():
    """Every OpenRouter call must attribute to whoever is running the gateway.

    The adapter learned this first; an admin-side endpoint probe kept its own
    literal headers and so reported a third party's traffic into this site's
    OpenRouter account. The rule is easier to keep as a rule than to remember
    at each new call site, so it is asserted over the source.
    """
    import re
    from pathlib import Path

    backend = Path(__file__).resolve().parents[4] / "apps" / "backend"
    helper = backend / "serving" / "adapters" / "openrouter.py"

    literal = re.compile(r'["\'](?:HTTP-Referer|X-Title)["\']\s*:\s*["\'][^"\']+["\']')
    offenders = [
        f"{path.relative_to(backend)}:{i}"
        for path in backend.rglob("*.py")
        for i, line in enumerate(path.read_text().splitlines(), start=1)
        if literal.search(line) and path != helper
    ]
    assert not offenders, (
        "these send a fixed OpenRouter attribution instead of the deployment's "
        f"own; call openrouter_attribution_headers() instead: {offenders}"
    )


async def test_an_invalid_site_document_leaves_the_neutral_identity(monkeypatch, caplog):
    # OpenRouter attribution and every email read the identity: an invalid
    # stored document must not fail them, and is reported once per change.
    from serving.adapters.openrouter import openrouter_attribution_headers
    from serving.config import app_config
    from tests.fixtures.app_config_store import FakeAppConfigStore, row

    stored = {
        "schema_version": 1,
        "distribution": {"id": "previous", "display_name": "Previous"},
        "api_token": "site-document-credential",
    }
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", json.dumps(stored))])
    monkeypatch.setenv("SITE_PUBLIC_BASE_URL", "https://gateway.example")
    with caplog.at_level("ERROR", logger="serving.config.distribution"):
        await app_config.load(store, bootstrap=False)
        app_config.attach(store)
        assert get_site_identity() == replace(
            NEUTRAL_DEFAULT, public_base_url="https://gateway.example"
        )
        assert openrouter_attribution_headers() == {
            "HTTP-Referer": "https://gateway.example",
            "X-Title": "HybridInference",
        }
    assert caplog.text.count("The public site configuration is not valid") == 1
    assert "SITE_CONFIGURATION: /api_token Extra inputs are not permitted" in caplog.text
    assert "site-document-credential" not in caplog.text

    caplog.clear()
    with caplog.at_level("ERROR", logger="serving.config.distribution"):
        await app_config.update({"SITE_NAME": "Renamed"}, updated_by="admin")
        assert get_site_identity().name == "Renamed"
        get_site_identity()
    assert caplog.text.count("The public site configuration is not valid") == 1
