"""Text PostgreSQL cannot store is the request's fault: a 400 that says so, never a 500.

PostgreSQL refuses a NUL character (U+0000) in text, and a ``\\u0000`` escape in
a ``jsonb`` value. asyncpg raises ``CharacterNotInRepertoireError`` for the
first and ``UntranslatableCharacterError`` for the second, from whichever route
passed the text on. Either must reach the client as a 400 shaped like any other
HTTP error on its path, with neither the text nor the error's own message in
the body or the log.
"""

from __future__ import annotations

import logging

import pytest
from asyncpg.exceptions import CharacterNotInRepertoireError, UntranslatableCharacterError
from fastapi.testclient import TestClient

from serving.servers.app import create_app
from serving.servers.middleware.exception_handler import UNSTORABLE_TEXT_DETAIL

#: What a request sent, quoted in the error the way a database message can.
SENT = "Mallory\x00 sk-secret-value"

ERRORS = {
    "nul in text": CharacterNotInRepertoireError(
        f'invalid byte sequence for encoding "UTF8": 0x00 in {SENT!r}'
    ),
    "nul escape in jsonb": UntranslatableCharacterError(
        f"unsupported Unicode escape sequence in {SENT!r}"
    ),
}


@pytest.fixture
def client() -> TestClient:
    app = create_app()

    async def store(kind: str) -> dict:
        raise ERRORS[kind]

    app.add_api_route("/v1/__unstorable_probe/{kind}", store, methods=["POST"])
    app.add_api_route("/anthropic/v1/__unstorable_probe/{kind}", store, methods=["POST"])
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("kind", ERRORS)
def test_the_openai_surface_answers_400_saying_why(client, kind):
    resp = client.post(f"/v1/__unstorable_probe/{kind}")

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["message"] == UNSTORABLE_TEXT_DETAIL
    assert body["error"]["code"] == 400
    assert "sk-secret-value" not in resp.text
    assert "UTF8" not in resp.text and "escape sequence" not in resp.text


@pytest.mark.parametrize("kind", ERRORS)
def test_the_anthropic_surface_gets_its_own_envelope(client, kind):
    resp = client.post(f"/anthropic/v1/__unstorable_probe/{kind}")

    assert resp.status_code == 400
    body = resp.json()
    assert body["type"] == "error"
    assert body["error"] == {"type": "invalid_request_error", "message": UNSTORABLE_TEXT_DETAIL}


@pytest.mark.parametrize("kind", ERRORS)
def test_the_log_names_the_error_and_not_the_text(client, kind, caplog):
    with caplog.at_level(logging.WARNING):
        client.post(f"/v1/__unstorable_probe/{kind}")

    (record,) = [r for r in caplog.records if r.msg == "unstorable_text"]
    assert record.status_code == 400
    assert record.path == f"/v1/__unstorable_probe/{kind}"
    assert type(ERRORS[kind]).__name__ in record.detail
    for logged in caplog.records:
        assert "sk-secret-value" not in logged.getMessage()
        assert "sk-secret-value" not in str(vars(logged))
