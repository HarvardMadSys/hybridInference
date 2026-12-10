"""The OpenID Connect client, against a provider that lives in this process.

The provider is an ``httpx.MockTransport``: it serves a discovery document,
its keys, a token endpoint and UserInfo, and signs ID tokens with a real RSA
key, so every check in ``serving.auth.oidc`` runs on real signatures.

Where the client may connect is tested through its real transport and address
guard instead, over a network that stays in this process
(``tests.fixtures.stub_network``): the mock transport would bypass the guard.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ssl
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest

from serving.auth import oidc
from tests.fixtures.oidc_provider import (
    CLIENT_ID,
    ISSUER,
    OTHER_KEY,
    FakeOidcProvider as Provider,
    id_token_claims as _claims,
    sign_id_token as _sign,
)
from tests.fixtures.stub_network import StubNetwork

CLIENT_SECRET = "s3cret/with:odd chars"
REDIRECT_URI = "https://console.example.org/auth/sso/example-univ/callback"

SETTINGS = oidc.OidcSettings(issuer=ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET)


@pytest.fixture
def provider(monkeypatch) -> Provider:
    fake = Provider()
    oidc.clear_caches()
    monkeypatch.setattr(oidc, "_transport", httpx.MockTransport(fake.handler))
    yield fake
    oidc.clear_caches()


async def _begin(**kwargs: Any) -> tuple[dict[str, list[str]], dict[str, Any]]:
    url, state = await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1", **kwargs)
    return parse_qs(urlsplit(url).query), state


async def _nonce_and_state(**kwargs: Any) -> tuple[str, dict[str, Any]]:
    params, state = await _begin(**kwargs)
    return params["nonce"][0], state


async def _complete(state: dict[str, Any], settings: oidc.OidcSettings = SETTINGS):
    return await oidc.complete(
        settings, redirect_uri=REDIRECT_URI, code="code-1", protocol_state=state
    )


async def _refused(provider: Provider, **claim_overrides: Any) -> oidc.SsoProtocolError:
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(**{"nonce": nonce, **claim_overrides}))
    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)
    return excinfo.value


# -- the redirect ---------------------------------------------------------------


async def test_begin_sends_the_browser_to_the_authorization_endpoint(provider):
    url, state = await oidc.begin(
        SETTINGS, redirect_uri=REDIRECT_URI, state="state-1", login_hint="alice@example.edu"
    )

    assert url.startswith(f"{ISSUER}/authorize?")
    params = parse_qs(urlsplit(url).query)
    assert params["response_type"] == ["code"]
    assert params["client_id"] == [CLIENT_ID]
    assert params["redirect_uri"] == [REDIRECT_URI]
    assert params["scope"] == ["openid email profile"]
    assert params["state"] == ["state-1"]
    assert params["login_hint"] == ["alice@example.edu"]
    assert params["code_challenge_method"] == ["S256"]
    assert "prompt" not in params and "max_age" not in params

    # The stored state holds the verifier for the challenge and only a hash of the nonce.
    digest = hashlib.sha256(state["code_verifier"].encode()).digest()
    assert params["code_challenge"] == [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()]
    assert state["nonce_hash"] == oidc.hash_value(params["nonce"][0])
    assert params["nonce"][0] not in state.values()
    assert state["fresh_login"] is False


async def test_a_reauthentication_asks_the_provider_for_a_fresh_sign_in(provider):
    params, state = await _begin(fresh_login=True)

    assert params["prompt"] == ["login"]
    assert params["max_age"] == ["0"]
    assert state["fresh_login"] is True


async def test_each_redirect_has_its_own_nonce_and_verifier(provider):
    first_params, first = await _begin()
    second_params, second = await _begin()

    assert first_params["nonce"] != second_params["nonce"]
    assert first["code_verifier"] != second["code_verifier"]


async def test_an_endpoint_that_already_has_a_query_keeps_it(provider):
    provider.discovery_overrides["authorization_endpoint"] = f"{ISSUER}/authorize?tenant=main"

    url, _state = await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    params = parse_qs(urlsplit(url).query)
    assert params["tenant"] == ["main"]
    assert params["state"] == ["state-1"]


# -- a good answer ----------------------------------------------------------------


async def test_complete_returns_who_the_provider_says_signed_in(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))

    identity = await _complete(state)

    assert identity == oidc.ExternalIdentity(
        issuer=ISSUER,
        subject="subject-1",
        email="alice@example.edu",
        email_verified=True,
        name="Alice Example",
        authenticated_at=None,
    )


async def test_the_code_is_exchanged_with_the_verifier_and_basic_client_authentication(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))

    await _complete(state)

    token_request = next(r for r in provider.requests if r.url.path.endswith("/token"))
    form = parse_qs(token_request.content.decode())
    assert form == {
        "grant_type": ["authorization_code"],
        "code": ["code-1"],
        "redirect_uri": [REDIRECT_URI],
        "code_verifier": [state["code_verifier"]],
    }
    # Both parts are form-encoded before Basic encoding (RFC 6749 2.3.1).
    credentials = base64.b64decode(token_request.headers["authorization"].split()[1]).decode()
    assert credentials == "hybridinference:s3cret%2Fwith%3Aodd%20chars"


async def test_post_client_authentication_sends_the_secret_in_the_form(provider):
    settings = oidc.OidcSettings(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        client_auth_method="client_secret_post",
    )
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))

    await _complete(state, settings)

    token_request = next(r for r in provider.requests if r.url.path.endswith("/token"))
    form = parse_qs(token_request.content.decode())
    assert form["client_id"] == [CLIENT_ID]
    assert form["client_secret"] == [CLIENT_SECRET]
    assert "authorization" not in token_request.headers


async def test_an_email_the_provider_did_not_vouch_for_is_reported_as_such(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email_verified=None))
    assert (await _complete(state)).email_verified is None

    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email_verified="true"))
    assert (await _complete(state)).email_verified is True

    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email_verified=False))
    assert (await _complete(state)).email_verified is False


async def test_a_claim_the_provider_is_required_to_send_must_have_the_required_value(provider):
    # One issuer for every Google account: only hd says the account is the organization's.
    settings = oidc.OidcSettings(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        required_claims=(("hd", "example.edu"),),
    )

    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, hd="example.edu"))
    assert (await _complete(state, settings)).subject == "subject-1"

    for claims in ({}, {"hd": "elsewhere.org"}, {"hd": ["example.edu"]}):
        nonce, state = await _nonce_and_state()
        provider.id_token = _sign(_claims(nonce, **claims))
        with pytest.raises(oidc.SsoProtocolError) as excinfo:
            await _complete(state, settings)
        assert excinfo.value.code == "failed"
        assert "hd" in excinfo.value.reason


async def test_an_audience_list_is_accepted_when_this_client_is_the_authorized_party(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, aud=[CLIENT_ID, "another-api"], azp=CLIENT_ID))

    assert (await _complete(state)).subject == "subject-1"


async def test_a_token_without_a_key_id_uses_the_providers_only_key(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce), kid=None)

    assert (await _complete(state)).subject == "subject-1"


# -- UserInfo ---------------------------------------------------------------------


async def test_an_email_missing_from_the_id_token_is_read_from_userinfo(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None, email_verified=None, name=None))
    provider.userinfo = {
        "sub": "subject-1",
        "email": "alice@example.edu",
        "email_verified": True,
        "name": "Alice Example",
    }

    identity = await _complete(state)

    assert (identity.email, identity.email_verified, identity.name) == (
        "alice@example.edu",
        True,
        "Alice Example",
    )
    userinfo_request = next(r for r in provider.requests if r.url.path.endswith("/userinfo"))
    assert userinfo_request.headers["authorization"] == "Bearer at-1"


async def test_userinfo_is_not_asked_when_the_id_token_has_the_email(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))
    provider.userinfo = {"sub": "subject-1", "email": "other@example.edu"}

    identity = await _complete(state)

    assert identity.email == "alice@example.edu"
    assert provider.count("/userinfo") == 0


async def test_userinfo_for_another_subject_is_refused(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None))
    provider.userinfo = {"sub": "someone-else", "email": "alice@example.edu"}

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"


async def test_no_email_anywhere_is_an_identity_without_one(provider):
    provider.discovery_overrides["userinfo_endpoint"] = None
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None, email_verified=None))

    identity = await _complete(state)

    assert identity.email is None
    assert identity.email_verified is None
    assert provider.count("/userinfo") == 0


async def test_a_userinfo_endpoint_that_fails_leaves_the_identity_without_an_email(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None, email_verified=None))
    provider.userinfo = None  # the endpoint answers 404

    identity = await _complete(state)

    assert (identity.subject, identity.email) == ("subject-1", None)
    assert provider.count("/userinfo") == 1


# -- answers that are refused -------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"iss": "https://evil.example.com"}, id="another issuer"),
        pytest.param({"aud": "another-client"}, id="another audience"),
        pytest.param({"aud": [CLIENT_ID, "another-api"]}, id="audience list without azp"),
        pytest.param({"azp": "another-client"}, id="another authorized party"),
        pytest.param({"exp": int(time.time()) - 3600}, id="expired"),
        pytest.param({"iat": int(time.time()) + 3600}, id="issued in the future"),
        pytest.param({"nonce": "not-this-flow"}, id="another flow's nonce"),
        pytest.param({"nonce": None}, id="no nonce"),
        pytest.param({"sub": None}, id="no subject"),
        pytest.param({"sub": ""}, id="empty subject"),
    ],
)
async def test_an_id_token_that_does_not_validate_is_refused(provider, overrides):
    error = await _refused(provider, **overrides)

    assert error.code == "failed"


async def test_a_clock_a_minute_apart_is_tolerated(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, exp=int(time.time()) - 30))

    assert (await _complete(state)).subject == "subject-1"


async def test_an_unsigned_token_is_refused(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = jwt.encode(_claims(nonce), None, algorithm="none")

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"
    # Refused on the algorithm alone: the keys are never fetched for it.
    assert provider.count("/keys") == 0


async def test_a_token_signed_with_the_client_secret_is_refused(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = jwt.encode(_claims(nonce), "x" * 40, algorithm="HS256")

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"


async def test_a_token_signed_with_a_key_the_provider_does_not_publish_is_refused(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce), key=OTHER_KEY)

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"


async def test_a_malformed_token_is_refused(provider):
    _nonce, state = await _nonce_and_state()
    provider.id_token = "not-a-jwt"

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"


async def test_a_reauthentication_needs_the_provider_to_say_when_the_user_signed_in(provider):
    nonce, state = await _nonce_and_state(fresh_login=True)
    provider.id_token = _sign(_claims(nonce))
    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)
    assert excinfo.value.code == "failed"

    signed_in = int(time.time()) - 5
    nonce, state = await _nonce_and_state(fresh_login=True)
    provider.id_token = _sign(_claims(nonce, auth_time=signed_in))
    identity = await _complete(state)
    assert int(identity.authenticated_at.timestamp()) == signed_in


# -- keys -------------------------------------------------------------------------


async def test_the_providers_keys_and_configuration_are_fetched_once(provider):
    for _ in range(3):
        nonce, state = await _nonce_and_state()
        provider.id_token = _sign(_claims(nonce))
        await _complete(state)

    assert provider.count("/.well-known/openid-configuration") == 1
    assert provider.count("/keys") == 1


async def test_a_rotated_key_is_picked_up_by_refetching(provider, monkeypatch):
    monkeypatch.setattr(oidc, "_JWKS_REFETCH_INTERVAL_SECONDS", 0.0)
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))
    await _complete(state)

    provider.keys = {"key-2": OTHER_KEY}
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce), key=OTHER_KEY, kid="key-2")

    assert (await _complete(state)).subject == "subject-1"
    assert provider.count("/keys") == 2


async def test_unknown_key_ids_do_not_refetch_more_than_once_a_minute(provider):
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))
    await _complete(state)

    for _ in range(3):
        nonce, state = await _nonce_and_state()
        provider.id_token = _sign(_claims(nonce), key=OTHER_KEY, kid="forged")
        with pytest.raises(oidc.SsoProtocolError):
            await _complete(state)

    assert provider.count("/keys") == 1


async def test_one_providers_slow_keys_do_not_hold_up_anothers(provider, monkeypatch):
    answered = asyncio.Event()
    fetched: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.host)
        if request.url.host == "slow.example.edu":
            await answered.wait()
        return httpx.Response(200, json={"keys": []})

    monkeypatch.setattr(oidc, "_transport", httpx.MockTransport(handler))
    slow = [asyncio.create_task(oidc._keys("https://slow.example.edu/keys")) for _ in range(3)]
    await asyncio.sleep(0.01)

    # Another provider's keys are fetched while the slow one has not answered.
    assert await asyncio.wait_for(oidc._keys("https://quick.example.edu/keys"), 1) == []
    assert not any(task.done() for task in slow)

    answered.set()
    assert await asyncio.gather(*slow) == [[], [], []]
    # The sign-ins that waited for the slow provider fetched its keys once.
    assert sorted(fetched) == ["quick.example.edu", "slow.example.edu"]


async def test_cached_keys_are_read_while_the_same_providers_keys_are_refetched(
    provider, monkeypatch
):
    monkeypatch.setattr(oidc, "_JWKS_REFETCH_INTERVAL_SECONDS", 0.0)
    answered = asyncio.Event()
    answered.set()

    async def handler(request: httpx.Request) -> httpx.Response:
        await answered.wait()
        return httpx.Response(200, json={"keys": []})

    monkeypatch.setattr(oidc, "_transport", httpx.MockTransport(handler))
    address = "https://idp.example.edu/keys"
    await oidc._keys(address)

    answered.clear()
    refetch = asyncio.create_task(oidc._keys(address, refetch=True))
    await asyncio.sleep(0.01)

    assert await asyncio.wait_for(oidc._keys(address), 1) == []
    assert not refetch.done()
    answered.set()
    await refetch


# -- the provider itself ------------------------------------------------------------


async def test_an_unreachable_provider_is_unavailable(provider):
    provider.unreachable = True

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"


async def test_a_discovery_document_for_another_issuer_is_not_trusted(provider):
    provider.issuer = "https://idp.example.edu/realms/other"

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"


@pytest.mark.parametrize("endpoint", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
async def test_an_endpoint_that_is_not_https_makes_the_provider_unusable(provider, endpoint):
    provider.discovery_overrides[endpoint] = "http://idp.example.edu/insecure"

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"


async def test_an_issuer_that_is_not_https_is_never_contacted(provider):
    settings = oidc.OidcSettings(
        issuer="http://idp.example.edu", client_id=CLIENT_ID, client_secret=CLIENT_SECRET
    )

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(settings, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"
    assert provider.requests == []


# urlsplit accepts this URL and httpx refuses it: a leading zero is no IPv4 address.
UNPARSABLE = "https://0177.0.0.1/endpoint"


async def test_an_issuer_the_http_client_cannot_parse_is_unavailable(provider):
    settings = oidc.OidcSettings(
        issuer=UNPARSABLE, client_id=CLIENT_ID, client_secret=CLIENT_SECRET
    )

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(settings, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"
    assert provider.requests == []


@pytest.mark.parametrize("endpoint", ["token_endpoint", "jwks_uri"])
async def test_an_endpoint_the_http_client_cannot_parse_makes_the_sign_in_unavailable(
    provider, endpoint
):
    provider.discovery_overrides[endpoint] = UNPARSABLE
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce))

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "unavailable"
    assert "InvalidURL" in excinfo.value.reason


async def test_a_userinfo_endpoint_the_http_client_cannot_parse_is_skipped(provider):
    provider.discovery_overrides["userinfo_endpoint"] = UNPARSABLE
    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None, email_verified=None))

    identity = await _complete(state)

    assert (identity.subject, identity.email) == ("subject-1", None)


@pytest.mark.parametrize(
    ("url", "secure"),
    [
        ("https://idp.example.edu/x", True),
        ("http://localhost:8080/realms/dev", True),
        ("http://127.0.0.1:8080/x", True),
        ("http://idp.example.edu/x", False),
        ("ftp://idp.example.edu/x", False),
        ("https:///no-host", False),
        ("not a url", False),
    ],
)
def test_only_https_and_local_http_count_as_secure(url, secure):
    assert oidc.is_secure_url(url) is secure


async def test_a_refused_code_is_a_failed_sign_in(provider):
    _nonce, state = await _nonce_and_state()
    provider.token_status = 400
    provider.token_response = {"error": "invalid_grant"}

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"
    assert "invalid_grant" not in excinfo.value.reason


async def test_a_token_response_without_an_id_token_is_refused(provider):
    _nonce, state = await _nonce_and_state()
    provider.token_response = {"access_token": "at-1", "token_type": "Bearer"}

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "failed"


async def test_a_redirect_from_the_token_endpoint_is_not_followed(provider):
    _nonce, state = await _nonce_and_state()
    provider.token_status = 307
    provider.token_response = {}

    with pytest.raises(oidc.SsoProtocolError):
        await _complete(state)

    assert provider.count("/token") == 1


async def test_reasons_never_carry_the_code_the_secret_or_a_token(provider):
    error = await _refused(provider, aud="another-client")

    for secret in ("code-1", CLIENT_SECRET, provider.id_token):
        assert secret not in error.reason
        assert secret not in str(error)


# -- where the gateway connects ------------------------------------------------------
#
# Through the client's real transport and address guard, over a network in this
# process. Every address a test names is served, so a request that the guard
# did not stop would be answered, and the test would see it.

PUBLIC = "93.184.216.34"
PRIVATE = "10.0.0.4"
LOCAL_ISSUER = "http://localhost:8081/realms/dev"
SWITCH = "ADMIN_UPSTREAM_ALLOW_PRIVATE_NETWORKS"


@pytest.fixture
def network(monkeypatch) -> StubNetwork:
    stub = StubNetwork()
    stub.install(monkeypatch)
    monkeypatch.delenv(SWITCH, raising=False)
    oidc.clear_caches()
    monkeypatch.setattr(oidc, "_transport", None)
    yield stub
    oidc.clear_caches()


def _at(network: StubNetwork, address: str, provider: Provider | None = None) -> Provider:
    """A provider at *address*, the one idp.example.edu (the issuer's host) resolves to."""
    provider = provider or Provider()
    network.name("idp.example.edu", address)
    network.serve(address, 443, provider.handler)
    return provider


def _elsewhere(network: StubNetwork, address: str, name: str = "intranet.example.edu") -> Provider:
    """Something at *address*, which *name* resolves to, that answers as a provider would."""
    other = Provider()
    network.name(name, address)
    network.serve(address, 443, other.handler)
    return other


async def _sign_in(
    provider: Provider, settings: oidc.OidcSettings = SETTINGS, **claims: Any
) -> oidc.ExternalIdentity:
    url, state = await oidc.begin(settings, redirect_uri=REDIRECT_URI, state="state-1")
    nonce = parse_qs(urlsplit(url).query)["nonce"][0]
    provider.id_token = _sign(_claims(nonce, **{"iss": settings.issuer, **claims}))
    return await _complete(state, settings)


async def test_a_sign_in_reaches_the_issuer_through_the_guard(network):
    provider = _at(network, PUBLIC)
    provider.userinfo = {"sub": "subject-1", "email": "alice@example.edu"}

    identity = await _sign_in(provider, email=None)

    assert identity.email == "alice@example.edu"
    # Discovery, the token, the keys and UserInfo, each on a connection of its own.
    assert network.connections == [(PUBLIC, 443)] * 4
    # TLS is checked against the issuer's name, not the address connected to.
    assert set(network.tls_names) == {"idp.example.edu"}
    assert [(tls.verify_mode, tls.check_hostname) for tls in network.tls_contexts] == [
        (ssl.CERT_REQUIRED, True)
    ] * 4


@pytest.mark.parametrize("endpoint", ["token_endpoint", "jwks_uri"])
@pytest.mark.parametrize(
    ("url", "address"),
    [
        pytest.param("https://intranet.example.edu/x", "127.0.0.1", id="name-to-loopback"),
        pytest.param("https://intranet.example.edu/x", "10.0.0.5", id="name-to-private"),
        pytest.param("https://intranet.example.edu/x", "fd00::5", id="name-to-ipv6-private"),
        pytest.param("https://intranet.example.edu/x", "fec0::5", id="name-to-ipv6-site-local"),
        pytest.param("https://intranet.example.edu/x", "::ffff:127.0.0.1", id="ipv4-mapped"),
        pytest.param("https://10.0.0.5/x", "10.0.0.5", id="private-literal"),
        pytest.param("https://[::1]:8443/x", "::1", id="loopback-literal"),
    ],
)
async def test_a_public_issuer_cannot_send_the_gateway_into_its_own_network(
    network, endpoint, url, address
):
    provider = _at(network, PUBLIC)
    internal = _elsewhere(network, address)
    network.serve(address, 8443, internal.handler)
    provider.discovery_overrides[endpoint] = url

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _sign_in(provider)

    assert excinfo.value.code == "unavailable"
    assert "the issuer is on a public one" in excinfo.value.reason
    assert internal.requests == []
    assert all(connected == (PUBLIC, 443) for connected in network.connections)
    for secret in ("code-1", CLIENT_SECRET, provider.id_token):
        assert secret not in excinfo.value.reason


async def test_a_public_issuers_userinfo_inside_the_gateways_network_is_not_asked(network):
    provider = _at(network, PUBLIC)
    internal = _elsewhere(network, "10.0.0.5")
    internal.userinfo = {"sub": "subject-1", "email": "alice@example.edu"}
    provider.discovery_overrides["userinfo_endpoint"] = "https://intranet.example.edu/userinfo"

    identity = await _sign_in(provider, email=None, email_verified=None)

    assert (identity.subject, identity.email) == ("subject-1", None)
    assert internal.requests == []


async def test_an_issuer_that_answered_from_a_public_address_stays_public(network):
    provider = _at(network, PUBLIC)
    url, state = await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")
    provider.id_token = _sign(_claims(parse_qs(urlsplit(url).query)["nonce"][0]))

    # Its name now resolves into the gateway's network (DNS rebinding).
    _at(network, PRIVATE, provider)
    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "unavailable"
    assert (PRIVATE, 443) not in network.connections


async def test_a_private_issuers_endpoints_may_be_on_its_own_network(network):
    # An identity provider on the organization's own network, as an on-prem one is.
    provider = _at(network, PRIVATE)
    _elsewhere(network, "10.0.0.5", "keys.example.edu")
    network.serve("10.0.0.5", 443, provider.handler)
    provider.discovery_overrides["jwks_uri"] = "https://keys.example.edu/realms/main/keys"

    identity = await _sign_in(provider)

    assert identity.subject == "subject-1"
    assert ("10.0.0.5", 443) in network.connections


@pytest.mark.parametrize("endpoint", ["token_endpoint", "jwks_uri"])
@pytest.mark.parametrize(
    ("url", "address"),
    [
        pytest.param("https://169.254.169.254/latest/meta-data/", "169.254.169.254", id="ipv4"),
        pytest.param("https://[::ffff:169.254.169.254]/x", "::ffff:169.254.169.254", id="mapped"),
        pytest.param("https://[64:ff9b::a9fe:a9fe]/x", "64:ff9b::a9fe:a9fe", id="nat64"),
        pytest.param("https://[fd00:ec2::254]/x", "fd00:ec2::254", id="aws-ipv6"),
        pytest.param("https://169.254.170.2/x", "169.254.170.2", id="ecs-credentials"),
        pytest.param("https://intranet.example.edu/x", "169.254.169.254", id="name"),
    ],
)
async def test_a_cloud_metadata_address_is_refused_even_to_a_private_issuer(
    network, endpoint, url, address
):
    provider = _at(network, PRIVATE)
    metadata = _elsewhere(network, address)
    provider.discovery_overrides[endpoint] = url

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _sign_in(provider)

    assert excinfo.value.code == "unavailable"
    assert "cloud metadata address" in excinfo.value.reason
    assert metadata.requests == []


async def test_an_issuer_on_a_metadata_address_is_never_reached(network):
    provider = _at(network, "169.254.169.254")

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"
    assert provider.requests == []


async def test_a_local_issuer_over_plain_http_signs_in_with_its_own_endpoints(network):
    # The local Keycloak the single sign-on docs describe, at the default switch.
    provider = Provider(issuer=LOCAL_ISSUER)
    provider.userinfo = {"sub": "subject-1", "email": "alice@example.edu"}
    network.name("localhost", "127.0.0.1")
    network.serve("127.0.0.1", 8081, provider.handler)
    settings = oidc.OidcSettings(
        issuer=LOCAL_ISSUER, client_id=CLIENT_ID, client_secret=CLIENT_SECRET
    )

    identity = await _sign_in(provider, settings, email=None)

    assert identity.email == "alice@example.edu"
    assert network.connections == [("127.0.0.1", 8081)] * 4
    assert network.tls_names == []


@pytest.mark.parametrize(
    ("issuer", "address", "port"),
    [(ISSUER, PRIVATE, 443), (ISSUER, "127.0.0.1", 443), (LOCAL_ISSUER, "127.0.0.1", 8081)],
)
async def test_with_private_networks_switched_off_no_private_issuer_is_reached(
    network, monkeypatch, issuer, address, port
):
    monkeypatch.setenv(SWITCH, "0")
    provider = Provider(issuer=issuer)
    network.name("idp.example.edu", address)
    network.name("localhost", address)
    network.serve(address, port, provider.handler)
    settings = oidc.OidcSettings(issuer=issuer, client_id=CLIENT_ID, client_secret=CLIENT_SECRET)

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(settings, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"
    assert SWITCH in excinfo.value.reason
    assert provider.requests == []


async def test_switching_private_networks_off_applies_to_the_next_request(network, monkeypatch):
    provider = _at(network, PRIVATE)
    url, state = await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")
    provider.id_token = _sign(_claims(parse_qs(urlsplit(url).query)["nonce"][0]))

    # The discovery document stays cached; the switch is read for every connection.
    monkeypatch.setenv(SWITCH, "0")
    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await _complete(state)

    assert excinfo.value.code == "unavailable"
    assert provider.count("/token") == 0


async def test_a_proxy_from_the_environment_is_not_used(network, monkeypatch):
    provider = _at(network, PUBLIC)
    proxy = _elsewhere(network, "10.9.9.9", "proxy.example.edu")
    network.serve("10.9.9.9", 3128, proxy.handler)
    for variable in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(variable, "http://proxy.example.edu:3128")

    assert (await _sign_in(provider)).subject == "subject-1"
    assert proxy.requests == []
    assert network.connections == [(PUBLIC, 443)] * 3


@pytest.mark.parametrize("endpoint", ["token_endpoint", "jwks_uri"])
@pytest.mark.parametrize(
    "url", ["http://localhost:8080/x", "http://127.0.0.1:8080/x", "http://[::1]:8080/x"]
)
async def test_an_https_issuer_cannot_name_a_plain_http_endpoint_on_this_machine(
    provider, endpoint, url
):
    provider.discovery_overrides[endpoint] = url

    with pytest.raises(oidc.SsoProtocolError) as excinfo:
        await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert excinfo.value.code == "unavailable"
    assert endpoint in excinfo.value.reason


async def test_a_plain_http_userinfo_endpoint_of_an_https_issuer_is_not_asked(provider):
    provider.discovery_overrides["userinfo_endpoint"] = "http://localhost:8080/userinfo"
    provider.userinfo = {"sub": "subject-1", "email": "alice@example.edu"}

    nonce, state = await _nonce_and_state()
    provider.id_token = _sign(_claims(nonce, email=None, email_verified=None))
    identity = await _complete(state)

    assert identity.email is None
    assert provider.count("/userinfo") == 0


async def test_the_authorization_endpoint_is_only_a_redirect_and_may_be_local(provider):
    # The browser is sent there; the gateway never calls it.
    provider.discovery_overrides["authorization_endpoint"] = "http://localhost:8080/authorize"

    url, _state = await oidc.begin(SETTINGS, redirect_uri=REDIRECT_URI, state="state-1")

    assert url.startswith("http://localhost:8080/authorize?")
