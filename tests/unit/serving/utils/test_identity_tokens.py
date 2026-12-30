"""Tests for cross-service authorization codes and identity tokens."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from functools import partial
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from serving.config.settings import settings
from serving.servers.deps import get_current_user, get_operational_store
from serving.servers.middleware.error import install_error_handlers
from serving.servers.routers import identity
from serving.utils import identity_keys, identity_tokens
from serving.utils.identity_keys import ENV_PRIVATE_KEY, ENV_RETIRING_PUBLIC_KEYS
from serving.utils.identity_tokens import (
    CLOUD_AGENT_CLIENT_ID,
    ENV_ALLOWED_REDIRECTS,
    ENV_ISSUER,
    IDENTITY_CLIENTS,
    IdentityNotConfigured,
    InvalidAuthorizationRequest,
)

REDIRECT = "https://agents.staging.freeinference.org/auth/callback"
EXAMPLE_CLIENT_ID = "example"
ENV_EXAMPLE_REDIRECTS = "IDENTITY_EXAMPLE_REDIRECTS"
EXAMPLE_REDIRECT = "https://research.example.org/auth/callback"
ISSUER = "https://staging.freeinference.org"
VERIFIER = "a" * 64


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


CHALLENGE = _challenge(VERIFIER)


@pytest.fixture(scope="module")
def rsa_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    identity_keys.reset_cache()
    monkeypatch.delenv(ENV_ISSUER, raising=False)
    monkeypatch.delenv(ENV_ALLOWED_REDIRECTS, raising=False)
    monkeypatch.delenv(ENV_EXAMPLE_REDIRECTS, raising=False)
    monkeypatch.delenv(ENV_RETIRING_PUBLIC_KEYS, raising=False)
    monkeypatch.setattr(settings, "base_url", "", raising=False)
    yield
    identity_keys.reset_cache()


@pytest.fixture
def configured(monkeypatch, rsa_pem: str) -> None:
    monkeypatch.setenv(ENV_PRIVATE_KEY, rsa_pem)
    monkeypatch.setenv(ENV_ISSUER, ISSUER)
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, f"{REDIRECT},https://agents.freeinference.org/cb")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_issuer_prefers_the_explicit_setting(monkeypatch) -> None:
    monkeypatch.setenv(ENV_ISSUER, ISSUER)
    monkeypatch.setattr(settings, "base_url", "https://wrong.example", raising=False)
    assert identity_tokens.issuer() == ISSUER


def test_issuer_falls_back_to_base_url(monkeypatch) -> None:
    monkeypatch.setattr(settings, "base_url", ISSUER + "/", raising=False)
    assert identity_tokens.issuer() == ISSUER  # trailing slash stripped


def test_allowed_redirects_parses_and_trims(monkeypatch) -> None:
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, f" {REDIRECT} , ,https://b.example/cb ")
    assert identity_tokens.allowed_redirects() == (REDIRECT, "https://b.example/cb")


def test_allowed_redirects_empty_is_not_configured(monkeypatch) -> None:
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, " , ")
    with pytest.raises(IdentityNotConfigured):
        identity_tokens.allowed_redirects()


def test_issuance_requires_key_issuer_and_redirects(monkeypatch, rsa_pem: str) -> None:
    with pytest.raises(IdentityNotConfigured):
        identity_tokens.assert_issuance_configured()
    monkeypatch.setenv(ENV_PRIVATE_KEY, rsa_pem)
    with pytest.raises(IdentityNotConfigured):
        identity_tokens.assert_issuance_configured()
    monkeypatch.setenv(ENV_ISSUER, ISSUER)
    with pytest.raises(IdentityNotConfigured):
        identity_tokens.assert_issuance_configured()
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, REDIRECT)
    identity_tokens.assert_issuance_configured()


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


def test_unknown_client_is_rejected(configured) -> None:
    with pytest.raises(InvalidAuthorizationRequest, match="client_id"):
        identity_tokens.validate_authorization_request(
            client_id="somebody-else", redirect_uri=REDIRECT, method="S256"
        )


def test_plain_challenge_method_is_rejected(configured) -> None:
    with pytest.raises(InvalidAuthorizationRequest, match="S256"):
        identity_tokens.validate_authorization_request(
            client_id=CLOUD_AGENT_CLIENT_ID, redirect_uri=REDIRECT, method="plain"
        )


@pytest.mark.parametrize(
    "attempt",
    [
        REDIRECT + ".attacker.test",
        REDIRECT + "/../../evil",
        REDIRECT + "?next=https://evil.example",
        "https://agents.staging.freeinference.org.attacker.test/auth/callback",
    ],
)
def test_redirect_match_is_exact_not_prefix(configured, attempt: str) -> None:
    """A near-miss redirect is the whole point of an allowlist.

    Anything looser than equality — prefix, host suffix, "starts with" — admits
    a domain the attacker controls, and those are the ones they would register.
    """
    with pytest.raises(InvalidAuthorizationRequest):
        identity_tokens.validate_authorization_request(
            client_id=CLOUD_AGENT_CLIENT_ID, redirect_uri=attempt, method="S256"
        )


# ---------------------------------------------------------------------------
# PKCE and token minting
# ---------------------------------------------------------------------------


def test_pkce_rejects_a_different_verifier() -> None:
    assert identity_tokens.verify_pkce(verifier="b" * 64, challenge=CHALLENGE) is False


def test_minted_token_verifies_against_the_published_key(configured) -> None:
    token = identity_tokens.mint_identity_token(user_id="user_1")
    (published,) = identity_keys.public_jwks()["keys"]
    assert jwt.get_unverified_header(token)["kid"] == published["kid"]

    claims = jwt.decode(
        token,
        jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(published)),
        algorithms=["RS256"],
        audience=CLOUD_AGENT_CLIENT_ID,
        issuer=ISSUER,
    )
    assert claims["sub"] == "user_1"
    assert set(claims) == {"iss", "aud", "sub", "iat", "exp"}
    assert claims["exp"] - claims["iat"] == identity_tokens.TOKEN_TTL_SECONDS


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


class FakeStore:
    """The two code methods plus user lookup, with real single-use semantics."""

    def __init__(self) -> None:
        self.codes: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}

    async def create_identity_auth_code(
        self,
        *,
        code_hash: str,
        user_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        expires_at: datetime,
        scope: str | None = None,
    ) -> None:
        self.codes[code_hash] = {
            "user_id": user_id,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "expires_at": expires_at,
            "scope": scope,
            "used_at": None,
        }

    async def consume_identity_auth_code(self, code_hash: str) -> dict[str, Any] | None:
        row = self.codes.get(code_hash)
        if row is None or row["used_at"] is not None or row["expires_at"] <= datetime.now(UTC):
            return None
        row["used_at"] = datetime.now(UTC)
        kept = ("user_id", "client_id", "redirect_uri", "code_challenge", "scope")
        return {k: row[k] for k in kept}

    async def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        return self.users.get(user_id)


@pytest.fixture
def store() -> FakeStore:
    fake = FakeStore()
    fake.users["user_1"] = {
        "id": "user_1",
        "email": "a@b.test",
        "role": "pro",
        "status": "active",
    }
    return fake


@pytest.fixture
def client(store: FakeStore) -> TestClient:
    app = FastAPI()
    app.include_router(identity.router)
    install_error_handlers(app)
    app.dependency_overrides[get_operational_store] = lambda: store
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "user_1", "role": "pro"}
    return TestClient(app)


def _request_code(client: TestClient, **overrides: Any) -> Any:
    body = {
        "client_id": CLOUD_AGENT_CLIENT_ID,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    body.update(overrides)
    return client.post("/v1/identity/code", json=body)


def _exchange(client: TestClient, code: str, **overrides: Any) -> Any:
    body = {
        "code": code,
        "code_verifier": VERIFIER,
        "client_id": CLOUD_AGENT_CLIENT_ID,
        "redirect_uri": REDIRECT,
    }
    body.update(overrides)
    return client.post("/v1/identity/token", json=body)


def test_code_endpoint_issues_a_code(client: TestClient, configured) -> None:
    response = _request_code(client)
    assert response.status_code == 200
    assert response.json()["expires_in"] == identity_tokens.CODE_TTL_SECONDS
    assert response.json()["code"]


def test_code_is_stored_hashed_never_in_the_clear(
    client: TestClient, store: FakeStore, configured
) -> None:
    """A read of the table must not yield anything exchangeable."""
    code = _request_code(client).json()["code"]
    assert code not in store.codes
    assert identity_tokens.hash_code(code) in store.codes


@pytest.mark.parametrize(
    "overrides",
    [
        {"client_id": "somebody-else"},
        {"redirect_uri": "https://evil.example/cb"},
        {"code_challenge_method": "plain"},
    ],
)
def test_code_endpoint_rejects_bad_requests(
    client: TestClient, configured, overrides: dict[str, Any]
) -> None:
    response = _request_code(client, **overrides)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request"


@pytest.mark.parametrize(
    ("missing", "expected_status", "expected_type"),
    [
        ("key", 404, "identity_not_configured"),
        ("issuer", 404, "identity_not_configured"),
        ("broken_key", 500, "identity_key_misconfigured"),
        ("broken_retiring_key", 500, "identity_key_misconfigured"),
    ],
)
def test_code_endpoint_refuses_partial_issuance_configuration(
    client: TestClient,
    store: FakeStore,
    monkeypatch,
    rsa_pem: str,
    missing: str,
    expected_status: int,
    expected_type: str,
) -> None:
    """A code is only worth issuing if it can actually be redeemed.

    With redirects configured but the signing key missing or broken, the old
    behaviour minted a code happily; /token then consumed it and failed. Since a
    failed exchange burns the code, the caller retried into the same wall with
    nothing pointing at the real cause.

    ``broken_retiring_key`` is the case a ``signing_kid`` precheck misses: the
    signing key is fine, so a token would be minted and signed — but /jwks
    answers 500, leaving the consumer nothing to verify it against. Issuance has
    to require the whole published set, not just the half it signs with.
    """
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, REDIRECT)
    if missing == "key":
        monkeypatch.setenv(ENV_ISSUER, ISSUER)
        monkeypatch.delenv(ENV_PRIVATE_KEY, raising=False)
    elif missing == "issuer":
        monkeypatch.setenv(ENV_PRIVATE_KEY, rsa_pem)
        monkeypatch.delenv(ENV_ISSUER, raising=False)
    elif missing == "broken_retiring_key":
        monkeypatch.setenv(ENV_ISSUER, ISSUER)
        monkeypatch.setenv(ENV_PRIVATE_KEY, rsa_pem)
        monkeypatch.setenv(ENV_RETIRING_PUBLIC_KEYS, "-----BEGIN PUBLIC KEY-----\nnot base64\n")
    else:
        monkeypatch.setenv(ENV_ISSUER, ISSUER)
        monkeypatch.setenv(ENV_PRIVATE_KEY, "definitely not a key")

    response = _request_code(client)
    assert response.status_code == expected_status
    assert response.json()["error"]["type"] == expected_type
    # And nothing was handed out: no code exists to be burned later.
    assert store.codes == {}


def test_exchange_returns_a_verifiable_identity_token(client: TestClient, configured) -> None:
    code = _request_code(client).json()["code"]
    response = _exchange(client, code)
    assert response.status_code == 200
    payload = response.json()
    assert payload["token_type"] == "Bearer"
    assert payload["expires_in"] == identity_tokens.TOKEN_TTL_SECONDS

    (published,) = identity_keys.public_jwks()["keys"]
    claims = jwt.decode(
        payload["access_token"],
        jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(published)),
        algorithms=["RS256"],
        audience=CLOUD_AGENT_CLIENT_ID,
        issuer=ISSUER,
    )
    assert claims["sub"] == "user_1"
    assert set(claims) == {"iss", "aud", "sub", "iat", "exp"}


def test_a_code_cannot_be_exchanged_twice(client: TestClient, configured) -> None:
    code = _request_code(client).json()["code"]
    assert _exchange(client, code).status_code == 200
    replay = _exchange(client, code)
    assert replay.status_code == 400
    assert replay.json()["error"]["type"] == "invalid_grant"


def test_a_failed_exchange_burns_the_code(client: TestClient, configured) -> None:
    """One redemption attempt per code, whatever its outcome.

    Not what makes a stolen code useless — PKCE already does that, since a code
    without its verifier cannot be redeemed at all. This is the narrower
    property: a code gets one attempt, so it cannot be probed for the rest of
    its lifetime. The cost is that anyone able to read a code can spend that one
    attempt and force the real client to restart; see the trade recorded in
    ``serving.utils.identity_tokens``.
    """
    code = _request_code(client).json()["code"]
    assert _exchange(client, code, code_verifier="b" * 64).status_code == 400
    assert _exchange(client, code).status_code == 400


def test_our_own_misconfiguration_does_not_burn_the_code(
    client: TestClient, monkeypatch, configured
) -> None:
    """The other side of burn-on-failure: it is the *caller's* cost, not ours.

    A code gets one attempt because the caller might be an attacker holding a
    stolen one. A deployment that breaks between issuance and exchange is not
    that, and consuming the code there would destroy the retry that succeeds the
    moment an operator fixes the configuration — for a mistake the caller had no
    part in.
    """
    code = _request_code(client).json()["code"]

    monkeypatch.setenv(ENV_RETIRING_PUBLIC_KEYS, "-----BEGIN PUBLIC KEY-----\nnot base64\n")
    broken = _exchange(client, code)
    assert broken.status_code == 500
    assert broken.json()["error"]["type"] == "identity_key_misconfigured"

    monkeypatch.delenv(ENV_RETIRING_PUBLIC_KEYS)
    assert _exchange(client, code).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"code_verifier": "b" * 64},
        {"client_id": "somebody-else"},
        {"redirect_uri": "https://agents.freeinference.org/cb"},
    ],
)
def test_exchange_rejects_mismatches(
    client: TestClient, configured, overrides: dict[str, Any]
) -> None:
    code = _request_code(client).json()["code"]
    response = _exchange(client, code, **overrides)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_grant"


def test_exchange_rejects_an_unknown_code(client: TestClient, configured) -> None:
    assert _exchange(client, "never-issued").status_code == 400


@pytest.mark.parametrize("status_value", ["suspended", "deleted", "pending_approval"])
def test_exchange_refuses_an_account_that_may_not_sign_in(
    client: TestClient, store: FakeStore, configured, status_value: str
) -> None:
    """Status is re-read at exchange, not trusted from when the code was issued.

    A suspension in that window has to take effect now, not after the identity
    token expires wherever it was sent.
    """
    code = _request_code(client).json()["code"]
    store.users["user_1"]["status"] = status_value
    response = _exchange(client, code)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "account_unavailable"


def test_exchange_refuses_a_vanished_account(
    client: TestClient, store: FakeStore, configured
) -> None:
    code = _request_code(client).json()["code"]
    store.users.clear()
    assert _exchange(client, code).status_code == 403


# ---------------------------------------------------------------------------
# A second client: the research platform
# ---------------------------------------------------------------------------


@pytest.fixture
def extra_client(monkeypatch):
    from serving.config import app_config_registry as registry

    monkeypatch.setattr(identity_tokens, "EMAIL_CLIENTS", frozenset())
    monkeypatch.setattr(registry, "_EXTENSION_ENTRIES", dict(registry._EXTENSION_ENTRIES))
    try:
        identity_tokens.register_identity_client(
            client_id=EXAMPLE_CLIENT_ID,
            label="Example",
            redirects_key=ENV_EXAMPLE_REDIRECTS,
            include_email=True,
        )
        yield
    finally:
        identity_tokens._clients.pop(EXAMPLE_CLIENT_ID, None)
        identity_tokens._labels.pop(EXAMPLE_CLIENT_ID, None)
        registry.invalidate_config_registry()


@pytest.fixture
def both_clients(configured, monkeypatch, extra_client) -> None:
    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)


def _claims(token: str, audience: str) -> dict[str, Any]:
    (published,) = identity_keys.public_jwks()["keys"]
    return jwt.decode(
        token,
        jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(published)),
        algorithms=["RS256"],
        audience=audience,
        issuer=ISSUER,
    )


def test_a_setting_cannot_register_a_client(monkeypatch):
    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)
    assert identity_tokens.public_identity_clients() == {}
    with pytest.raises(InvalidAuthorizationRequest):
        identity_tokens.allowed_redirects(EXAMPLE_CLIENT_ID)


def test_an_extension_declares_its_own_client(extra_client, monkeypatch) -> None:
    from serving.config.app_config import security_relevant
    from serving.config.app_config_registry import static_entry

    assert security_relevant(ENV_EXAMPLE_REDIRECTS)
    assert static_entry(ENV_EXAMPLE_REDIRECTS).category == "integrations"
    assert identity_tokens.public_identity_clients() == {}
    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)
    assert identity_tokens.public_identity_clients() == {EXAMPLE_CLIENT_ID: "Example"}
    with pytest.raises(ValueError, match="duplicate"):
        identity_tokens.register_identity_client(
            client_id=CLOUD_AGENT_CLIENT_ID, label="Other", redirects_key="IDENTITY_OTHER_REDIRECTS"
        )

    assert dict(IDENTITY_CLIENTS) == {
        CLOUD_AGENT_CLIENT_ID: ENV_ALLOWED_REDIRECTS,
        EXAMPLE_CLIENT_ID: ENV_EXAMPLE_REDIRECTS,
    }


def test_each_client_is_its_own_audience(both_clients) -> None:
    token = identity_tokens.mint_identity_token(user_id="user_1", client_id=EXAMPLE_CLIENT_ID)

    assert _claims(token, EXAMPLE_CLIENT_ID)["aud"] == EXAMPLE_CLIENT_ID
    with pytest.raises(jwt.InvalidAudienceError):
        _claims(token, CLOUD_AGENT_CLIENT_ID)
    with pytest.raises(jwt.InvalidAudienceError):
        _claims(identity_tokens.mint_identity_token(user_id="user_1"), EXAMPLE_CLIENT_ID)


def test_no_token_is_minted_for_an_unknown_client(both_clients) -> None:
    with pytest.raises(ValueError, match="unknown identity client"):
        identity_tokens.mint_identity_token(user_id="user_1", client_id="somebody-else")


def test_a_client_is_configured_by_its_own_callbacks(configured, monkeypatch, extra_client) -> None:
    identity_tokens.assert_issuance_configured(CLOUD_AGENT_CLIENT_ID)
    with pytest.raises(IdentityNotConfigured, match=ENV_EXAMPLE_REDIRECTS):
        identity_tokens.assert_issuance_configured(EXAMPLE_CLIENT_ID)

    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)
    monkeypatch.delenv(ENV_ALLOWED_REDIRECTS)
    identity_tokens.assert_issuance_configured(EXAMPLE_CLIENT_ID)
    with pytest.raises(IdentityNotConfigured, match=ENV_ALLOWED_REDIRECTS):
        identity_tokens.assert_issuance_configured()
    # An unknown client is the caller's mistake, refused as a request, not as configuration.
    identity_tokens.assert_issuance_configured("somebody-else")


def test_no_client_configured_means_no_identity(configured, monkeypatch) -> None:
    monkeypatch.delenv(ENV_ALLOWED_REDIRECTS)

    with pytest.raises(IdentityNotConfigured):
        identity_tokens.assert_issuance_configured("somebody-else")


@pytest.mark.parametrize(
    ("client_id", "redirect_uri"),
    [(EXAMPLE_CLIENT_ID, REDIRECT), (CLOUD_AGENT_CLIENT_ID, EXAMPLE_REDIRECT)],
)
def test_one_clients_callback_is_never_anothers(both_clients, client_id, redirect_uri) -> None:
    with pytest.raises(InvalidAuthorizationRequest, match="redirect_uri"):
        identity_tokens.validate_authorization_request(
            client_id=client_id, redirect_uri=redirect_uri, method="S256"
        )


def test_the_research_platform_signs_in_with_a_token_of_its_own(
    client: TestClient, both_clients
) -> None:
    code = _request_code(client, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT).json()[
        "code"
    ]

    response = _exchange(client, code, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT)

    assert response.status_code == 200, response.text
    claims = _claims(response.json()["access_token"], EXAMPLE_CLIENT_ID)
    assert claims["sub"] == "user_1"


def test_only_the_research_platform_s_token_carries_an_email(both_clients) -> None:
    research = identity_tokens.mint_identity_token(
        user_id="user_1", client_id=EXAMPLE_CLIENT_ID, email="a@b.test"
    )
    agent = identity_tokens.mint_identity_token(
        user_id="user_1", client_id=CLOUD_AGENT_CLIENT_ID, email="a@b.test"
    )
    research_without = identity_tokens.mint_identity_token(
        user_id="user_1", client_id=EXAMPLE_CLIENT_ID
    )

    assert _claims(research, EXAMPLE_CLIENT_ID)["email"] == "a@b.test"
    assert set(_claims(agent, CLOUD_AGENT_CLIENT_ID)) == {"iss", "aud", "sub", "iat", "exp"}
    assert "email" not in _claims(research_without, EXAMPLE_CLIENT_ID)


@pytest.mark.parametrize("verified", [True, False])
def test_a_sign_in_tells_the_research_platform_a_verified_email_alone(
    client: TestClient, store: FakeStore, both_clients, verified: bool
) -> None:
    store.users["user_1"]["email_verified"] = verified
    research_code = _request_code(
        client, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT
    ).json()["code"]
    agent_code = _request_code(client).json()["code"]

    research = _exchange(
        client, research_code, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT
    )
    agent = _exchange(client, agent_code)

    research_claims = _claims(research.json()["access_token"], EXAMPLE_CLIENT_ID)
    assert research_claims.get("email") == ("a@b.test" if verified else None)
    assert "email" not in _claims(agent.json()["access_token"], CLOUD_AGENT_CLIENT_ID)


@pytest.mark.parametrize(
    ("issued_for", "exchanged_by"),
    [
        ((CLOUD_AGENT_CLIENT_ID, REDIRECT), (EXAMPLE_CLIENT_ID, EXAMPLE_REDIRECT)),
        ((EXAMPLE_CLIENT_ID, EXAMPLE_REDIRECT), (CLOUD_AGENT_CLIENT_ID, REDIRECT)),
        ((EXAMPLE_CLIENT_ID, EXAMPLE_REDIRECT), (CLOUD_AGENT_CLIENT_ID, EXAMPLE_REDIRECT)),
    ],
)
def test_a_code_for_one_client_is_not_redeemed_by_another(
    client: TestClient, both_clients, issued_for, exchanged_by
) -> None:
    code = _request_code(client, client_id=issued_for[0], redirect_uri=issued_for[1]).json()["code"]

    stolen = _exchange(client, code, client_id=exchanged_by[0], redirect_uri=exchanged_by[1])

    assert stolen.status_code == 400
    assert stolen.json()["error"]["type"] == "invalid_grant"
    # And the attempt spent the code.
    assert (
        _exchange(client, code, client_id=issued_for[0], redirect_uri=issued_for[1]).status_code
        == 400
    )


def test_a_client_without_callbacks_gets_no_code_and_keeps_its_code(
    client: TestClient, configured, monkeypatch, extra_client
) -> None:
    """The research platform is offered nothing until its callbacks are configured."""
    refused = _request_code(client, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT)

    assert refused.status_code == 404
    assert refused.json()["error"]["type"] == "identity_not_configured"

    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)
    code = _request_code(client, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT).json()[
        "code"
    ]
    monkeypatch.delenv(ENV_EXAMPLE_REDIRECTS)
    unconfigured = _exchange(
        client, code, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT
    )
    assert unconfigured.status_code == 404
    # Our configuration's fault, not the caller's: the code is not burned.
    monkeypatch.setenv(ENV_EXAMPLE_REDIRECTS, EXAMPLE_REDIRECT)
    assert (
        _exchange(
            client, code, client_id=EXAMPLE_CLIENT_ID, redirect_uri=EXAMPLE_REDIRECT
        ).status_code
        == 200
    )


def test_only_a_sign_in_that_allowed_a_key_proves_it(client: TestClient, configured) -> None:
    def token(**overrides: Any) -> str:
        code = _request_code(client, **overrides).json()["code"]
        return _exchange(client, code).json()["access_token"]

    allowing = token(scope="api_key")
    allowed = partial(
        identity_tokens.account_allowing_keys, application="agents.staging.freeinference.org"
    )
    assert allowed(allowing, client_id=CLOUD_AGENT_CLIENT_ID) == "user_1"
    assert allowed(allowing, client_id="another") is None
    assert allowed(allowing[:-8] + "AAAAAAAA", client_id=CLOUD_AGENT_CLIENT_ID) is None
    assert allowed(token(), client_id=CLOUD_AGENT_CLIENT_ID) is None
    # Allowed to one application, not to another that shares its client.
    assert allowed(allowing, client_id=CLOUD_AGENT_CLIENT_ID, application="b.example.org") is None
    assert _request_code(client, scope="admin").status_code == 422


def test_an_application_is_found_by_its_callbacks_host(monkeypatch) -> None:
    monkeypatch.setenv(ENV_ALLOWED_REDIRECTS, f"{REDIRECT},http://localhost:3000/cb")
    for application in ("agents.staging.freeinference.org", "localhost", "localhost:3000"):
        assert identity_tokens.client_of(application) == CLOUD_AGENT_CLIENT_ID
    assert identity_tokens.client_of("staging.freeinference.org") is None
