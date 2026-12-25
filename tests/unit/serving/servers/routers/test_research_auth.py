"""The research platform's credential: hashes only, every entry matched, fails closed.

``RESEARCH_PLATFORM_CREDENTIALS`` holds the SHA-256 of each token the research
platform may present to ``/internal/research``. No token is accepted while the
list cannot be read or this process cannot confirm its configuration is
current; none is offered at all while the list is empty.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from serving.config import app_config
from serving.config.app_config import security_relevant
from serving.config.app_config_registry import static_entries, static_entry
from serving.config.settings import get_settings
from serving.servers.routers import digest_credentials, research_auth as auth
from tests.fixtures.app_config_store import FakeAppConfigStore, row

TOKEN = "oer_synthetic_research_token_0123456789abcdef"
OTHER_TOKEN = "oer_synthetic_second_token_0123456789abcdef0"
LATER = "2099-01-01T00:00:00Z"


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def credential(**over):
    return {"id": "openeval-1", "sha256": _sha(TOKEN), "expires_at": LATER, **over}


def _request() -> Request:
    return Request({"type": "http", "headers": [], "client": ("192.0.2.7", 1234)})


@pytest.fixture
def config_env(monkeypatch):
    for entry in static_entries():
        monkeypatch.delenv(entry.key, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    app_config.reset_state()
    get_settings.cache_clear()


def _set(monkeypatch, value) -> None:
    monkeypatch.setenv(auth.SETTING, value if isinstance(value, str) else json.dumps(value))


def _refusal(authorization: str | None) -> HTTPException:
    with pytest.raises(HTTPException) as refused:
        auth.require_research_platform(_request(), authorization)
    return refused.value


def test_the_setting_is_a_described_secret_integration():
    entry = static_entry(auth.SETTING)

    assert entry is not None
    assert entry.category == "integrations" and entry.description
    assert entry.secret and security_relevant(auth.SETTING)
    # A value that could never be read is refused before it is stored.
    with pytest.raises(ValueError):
        entry.validator("not json")
    entry.validator(json.dumps([credential()]))


def test_the_list_holds_only_digests(config_env):
    _set(config_env, [credential()])

    (parsed,) = auth.load_credentials()

    assert parsed.id == "openeval-1"
    assert TOKEN not in repr(parsed)


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        {"id": "openeval-1"},  # not a list
        [credential(sha256="short")],
        [credential(expires_at="2099-01-01T00:00:00")],  # no offset
        [credential(extra="x")],
        [credential(), credential(id="openeval-2")],  # one token twice
        [credential(), credential(sha256=_sha(OTHER_TOKEN))],  # one id twice
        [credential(id=f"c-{n}", sha256=f"{n:064x}") for n in range(auth.MAX_CREDENTIALS + 1)],
    ],
)
def test_a_list_that_cannot_be_read_refuses_every_token(config_env, value):
    _set(config_env, value)

    with pytest.raises(auth.CredentialsUnavailable):
        auth.load_credentials()
    refused = _refusal(f"Bearer {TOKEN}")
    assert refused.status_code == 503
    assert refused.detail["error"]["type"] == "research_auth_unavailable"


@pytest.mark.asyncio
async def test_a_stored_list_that_does_not_read_never_falls_back_to_the_environments(config_env):
    """The registry drops such a row; the older list it replaced may hold revoked tokens."""
    _set(config_env, [credential()])
    assert auth.load_credentials()

    await app_config.load(
        FakeAppConfigStore([row(auth.SETTING, json.dumps([credential(sha256="short")]))])
    )

    with pytest.raises(auth.CredentialsUnavailable):
        auth.load_credentials()


def test_a_stale_configuration_refuses_every_token(config_env, monkeypatch):
    _set(config_env, [credential()])
    monkeypatch.setattr(app_config, "seconds_since_read", lambda: 31.0)

    assert _refusal(f"Bearer {TOKEN}").status_code == 503

    monkeypatch.setattr(app_config, "seconds_since_read", lambda: 29.0)
    assert auth.require_research_platform(_request(), f"Bearer {TOKEN}").credential_id == (
        "openeval-1"
    )


def test_no_credential_means_no_research_api(config_env):
    refused = _refusal(f"Bearer {TOKEN}")

    assert refused.status_code == 404
    assert refused.detail["error"]["type"] == "research_api_not_configured"


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        TOKEN,  # not a bearer token
        f"Bearer {OTHER_TOKEN}",
        f"Basic {TOKEN}",
        "Bearer café-" + "x" * 40,  # any byte a header may carry
    ],
)
def test_anything_but_a_listed_token_is_unauthorized(config_env, authorization):
    _set(config_env, [credential()])

    refused = _refusal(authorization)

    assert refused.status_code == 401
    assert refused.detail["error"]["type"] == "unauthorized"


def test_an_expired_token_is_unauthorized(config_env):
    _set(config_env, [credential(expires_at="2001-01-01T00:00:00Z")])

    refused = _refusal(f"Bearer {TOKEN}")

    assert refused.status_code == 401
    assert refused.detail["error"]["message"] == "Token expired."


def test_every_entry_is_compared_and_a_rotation_admits_both(config_env, monkeypatch):
    """Each entry is compared, so timing does not reveal which matched."""
    _set(config_env, [credential(), credential(id="openeval-2", sha256=_sha(OTHER_TOKEN))])
    compared: list[str] = []
    real = digest_credentials.hmac.compare_digest

    def counting(stored, presented):
        compared.append(stored)
        return real(stored, presented)

    monkeypatch.setattr(digest_credentials.hmac, "compare_digest", counting)

    first = auth.require_research_platform(_request(), f"Bearer {TOKEN}")
    assert len(compared) == 2
    second = auth.require_research_platform(_request(), f"Bearer {OTHER_TOKEN}")

    assert (first.credential_id, second.credential_id) == ("openeval-1", "openeval-2")
    assert len(compared) == 4


def test_the_caller_acts_as_a_service_and_names_its_credential(config_env):
    _set(config_env, [credential()])

    caller = auth.require_research_platform(_request(), f"Bearer {TOKEN}")

    assert caller.actor.type == "service"
    assert caller.actor.id is None
    assert caller.name == "research:openeval-1"


def test_the_research_platforms_sign_in_callbacks_are_a_security_setting():
    from serving.utils.identity_tokens import ENV_OPENEVAL_REDIRECTS

    entry = static_entry(ENV_OPENEVAL_REDIRECTS)

    assert entry is not None and entry.category == "integrations" and entry.description
    assert security_relevant(ENV_OPENEVAL_REDIRECTS)
