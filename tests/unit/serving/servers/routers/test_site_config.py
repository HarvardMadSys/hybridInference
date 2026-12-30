"""Contract for the public /site-config endpoint."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.config.distribution import get_distribution_config
from serving.config.settings import get_settings
from serving.servers.routers import site_config
from tests.fixtures.application_documents import seed_site

_REPO_ROOT = Path(__file__).resolve().parents[5]
_BRANDING_EXAMPLE = _REPO_ROOT / "config" / "examples" / "branding.example.json"

MANIFEST = """\
schema_version: 1
distribution:
  id: example-site
  display_name: Example Site
  release: 2026.07.1
site:
  public_base_url: https://gateway.example.com
  support_email: admin@example.com
features:
  routers: [fixed, routewise]
  public_signup: true
"""


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("SITE_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("SITE_DOCS_URL", raising=False)
    monkeypatch.delenv("SITE_SUPPORT_EMAIL", raising=False)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    yield
    get_settings.cache_clear()
    get_distribution_config.cache_clear()


@pytest.fixture
async def client():
    app = FastAPI()
    app.include_router(site_config.router)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_serves_manifest_site_identity(client, monkeypatch, tmp_path):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(MANIFEST)
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    resp = await client.get("/site-config")
    body = resp.json()
    assert body["distribution"] == {
        "id": "example-site",
        "display_name": "Example Site",
        "release": "2026.07.1",
    }
    assert body["site"]["public_base_url"] == "https://gateway.example.com"
    assert body["site"]["support_email"] == "admin@example.com"
    assert body["features"]["routers"] == ["fixed", "routewise"]
    assert body["branding"] is None


@pytest.mark.asyncio
async def test_site_identity_env_overrides_manifest_site_fields(client, monkeypatch, tmp_path):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(MANIFEST)
    seed_site(monkeypatch, manifest)
    monkeypatch.setenv("SITE_PUBLIC_BASE_URL", "http://localhost:13001")
    monkeypatch.setenv("SITE_SUPPORT_EMAIL", "support@local.dev")
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    body = (await client.get("/site-config")).json()

    assert body["site"] == {
        "public_base_url": "http://localhost:13001",
        "support_email": "support@local.dev",
    }
    assert body["distribution"] == {
        "id": "example-site",
        "display_name": "Example Site",
        "release": "2026.07.1",
    }
    assert body["features"]["public_signup"] is True


@pytest.mark.asyncio
async def test_serves_validated_public_branding_with_docs_override(client, monkeypatch, tmp_path):
    branding = tmp_path / "branding" / "site.yaml"
    branding.parent.mkdir()
    branding.write_text(_BRANDING_EXAMPLE.read_text())
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        MANIFEST.replace(
            "features:\n",
            "  branding: ./branding/site.yaml\nfeatures:\n",
        )
    )
    seed_site(monkeypatch, manifest)
    monkeypatch.setenv("SITE_DOCS_URL", "https://override-docs.example.com")
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    body = (await client.get("/site-config")).json()

    assert body["schema_version"] == 1
    public_branding = body["branding"]
    assert set(public_branding) == {
        "app_description",
        "site_host",
        "organization",
        "links",
        "example",
        "analytics",
        "signup",
        "storage_key_prefix",
        "data_policy_notice",
        "assets",
        "team",
        "sponsors",
    }
    assert public_branding["links"] == {
        "docs_url": "https://override-docs.example.com",
        "status_url": "https://status.example.com",
        "github_url": "https://github.com/example/hybridInference",
        "nav": [{"label": "Example Project", "url": "https://project.example.com"}],
        "footer": [{"label": "Example Program", "url": "https://program.example.com"}],
    }
    assert public_branding["signup"] == {
        "turnstile_site_key": "",
        "fast_track_domain": "",
        "fast_track_org": "",
    }
    assert public_branding["example"]["api_key_env_var"] == "EXAMPLE_INFERENCE_API_KEY"
    assert "schema_version" not in public_branding
    assert str(tmp_path) not in str(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_docs_url",
    [
        "http://insecure.example.com",
        "https://docs.example.com?language=en",
        "https://docs.example.com#install",
    ],
)
async def test_invalid_docs_override_cannot_invalidate_runtime_branding(
    client, monkeypatch, tmp_path, invalid_docs_url
):
    branding = tmp_path / "branding" / "site.yaml"
    branding.parent.mkdir()
    branding.write_text(_BRANDING_EXAMPLE.read_text())
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        MANIFEST.replace(
            "features:\n",
            "  branding: ./branding/site.yaml\nfeatures:\n",
        )
    )
    seed_site(monkeypatch, manifest)
    monkeypatch.setenv("SITE_DOCS_URL", invalid_docs_url)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    body = (await client.get("/site-config")).json()

    assert body["branding"]["links"]["docs_url"] == "https://docs.example.com"
    assert body["branding"]["site_host"] == "inference.example.com"


@pytest.mark.asyncio
async def test_never_leaks_server_paths(client, monkeypatch, tmp_path):
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(MANIFEST)
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    body = (await client.get("/site-config")).json()
    text = str(body)
    assert "terms.md" not in text
    assert str(tmp_path) not in text
    assert set(body["site"]) == {"public_base_url", "support_email"}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_manifest", [False, True], ids=["neutral", "manifest"])
async def test_phone_auth_flag_is_sent_only_while_enabled(
    client, monkeypatch, tmp_path, with_manifest
):
    # Consoles from before phone registration parse `features` strictly and
    # refuse the whole document, so every page, over a key they do not know.
    if with_manifest:
        manifest = tmp_path / "distribution.yaml"
        manifest.write_text(MANIFEST)
        seed_site(monkeypatch, manifest)
        get_settings.cache_clear()
        get_distribution_config.cache_clear()

    monkeypatch.setattr(site_config, "is_sms_enabled", lambda: False)
    body = (await client.get("/site-config")).json()
    features = body["features"]
    # Only the keys every console accepts.
    assert set(features) == {"routers", "public_signup", "rag"}
    assert "phone_auth_policy" not in body

    monkeypatch.setattr(site_config, "is_sms_enabled", lambda: True)
    monkeypatch.setenv("SMS_DEFAULT_COUNTRY_CODE", "86")
    get_settings.cache_clear()
    body = (await client.get("/site-config")).json()
    features = body["features"]
    assert features["phone_auth"] is True
    assert body["phone_auth_policy"] == {"default_country_code": "86"}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_manifest", [False, True], ids=["neutral", "manifest"])
async def test_research_consent_flag_is_sent_only_while_enabled(
    client, monkeypatch, tmp_path, with_manifest, consent_policy
):
    # Off is the default and is left out, like phone_auth: an older console
    # parses `features` strictly. On, the console shows the research terms.
    if with_manifest:
        manifest = tmp_path / "distribution.yaml"
        manifest.write_text(MANIFEST)
        seed_site(monkeypatch, manifest)
        get_settings.cache_clear()
        get_distribution_config.cache_clear()

    monkeypatch.setattr(site_config, "public_terms", lambda: None)
    site = (await client.get("/site-config")).json()
    assert "research_consent" not in site["features"]
    assert "consent_terms" not in site

    monkeypatch.setattr(site_config, "public_terms", lambda: consent_policy)
    site = (await client.get("/site-config")).json()
    assert site["features"]["research_consent"] is True
    assert site["consent_terms"] == consent_policy


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["true", "false", "null"])
async def test_rag_public_flag_is_sent_only_while_on(client, monkeypatch, tmp_path, value):
    # Off is the default and is left out, like the other opt-in flags: an older
    # console parses `features` strictly.
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        f"schema_version: 1\ndistribution:\n  id: test\nfeatures:\n  rag_public: {value}\n"
    )
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    features = (await client.get("/site-config")).json()["features"]
    assert features.get("rag_public") == (True if value == "true" else None)
    assert ("rag_public" in features) is (value == "true")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["true", "false", "null"])
async def test_experiments_flag_is_sent_only_while_on(client, monkeypatch, tmp_path, value):
    # Off is the default and is left out, like the other opt-in flags: an older
    # console parses `features` strictly.
    manifest = tmp_path / "distribution.yaml"
    manifest.write_text(
        f"schema_version: 1\ndistribution:\n  id: test\nfeatures:\n  experiments: {value}\n"
    )
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    get_distribution_config.cache_clear()

    features = (await client.get("/site-config")).json()["features"]
    assert features.get("experiments") == (True if value == "true" else None)
    assert ("experiments" in features) is (value == "true")


@pytest.mark.asyncio
async def test_experiments_flag_is_omitted_without_a_manifest(client):
    features = (await client.get("/site-config")).json()["features"]
    assert "experiments" not in features


@pytest.mark.asyncio
@pytest.mark.parametrize("with_manifest", [False, True], ids=["neutral", "manifest"])
async def test_reports_pending_setup_and_incomplete_configuration(
    client, monkeypatch, tmp_path, with_manifest
):
    from unittest.mock import AsyncMock, MagicMock

    from serving.config.app_config import ConfigHealth
    from serving.setup_state import init_setup_state

    if with_manifest:
        manifest = tmp_path / "distribution.yaml"
        manifest.write_text(MANIFEST)
        seed_site(monkeypatch, manifest)
        get_settings.cache_clear()
        get_distribution_config.cache_clear()
    store = MagicMock()
    store.get_or_create_setup_code = AsyncMock(return_value="ABCDEFGHJKLM")
    await init_setup_state(store)
    monkeypatch.setattr(
        site_config,
        "get_config_health",
        lambda: ConfigHealth(missing=("SMTP_PASSWORD",), pending_restart=("CORS_ALLOWED_ORIGINS",)),
    )

    body = (await client.get("/site-config")).json()

    assert body["setup"] == {"required": True}
    assert body["configuration"] == {"incomplete": True}
    # Public document: whether something is missing, never which setting,
    # and never the setup code.
    assert "SMTP_PASSWORD" not in str(body)
    assert "CORS_ALLOWED_ORIGINS" not in str(body)
    assert "ABCD" not in str(body)


@pytest.mark.asyncio
async def test_an_invalid_stored_site_document_serves_the_neutral_document(client, monkeypatch):
    # A row stored before the validator, or by hand: the console must still
    # load, Admin Settings included, so it can be corrected there.
    import json

    from serving.config import app_config
    from tests.fixtures.app_config_store import FakeAppConfigStore, row

    stored = {
        "schema_version": 1,
        "distribution": {"id": "previous", "display_name": "Previous"},
        "features": {"public_signup": True},
        "paths": {"models": "models.yaml"},
    }
    store = FakeAppConfigStore([row("SITE_CONFIGURATION", json.dumps(stored))])
    await app_config.load(store, bootstrap=False)

    response = await client.get("/site-config")

    assert response.status_code == 200
    body = response.json()
    assert body["distribution"]["id"] == "neutral"
    assert body["branding"] is None
    # It may have carried a restriction: signup and RAG are reported off, as
    # their APIs close them, and the configuration incomplete.
    assert body["features"]["public_signup"] is False
    assert body["features"]["rag"] is False
    assert body["configuration"]["incomplete"] is True
    assert "models.yaml" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("with_manifest", [False, True], ids=["neutral", "manifest"])
async def test_single_sign_on_is_announced_at_the_top_level_and_names_no_provider(
    client, monkeypatch, tmp_path, with_manifest
):
    # ``features`` is parsed strictly by consoles: a console that predates
    # single sign-on must be able to ignore the announcement, so it is a
    # top-level key and adds nothing to ``features``.
    if with_manifest:
        manifest = tmp_path / "distribution.yaml"
        manifest.write_text(MANIFEST)
        seed_site(monkeypatch, manifest)
        get_settings.cache_clear()
        get_distribution_config.cache_clear()

    monkeypatch.setattr(site_config, "enabled_providers", lambda: [])
    body = (await client.get("/site-config")).json()
    assert "sso" not in body
    features = set(body["features"])

    monkeypatch.setattr(site_config, "enabled_providers", lambda: [object()])
    body = (await client.get("/site-config")).json()
    # Only that it is offered: not by whom, nor for which email domains.
    assert body["sso"] == {"enabled": True}
    assert set(body["features"]) == features
