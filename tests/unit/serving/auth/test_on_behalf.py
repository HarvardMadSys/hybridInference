"""The assertion the gateway signs for a request it makes on a user's behalf."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest

from serving.auth import on_behalf
from serving.config.settings import get_settings
from tests.fixtures.on_behalf import forged_assertion, with_claims

NOW = 1_800_000_000.0
CHAT = on_behalf.ROUTES["/v1/chat/completions"]
EMBEDDINGS = on_behalf.ROUTES["/v1/embeddings"]


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("API_KEY_SECRET", "test-secret")


def _minted(now: float = NOW, model: str = "docs-chat") -> str:
    return on_behalf.mint_assertion("u1", CHAT, model, now=now)


def _model(assertion, *, user_id="u1", route=CHAT, now=NOW + 1) -> str | None:
    return on_behalf.asserted_model(assertion, user_id=user_id, route=route, now=now)


def test_an_assertion_names_the_model_it_was_made_for():
    assert _model(_minted()) == "docs-chat"
    assert _model(_minted(model="bge-m3")) == "bge-m3"


@pytest.mark.parametrize(
    "other",
    [
        pytest.param({"user_id": "u2"}, id="user"),
        pytest.param({"route": EMBEDDINGS}, id="route"),
    ],
)
def test_an_assertion_holds_for_no_other_user_or_route(other):
    assert _model(_minted(), **other) is None


def test_an_assertion_lasts_a_minute():
    assertion = _minted()
    assert _model(assertion, now=NOW + on_behalf.ASSERTION_TTL_S) == "docs-chat"
    assert _model(assertion, now=NOW + on_behalf.ASSERTION_TTL_S + 1) is None


def test_an_assertion_that_expires_too_late_is_refused():
    """A clock half a minute ahead is allowed for; an assertion made to last is not."""
    assert _model(_minted(now=NOW + 30)) == "docs-chat"
    assert _model(_minted(now=NOW + 3600)) is None


def test_another_secret_made_another_assertion(monkeypatch):
    assertion = _minted()
    monkeypatch.setenv("API_KEY_SECRET", "another-secret")
    get_settings.cache_clear()

    assert _model(assertion) is None


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"m": "admin-only-model"}, id="model"),
        pytest.param({"u": "u2"}, id="user"),
        pytest.param({"r": EMBEDDINGS}, id="route"),
        pytest.param({"e": int(NOW) + 30}, id="expiry"),
    ],
)
def test_the_signature_covers_every_claim(changes):
    """Claims changed under the gateway's own signature hold for nothing."""
    tampered = with_claims(_minted(), **changes)

    assert _model(tampered, user_id=changes.get("u", "u1"), route=changes.get("r", CHAT)) is None


def test_an_assertion_signed_with_another_key_is_refused():
    assert _model(forged_assertion("u1")) is None


@pytest.mark.parametrize(
    "assertion",
    [
        None,
        "",
        ".",
        "not-an-assertion",
        "a.b.c",
        "é.é",
        "e30.",
        f"{int(NOW) + 30}.{'0' * 64}",
        "9" * 5000 + ".00",
        1_800_000_030,
        b"1800000030.00",
    ],
)
def test_anything_else_is_refused_without_raising(assertion):
    assert _model(assertion) is None


def _signed(claims: bytes) -> str:
    """*claims*, whatever they are, under the gateway's own signature."""
    signature = hmac.new(on_behalf._signing_key(), claims, hashlib.sha256).digest()
    encode = base64.urlsafe_b64encode
    return f"{encode(claims).decode().rstrip('=')}.{encode(signature).decode().rstrip('=')}"


_CLAIMS = {"e": int(NOW) + 30, "m": "docs-chat", "r": CHAT, "u": "u1"}


@pytest.mark.parametrize(
    "claims",
    [
        pytest.param({**_CLAIMS, "e": True}, id="expiry-a-bool"),
        pytest.param({**_CLAIMS, "e": NOW + 30}, id="expiry-a-float"),
        pytest.param({**_CLAIMS, "e": str(int(NOW) + 30)}, id="expiry-a-string"),
        pytest.param({**_CLAIMS, "m": ["docs-chat"]}, id="model-a-list"),
        pytest.param({**_CLAIMS, "m": None}, id="no-model"),
        pytest.param([_CLAIMS], id="not-an-object"),
    ],
)
def test_claims_of_another_shape_name_nothing(claims):
    """Even under the gateway's own signature, claims it would never make are not taken."""
    assert _model(_signed(json.dumps(_CLAIMS).encode())) == "docs-chat"
    assert _model(_signed(json.dumps(claims).encode())) is None
    assert _model(_signed(b"\xff not json")) is None


def test_without_a_secret_nothing_is_asserted(monkeypatch):
    assertion = _minted()
    monkeypatch.setenv("API_KEY_SECRET", "")
    get_settings.cache_clear()

    with pytest.raises(ValueError, match="API_KEY_SECRET"):
        on_behalf.mint_assertion("u1", CHAT, "docs-chat")
    assert _model(assertion) is None


@pytest.mark.parametrize(
    ("role", "ceiling", "capped"),
    [
        ("admin", "admin", "internal"),
        ("admin", "internal", "internal"),
        ("admin", "free", "free"),
        ("internal", "pro", "pro"),
        ("pro", "internal", "pro"),
        ("free", "admin", "free"),
        (None, "internal", "free"),
        ("superuser", "internal", "free"),
        ("pro", None, "free"),
    ],
)
def test_the_role_is_capped_at_the_keys_account_and_below_admin(role, ceiling, capped):
    assert on_behalf.capped_role(role, ceiling) == capped


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("POST", "/v1/chat/completions", CHAT),
        ("POST", "/v1/chat/completions/", CHAT),
        ("POST", "/v1/embeddings", EMBEDDINGS),
        ("GET", "/v1/chat/completions", None),
        ("DELETE", "/v1/embeddings", None),
        ("POST", "/v1/messages", None),
        ("POST", "/v1/responses", None),
        ("POST", "/v1/completions", None),
        ("POST", "/v1/rag/mcp", None),
        ("POST", "/chat/completions", None),
    ],
)
def test_only_the_docs_assistants_routes_are_named(method, path, name):
    assert on_behalf.route_name(method, path) == name


def test_the_acting_key_is_carried_only_when_there_is_one():
    marker = {on_behalf.ON_BEHALF_KEY_ID: 7}

    assert on_behalf.acting_key({**marker, "role": "pro"}) == marker
    assert on_behalf.acting_key({"role": "pro"}) == {}
    assert on_behalf.acting_key(None) == {}
