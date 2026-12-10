"""Response redaction across all five error envelopes.

Option A: internal detail is removed from the **response**; the HTTP status is
whatever it was before. A client that backs off on 429 and retries on 503 sees
exactly the same status sequence as it did yesterday -- that is the invariant
the first test class pins, because it is the one a redaction patch is most
likely to break by collapsing everything to 500.

This gateway has five error envelopes, not one, and they do not share a builder:

  0. ``middleware/error.py::http_exc_handler`` -- shadowed, never invoked. Pinned
     here so "we fixed the handler" can never again mean "we fixed the dead one".
  1. the Anthropic envelope built inline in
     ``anthropic_messages.anthropic_aware_http_exception_handler``.
  2. the OpenRouter envelope the same handler builds for every other path.
  3. the dict-detail short-circuit in that handler, which returns a caller-built
     body nearly verbatim.
  4. the domain-exception envelope in ``middleware/exception_handler.py``.
  5. FastAPI's ``RequestValidationError`` 422, now overridden.
"""

from __future__ import annotations

import ast
import logging
import pathlib
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from serving import quota
from serving.exceptions import (
    AccountSuspendedError,
    QuotaExceededError,
    UserAlreadyExistsError,
    UserNotFoundError,
    scrub_error_for_user,
)
from serving.servers.middleware.error import install_error_handlers
from serving.servers.middleware.exception_handler import install_exception_handlers
from serving.servers.middleware.request_id import RequestIdMiddleware
from serving.servers.routers import anthropic_messages
from serving.utils.identity_keys import ENV_PRIVATE_KEY
from serving.utils.logging import _STRUCTURED_LOG_KEYS, JsonFormatter, PlainFormatter

# A string with one of each thing the policy calls internal: a file path, a key
# path, a parse error, a provider name, and an internal identifier. If any
# fragment of it reaches a response body, the redaction failed.
SECRET_DETAIL = (
    "IDENTITY_JWT_PRIVATE_KEY at /etc/hybridinference/keys/identity.pem: "
    "PEM parse failed (anthropic upstream pool key kid=abc123)"
)
SECRET_FRAGMENTS = ("/etc/", "identity.pem", "PEM parse", "kid=abc123", "IDENTITY_JWT_PRIVATE_KEY")

# Developer-authored request-contract messages. These are the whole answer for a
# client that sent a bad request, and redaction must leave them alone.
CONTRACT_MESSAGE = "Missing required field: model"

# A body that is wrong in two different ways at once: a nested object where a
# string belongs (carrying something secret-shaped) and a non-integer. Two
# errors means two ``loc`` paths, which is what a client needs, and two
# ``input`` values, which is what it must never get back.
BAD_VALIDATION_BODY = {"model": {"nested": "sk-secret-value"}, "max_tokens": "not-an-int"}


def assert_no_secret(payload: str) -> None:
    """Assert no fragment of the internal detail survived into a response."""
    for fragment in SECRET_FRAGMENTS:
        assert fragment not in payload, f"leaked {fragment!r} in: {payload}"


class Body(BaseModel):
    """Body model for the RequestValidationError probe."""

    model: str
    max_tokens: int


class NamedBody(BaseModel):
    """A length-checked string: pydantic refuses a lone surrogate in it (``string_unicode``)."""

    name: str = Field(max_length=50)


class ListBody(BaseModel):
    """An unbounded list, as ``UpdateUserRequest.disabled_models`` is, and a map of the caller's keys."""

    names: list[str] = []
    counts: dict[str, int] = {}


#: A JSON body whose string holds a ``\ud800`` escape, which decodes to a lone
#: surrogate: half of a UTF-16 pair, which UTF-8 cannot encode.
LONE_SURROGATE_BODY = b'{"name": "Al\\ud800ice"}'


def _wire_like_create_app(app: FastAPI) -> None:
    """Install exception handlers exactly as ``serving.servers.app.create_app`` does.

    Order matters and is the point of envelope 0: ``install_error_handlers``
    registers an HTTPException handler, and the two registrations after it
    replace that entry (Starlette's ``add_exception_handler`` is a dict
    assignment). A test app that installs only the first one exercises a handler
    production never reaches.
    """
    install_error_handlers(app)
    install_exception_handlers(app)
    app.add_exception_handler(
        StarletteHTTPException, anthropic_messages.anthropic_aware_http_exception_handler
    )
    app.add_exception_handler(
        HTTPException, anthropic_messages.anthropic_aware_http_exception_handler
    )
    app.add_exception_handler(
        RequestValidationError, anthropic_messages.anthropic_aware_validation_exception_handler
    )


@pytest.fixture
def client() -> TestClient:
    """A probe app wired like production, with one route per leak shape.

    Routes are mounted twice, under ``/v1/messages/...`` and under ``/probe/...``,
    because the handler picks its envelope by path prefix: the first set lands in
    envelope 1 (Anthropic) and the second in envelope 2 (OpenRouter).
    """
    app = FastAPI()

    def add(path: str, endpoint, **kwargs) -> None:
        app.add_api_route(f"/v1/messages/probe{path}", endpoint, **kwargs)
        app.add_api_route(f"/probe{path}", endpoint, **kwargs)

    def contract() -> None:
        raise HTTPException(400, CONTRACT_MESSAGE)

    def object_detail() -> None:
        # A non-string detail: an exception object dropped into the message
        # slot. str() of it is internal by construction.
        raise HTTPException(503, detail=RuntimeError(SECRET_DETAIL))  # type: ignore[arg-type]

    def redacted_at_raise_site() -> None:
        # What a production raise site does with exception-derived text: redact
        # where it enters the response, keeping the status and the request id.
        raise HTTPException(429, scrub_error_for_user(RuntimeError(SECRET_DETAIL), "req-abc", 429))

    def dict_detail() -> None:
        raise HTTPException(
            500,
            detail={"error": {"type": "identity_key_misconfigured", "message": SECRET_DETAIL}},
        )

    def dict_detail_object_inner() -> None:
        raise HTTPException(502, detail={"error": {"internal": SECRET_DETAIL}})

    def quota_dict_detail() -> None:
        body, headers = quota.exceeded_payload(quota_usd=10.0, spent_usd=10.0)
        raise HTTPException(429, detail=body, headers=headers)

    def status_probe(code: int) -> None:
        raise HTTPException(code, CONTRACT_MESSAGE)

    def validate(body: Body) -> dict:
        return {"ok": True}

    def validate_name(body: NamedBody) -> dict:
        return {"ok": True}

    def hand_raised_validation() -> None:
        # A validation error raised by hand, with a field path that holds a
        # key the caller chose as it was sent. Pydantic replaces a lone
        # surrogate in its own paths; nothing makes a hand-raised one do so.
        raise RequestValidationError(
            [
                {
                    "type": "extra_forbidden",
                    "loc": ("body", "k\ud800"),
                    "msg": "Extra inputs are not permitted",
                    "input": "v\ud800",
                }
            ]
        )

    def domain_user_not_found() -> None:
        raise UserNotFoundError("usr_01H8INTERNALID")

    def domain_user_exists() -> None:
        raise UserAlreadyExistsError("victim@example.test")

    def domain_quota() -> None:
        raise QuotaExceededError(quota=10.0, spent=10.5)

    def domain_suspended() -> None:
        raise AccountSuspendedError("suspended", "Contact billing to restore access.")

    add("/contract", contract)
    add("/object", object_detail)
    add("/redacted", redacted_at_raise_site)
    add("/dict", dict_detail)
    add("/dict-object-inner", dict_detail_object_inner)
    add("/quota", quota_dict_detail)
    add("/status/{code}", status_probe)
    add("/validate", validate, methods=["POST"])
    add("/validate-name", validate_name, methods=["POST"])
    add("/hand-raised-validation", hand_raised_validation, methods=["POST"])
    add("/domain/user-not-found", domain_user_not_found)
    add("/domain/user-exists", domain_user_exists)
    add("/domain/quota", domain_quota)
    add("/domain/suspended", domain_suspended)

    # A third surface, mounted only for the validation probe: the 422 policy is
    # the same on /admin as it is on the public routers, and the way to show
    # that is to drive an admin path rather than to assert it in prose.
    app.add_api_route("/admin/probe/validate", validate, methods=["POST"])
    app.add_api_route("/custom/admin/probe/validate/", validate, methods=["POST"])

    app.add_middleware(RequestIdMiddleware)
    _wire_like_create_app(app)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def identity_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The real ``/v1/identity`` router with a deliberately broken signing key.

    Module scope rather than a method fixture because two classes need it: the
    envelope-3 tests, which assert the operator's configuration fault is not in
    the response, and the formatter tests, which assert it *is* in the log.
    """
    from serving.servers.routers import identity
    from serving.utils import identity_keys

    monkeypatch.setattr(identity_keys, "_PRIVATE_CACHE", {}, raising=False)
    monkeypatch.setenv(ENV_PRIVATE_KEY, "definitely not a key")
    app = FastAPI()
    app.include_router(identity.router)
    app.add_middleware(RequestIdMiddleware)
    _wire_like_create_app(app)
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# (a) Status codes are unchanged
# ---------------------------------------------------------------------------


class TestStatusCodesSurvive:
    """429 stays 429, 503 stays 503, 400 stays 400 -- nothing collapses to 500.

    Clients here back off on the status. One of them already ignores
    Retry-After, so a 429 rewritten as a 500 would turn a paced client into an
    immediate-retry client against a gateway that is already refusing it.
    """

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504])
    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe"])
    def test_status_passes_through_both_envelopes(
        self, client: TestClient, prefix: str, code: int
    ) -> None:
        assert client.get(f"{prefix}/status/{code}").status_code == code

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe"])
    def test_redaction_does_not_move_a_status(self, client: TestClient, prefix: str) -> None:
        assert client.get(f"{prefix}/object").status_code == 503
        assert client.get(f"{prefix}/redacted").status_code == 429
        assert client.get(f"{prefix}/dict").status_code == 500

    def test_validation_error_keeps_422(self, client: TestClient) -> None:
        # FastAPI's default answers 422; the override must not "improve" it to
        # 400, which would change a documented contract for every client.
        assert client.post("/probe/validate", json={"model": 1.5}).status_code == 422
        assert client.post("/v1/messages/probe/validate", json={"model": 1.5}).status_code == 422

    def test_domain_envelope_statuses(self, client: TestClient) -> None:
        assert client.get("/probe/domain/user-not-found").status_code == 404
        assert client.get("/probe/domain/user-exists").status_code == 409
        assert client.get("/probe/domain/quota").status_code == 429
        assert client.get("/probe/domain/suspended").status_code == 403


# ---------------------------------------------------------------------------
# (0) The obvious patch point is dead code
# ---------------------------------------------------------------------------


def test_the_live_http_handler_is_the_anthropic_one() -> None:
    """``install_error_handlers``' own handler never runs on the real app.

    ``create_app`` re-registers the Anthropic-aware handler for both the
    Starlette and FastAPI exception classes after calling it, and Starlette's
    registry is a plain dict. If this assertion ever flips, the redaction in the
    Anthropic-aware handler stops being the one that matters and every other
    test in this file is testing a path production does not take.
    """
    import os

    os.environ.setdefault("DB_ENABLED", "false")
    from serving.servers.app import create_app

    app = create_app()
    for exc_class in (StarletteHTTPException, HTTPException):
        assert (
            app.exception_handlers[exc_class]
            is anthropic_messages.anthropic_aware_http_exception_handler
        )
    assert (
        app.exception_handlers[RequestValidationError]
        is anthropic_messages.anthropic_aware_validation_exception_handler
    )


# ---------------------------------------------------------------------------
# (b) Exception-derived text does not reach the body, on each envelope
# ---------------------------------------------------------------------------


class TestEnvelope1AnthropicInline:
    """The ``{"type": "error", "error": {...}}`` body built inline in the handler."""

    def test_object_detail_is_replaced(self, client: TestClient) -> None:
        resp = client.get("/v1/messages/probe/object")
        assert_no_secret(resp.text)
        body = resp.json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "overloaded_error"
        assert body["error"]["message"] == "Internal server error"

    def test_exception_text_redacted_at_the_raise_site(self, client: TestClient) -> None:
        resp = client.get("/v1/messages/probe/redacted")
        assert_no_secret(resp.text)
        assert resp.json()["error"]["type"] == "rate_limit_error"


class TestEnvelope2OpenRouterShape:
    """The OpenRouter body the same handler builds for non-Anthropic paths."""

    def test_object_detail_is_replaced(self, client: TestClient) -> None:
        resp = client.get("/probe/object")
        assert_no_secret(resp.text)
        assert resp.json()["error"]["message"] == "Internal server error"
        assert resp.json()["error"]["code"] == 503

    def test_exception_text_redacted_at_the_raise_site(self, client: TestClient) -> None:
        resp = client.get("/probe/redacted")
        assert_no_secret(resp.text)
        assert resp.json()["error"]["code"] == 429


class TestEnvelope3DictShortCircuit:
    """The short-circuit that returns a caller-built dict body nearly verbatim.

    The real leak on this path was ``routers/identity.py``, which put ``str(exc)``
    -- an operator's key-configuration fault -- into a dict body from an
    endpoint that needs no credential at all. It is fixed at that raise site, so
    the test drives the real endpoint rather than a stand-in.
    """

    def test_jwks_misconfiguration_is_not_published(self, identity_client: TestClient) -> None:
        resp = identity_client.get("/v1/identity/jwks")

        assert resp.status_code == 500
        body = resp.json()
        # The unset/broken distinction is the contract and survives ...
        assert body["error"]["type"] == "identity_key_misconfigured"
        # ... the operator's configuration detail does not.
        assert body["error"]["message"] == (
            "Cross-service identity is misconfigured on this deployment."
        )
        assert "PEM" not in resp.text
        assert ENV_PRIVATE_KEY not in resp.text

    def test_jwks_logs_the_detail_it_stopped_publishing(
        self, identity_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR, logger="serving.servers.routers.identity"):
            identity_client.get("/v1/identity/jwks")

        records = [r for r in caplog.records if r.msg == "identity_configuration_error"]
        assert records, "the fault must still reach the log"
        assert "PEM" in records[0].detail
        assert records[0].error_type == "IdentityKeyMisconfigured"

    def test_quota_429_keeps_its_body_and_headers_off_the_anthropic_surface(
        self, client: TestClient
    ) -> None:
        """The high-volume 429, unchanged. This is the body ~122k requests/day see."""
        resp = client.get("/probe/quota")

        assert resp.status_code == 429
        body = resp.json()
        assert body["error"] == "Daily cost quota exceeded"
        assert body["quota_usd"] == 10.0
        assert body["spent_usd"] == 10.0
        assert body["remaining_usd"] == 0
        assert int(resp.headers["retry-after"]) > 0
        assert resp.headers["x-ratelimit-limit-cost"] == "10.0"

    def test_quota_429_still_re_wraps_on_the_anthropic_surface(self, client: TestClient) -> None:
        """A string inner error keeps being surfaced, redaction or not.

        Claude Code parses error.type/error.message and shows an opaque failure
        for anything else, so this body is re-wrapped rather than forwarded --
        pre-existing behaviour that the ``str(inner)`` removal must not disturb.
        The 429 and its Retry-After, which is what the client actually paces on,
        pass straight through.
        """
        resp = client.get("/v1/messages/probe/quota")

        assert resp.status_code == 429
        assert resp.json()["error"]["message"] == "Daily cost quota exceeded"
        assert resp.json()["error"]["type"] == "rate_limit_error"
        assert int(resp.headers["retry-after"]) > 0

    def test_object_inside_a_dict_body_is_not_stringified(self, client: TestClient) -> None:
        # An inner error with no message/code at all used to be rendered with
        # str(inner), dumping the whole dict into the message a client shows.
        resp = client.get("/v1/messages/probe/dict-object-inner")
        assert resp.status_code == 502
        assert_no_secret(resp.text)


class TestEnvelope4DomainExceptions:
    """The ``{error_code, message, timestamp}`` bodies that bypass everything above."""

    def test_internal_id_is_not_echoed(self, client: TestClient) -> None:
        resp = client.get("/probe/domain/user-not-found")
        assert resp.status_code == 404
        assert resp.json()["error_code"] == "USER_NOT_FOUND"
        assert "usr_01H8INTERNALID" not in resp.text

    def test_signup_409_is_not_a_membership_oracle(self, client: TestClient) -> None:
        resp = client.get("/probe/domain/user-exists")
        assert resp.status_code == 409
        assert resp.json()["error_code"] == "USER_ALREADY_EXISTS"
        assert "victim@example.test" not in resp.text
        assert "email" not in resp.json()

    def test_quota_429_keeps_the_callers_own_numbers(self, client: TestClient) -> None:
        # The fourth quota-429 shape. Nothing here is internal: it is this
        # user's spend against this user's cap, which is what they need in order
        # to know how long to wait.
        resp = client.get("/probe/domain/quota")
        assert resp.status_code == 429
        body = resp.json()
        assert body["quota"] == 10.0
        assert body["spent"] == 10.5
        assert "10.50" in body["message"]

    def test_suspension_message_survives(self, client: TestClient) -> None:
        # Admin-authored, written for this user. Not internal detail.
        resp = client.get("/probe/domain/suspended")
        assert resp.json()["suspension_message"] == "Contact billing to restore access."
        assert resp.json()["status"] == "suspended"

    def test_detail_still_reaches_the_log(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        logger_name = "serving.servers.middleware.exception_handler"
        with caplog.at_level(logging.WARNING, logger=logger_name):
            client.get("/probe/domain/user-not-found")

        records = [r for r in caplog.records if r.msg == "domain_error"]
        assert records, "the domain exception must still be logged"
        assert "usr_01H8INTERNALID" in records[0].detail


class TestEnvelope5RequestValidation:
    """FastAPI's default 422 echoed the caller's ``input`` back at them.

    The split is decided and is not a matter of surface: ``loc`` names which
    field was wrong, which is contract information a legitimate client needs in
    order to fix its request, and it is published everywhere. ``input`` is the
    caller's submitted value -- a password on ``/auth``, a key on ``/admin`` --
    and it is published nowhere. Both halves are asserted below, on the public
    routers and on ``/admin`` alike, so neither can regress into the other.
    """

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe", "/admin/probe"])
    def test_loc_field_names_are_published(self, client: TestClient, prefix: str) -> None:
        resp = client.post(f"{prefix}/validate", json=BAD_VALIDATION_BODY)

        assert resp.status_code == 422
        # Both failing fields are named, with the ``body`` / ``query`` segment
        # that says where to look. Asserted as the full path rather than as
        # "model": ``ErrorDetail`` carries a ``model`` key of its own, so the
        # bare word would pass on an empty field list.
        assert "body.model" in resp.text
        assert "body.max_tokens" in resp.text

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe", "/admin/probe"])
    def test_the_submitted_input_is_never_published(self, client: TestClient, prefix: str) -> None:
        resp = client.post(f"{prefix}/validate", json=BAD_VALIDATION_BODY)

        assert resp.status_code == 422
        # The values, in either error entry ...
        assert "sk-secret-value" not in resp.text
        assert "not-an-int" not in resp.text
        # ... and pydantic's own keys, so a future "just forward errors()" does
        # not slip the whole entry back in alongside the field names.
        assert '"input"' not in resp.text
        assert '"loc"' not in resp.text
        assert '"ctx"' not in resp.text

    def test_anthropic_surface_keeps_its_envelope_shape(self, client: TestClient) -> None:
        body = client.post("/v1/messages/probe/validate", json={}).json()
        assert body["type"] == "error"
        assert body["error"]["type"] == "invalid_request_error"
        # Claude Code renders error.message, so the field names have to ride in
        # it: ErrorDetail drops unknown keys and this envelope has no slot.
        assert body["error"]["message"].startswith("Invalid request: ")
        assert "body.model" in body["error"]["message"]

    def test_other_surfaces_keep_theirs(self, client: TestClient) -> None:
        body = client.post("/probe/validate", json={}).json()
        assert body["error"]["code"] == 422
        assert body["error"]["type"] == "validation_error"
        assert "body.max_tokens" in body["error"]["message"]

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe"])
    def test_a_lone_surrogate_in_a_field_is_a_422(self, client: TestClient, prefix: str) -> None:
        """A ``\\ud800`` escape in a string is refused on its field, as a 422.

        Pydantic refuses the lone surrogate it decodes to (``string_unicode``).
        FastAPI's own 422 echoes that in ``input``, which UTF-8 cannot encode,
        so its client gets a 500 instead; this handler publishes no input.
        """
        resp = client.post(
            f"{prefix}/validate-name",
            content=LONE_SURROGATE_BODY,
            headers={"content-type": "application/json"},
        )

        assert resp.status_code == 422
        body = resp.json()
        assert body["error"]["message"] == "Invalid request: body.name"
        # Each surface keeps its own envelope.
        if prefix.startswith("/v1/messages"):
            assert body["type"] == "error"
        else:
            assert body["error"]["code"] == 422

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe"])
    def test_a_field_path_utf8_cannot_encode_is_still_a_422(
        self, client: TestClient, prefix: str
    ) -> None:
        """A lone surrogate in a published field path is escaped, not a 500.

        The field paths are the one thing a 422 repeats from a request, and a
        path can hold a key the caller chose. Sent as it came, the body could
        not be encoded.
        """
        resp = client.post(f"{prefix}/hand-raised-validation")

        assert resp.status_code == 422
        body = resp.json()
        assert body["error"]["message"] == "Invalid request: body.k\\ud800"
        # Each surface keeps its own envelope.
        if prefix.startswith("/v1/messages"):
            assert body["type"] == "error"
        else:
            assert body["error"]["code"] == 422

    def test_the_field_list_is_bounded(self, client: TestClient) -> None:
        """A caller controls the error count; it must not control the body size."""
        paths = anthropic_messages._validation_field_paths(
            [{"loc": ("body", i), "input": "sk-secret-value"} for i in range(500)]
        )
        assert len(paths) == anthropic_messages._MAX_REPORTED_VALIDATION_FIELDS
        assert not any("sk-secret" in p for p in paths)

    def test_the_log_line_renders_a_bounded_number_of_errors(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A body fails once per element it holds, and the line keeps 2,000 characters.

        Every error was rendered, and the text cut to that length afterwards.
        """
        rendered = 0

        class _Loc(tuple):
            def __repr__(self) -> str:
                nonlocal rendered
                rendered += 1
                return super().__repr__()

        errors = [
            {"type": "missing", "loc": _Loc(("body", "items", i)), "msg": "Field required"}
            for i in range(5_000)
        ]

        def fail() -> None:
            raise RequestValidationError(errors)

        client.app.add_api_route("/probe/many-errors", fail, methods=["POST"])  # type: ignore[attr-defined]
        with caplog.at_level(logging.WARNING, logger="serving.servers.routers.anthropic_messages"):
            response = client.post("/probe/many-errors")

        assert response.status_code == 422
        assert rendered == anthropic_messages._MAX_LOGGED_VALIDATION_ERRORS
        records = [r for r in caplog.records if r.msg == "request_validation_error"]
        assert "'items', 0)" in records[0].detail

    @pytest.mark.parametrize(
        "body",
        [
            # One error per element: a few dozen fill the log line.
            {"names": [1] * 100_000},
            # One error, whose path holds the caller's key, as long as the body.
            {"counts": {"k" * 1_000_000: "not-an-int"}},
        ],
        ids=["many-errors", "long-key"],
    )
    def test_a_body_model_route_answers_a_bounded_422(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, body: dict[str, Any]
    ) -> None:
        """However the body fails, the 422 names a few short paths."""

        def validate(payload: ListBody) -> None:  # pragma: no cover - refused
            return None

        client.app.add_api_route("/probe/list-body", validate, methods=["POST"])  # type: ignore[attr-defined]
        with caplog.at_level(logging.WARNING, logger="serving.servers.routers.anthropic_messages"):
            response = client.post("/probe/list-body", json=body)

        assert response.status_code == 422
        assert len(response.text) < 4_000
        assert "body." in response.json()["error"]["message"]
        records = [r for r in caplog.records if r.msg == "request_validation_error"]
        assert "'body'" in records[0].detail

    def test_one_error_renders_a_bounded_line(self) -> None:
        """A ``loc`` segment can be a caller's key of any length, and a ``loc`` as deep as the body."""
        key = "k" * 1_000_000
        error = {"type": "int_parsing", "loc": ("body", "counts", key), "msg": "m" * 100_000}
        deep = {"type": "missing", "loc": ("body", *range(10_000)), "msg": "Field required"}

        assert len(str(anthropic_messages._logged_validation_error(error))) < 1_000
        assert len(str(anthropic_messages._logged_validation_error(deep))) < 1_000
        (path,) = anthropic_messages._validation_field_paths([error])
        assert path.startswith("body.counts.kkk")
        assert len(path) < 300

    @pytest.mark.parametrize(
        "path",
        ["/probe/validate", "/v1/messages/probe/validate", "/custom/admin/probe/validate/"],
    )
    def test_safe_detail_still_reaches_the_log(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, path: str
    ) -> None:
        logger_name = "serving.servers.routers.anthropic_messages"
        with caplog.at_level(logging.WARNING, logger=logger_name):
            response = client.post(path, json={"model": {"a": "sk-secret-value"}})

        assert response.status_code == 422
        records = [r for r in caplog.records if r.msg == "request_validation_error"]
        assert records, "the validation detail must still be logged"
        assert "model" in records[0].detail
        assert "max_tokens" in records[0].detail
        assert "sk-secret-value" not in records[0].detail
        assert "input" not in records[0].detail
        assert "ctx" not in records[0].detail

    def test_an_unrenderable_error_list_still_logs_its_type_and_fields(
        self, client: TestClient, caplog: pytest.LogCaptureFixture, monkeypatch
    ) -> None:
        """``errors()`` raising used to leave only "Invalid request" in the log.

        Before the redaction the handler logged ``str(exc)``, which carried the
        payload; dropping it entirely traded one failure for another -- a 422
        that leaves nothing to investigate. The replacement keeps the exception
        type and the field paths, and still publishes no submitted value.
        """
        logger_name = "serving.servers.routers.anthropic_messages"
        real_errors = RequestValidationError.errors

        def explode(self):
            raise RuntimeError("cannot render ctx: sk-secret-value")

        monkeypatch.setattr(RequestValidationError, "errors", explode, raising=True)
        try:
            with caplog.at_level(logging.WARNING, logger=logger_name):
                response = client.post("/probe/validate", json={"model": {"a": "sk-secret-value"}})
        finally:
            monkeypatch.setattr(RequestValidationError, "errors", real_errors, raising=True)

        assert response.status_code == 422
        records = [r for r in caplog.records if r.msg == "request_validation_error"]
        assert records, "a 422 must always leave a log line"
        detail = records[0].detail
        assert "RuntimeError" in detail, detail
        assert "body.model" in detail, detail
        assert "sk-secret-value" not in detail
        # The body returned to the caller is unchanged: still a 422 with the
        # same generic sentence.
        assert "sk-secret-value" not in response.text


# ---------------------------------------------------------------------------
# (b2) The other half of option A: the log, asserted through the formatter
# ---------------------------------------------------------------------------


def _formatted(record: logging.LogRecord) -> tuple[str, str]:
    """Render one record through both production formatters.

    ``logger.warning(extra={...})`` writes every key onto the ``LogRecord``
    whatever it is called, so ``record.detail`` is populated even on a build
    where nothing is emitted: both formatters serialize only the keys listed in
    ``_STRUCTURED_LOG_KEYS`` and drop the rest silently. An assertion on the
    record attribute therefore cannot tell "we logged it" from "we dropped it at
    format time", which is precisely how the redaction could become a net loss
    of evidence while the tests stayed green. These two strings are what an
    operator actually greps.
    """
    json_line = JsonFormatter().format(record)
    plain_line = PlainFormatter(fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s").format(
        record
    )
    return json_line, plain_line


class TestRedactedDetailReachesTheEmittedLine:
    """Whatever the response stopped carrying, the emitted log line must carry."""

    def test_the_relocated_keys_are_allowlisted(self) -> None:
        # Asserted directly as well as through the formatters, because this is
        # the failure the formatter tests would otherwise report as a confusing
        # "the text is missing from the JSON" -- the cause is one tuple.
        for key in ("detail", "error_code", "endpoint"):
            assert key in _STRUCTURED_LOG_KEYS, (
                f"{key!r} carries text the redaction removed from responses; "
                "dropping it from the allowlist destroys the evidence the "
                "redaction relies on existing"
            )

    def test_domain_error_detail_and_code_are_emitted(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        logger_name = "serving.servers.middleware.exception_handler"
        with caplog.at_level(logging.WARNING, logger=logger_name):
            client.get("/probe/domain/user-not-found")

        record = next(r for r in caplog.records if r.msg == "domain_error")
        for rendered in _formatted(record):
            # The internal id the 404 body stopped echoing ...
            assert "usr_01H8INTERNALID" in rendered, rendered
            # ... and the only machine-readable key on the line, which is what
            # makes the record greppable by failure kind rather than by prose.
            assert "USER_NOT_FOUND" in rendered, rendered

    def test_validation_diagnostics_are_emitted_without_submitted_input(
        self, client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        logger_name = "serving.servers.routers.anthropic_messages"
        with caplog.at_level(logging.WARNING, logger=logger_name):
            client.post("/probe/validate", json={"model": {"a": "sk-secret-value"}})

        record = next(r for r in caplog.records if r.msg == "request_validation_error")
        for rendered in _formatted(record):
            assert "model" in rendered, rendered
            assert "max_tokens" in rendered, rendered
            assert "sk-secret-value" not in rendered, rendered
            assert "input" not in rendered, rendered

    def test_identity_configuration_fault_is_emitted(
        self, identity_client: TestClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        logger_name = "serving.servers.routers.identity"
        with caplog.at_level(logging.ERROR, logger=logger_name):
            identity_client.get("/v1/identity/jwks")

        record = next(r for r in caplog.records if r.msg == "identity_configuration_error")
        for rendered in _formatted(record):
            assert "PEM" in rendered, rendered
            # ``endpoint`` is how an operator tells the JWKS fault from the
            # token-mint fault; both log the same message name.
            assert "jwks" in rendered, rendered


# ---------------------------------------------------------------------------
# (c) The messages that must survive
# ---------------------------------------------------------------------------


class TestContractMessagesSurvive:
    """Redaction that eats the request-contract messages is a worse bug than the leak.

    ``_anthropic_error`` is called with "Missing required field: model" and with
    a scrubbed upstream message from the same function, which is exactly why the
    redaction is applied where exception text *enters* a response rather than as
    a blanket wrap on the envelope builder.
    """

    @pytest.mark.parametrize("prefix", ["/v1/messages/probe", "/probe"])
    def test_static_contract_message_is_verbatim(self, client: TestClient, prefix: str) -> None:
        resp = client.get(f"{prefix}/contract")
        assert resp.status_code == 400
        assert resp.json()["error"]["message"] == CONTRACT_MESSAGE

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/messages/probe/contract",
            "/probe/contract",
            "/v1/messages/probe/object",
            "/probe/object",
            "/probe/domain/quota",
            "/probe/validate",
        ],
    )
    def test_request_id_survives_every_envelope(self, client: TestClient, path: str) -> None:
        """The correlation id is how support maps a complaint to a log line.

        It rides on the response header, so it survives a body that was reduced
        to a generic sentence -- which is the whole reason the generic sentence
        is an acceptable answer.
        """
        method = client.post if path.endswith("/validate") else client.get
        resp = method(path, headers={"X-Request-ID": "req-support-1234"})
        assert resp.headers["x-request-id"] == "req-support-1234"

    def test_request_id_in_a_redacted_body_is_kept(self, client: TestClient) -> None:
        resp = client.get("/probe/redacted")
        assert "req-abc" in resp.json()["error"]["message"]


# ---------------------------------------------------------------------------
# The invariant that keeps this fixed
# ---------------------------------------------------------------------------


_EXCEPTION_NAMES = {"exc", "e", "err", "ex", "exception"}

#: Bare names that build a client-facing error, plus ``internal_auth.error``,
#: which is the same builder reached through its module. ``JSONResponse`` and
#: ``_build_error_response`` are the two generic envelope builders -- envelope 4
#: is assembled straight into a ``JSONResponse``, so leaving it out left the
#: whole domain-exception surface unguarded. Matching on the bare attribute
#: ``.error`` instead would sweep in every ``logger.error(f"... {exc}")`` in
#: these files -- server-side logging, which this change deliberately keeps.
_RESPONSE_BUILDERS = {
    "HTTPException",
    "JSONResponse",
    "_anthropic_error",
    "_build_error_response",
    "_error",
}
_QUALIFIED_BUILDERS = {("internal_auth", "error"), ("quota", "exceeded_payload")}

#: Builders where only some arguments become the response body. A
#: ``JSONResponse``'s body is its ``content`` -- first positional per Starlette's
#: signature, or the keyword -- and nothing else: ``headers=`` is not prose a
#: client renders, and ``status_code=`` is a number. Any builder not listed here
#: is checked on every argument.
_BODY_ARGS = {"JSONResponse": ("content",)}

#: Attributes of an exception that carry a *typed value* rather than message
#: text, and so may be rendered into a client-facing string. Deny by default:
#: an attribute that is not listed here is treated as text of unknown
#: provenance, so a ``f"{exc.upstream_body}"`` written next year fails this test
#: on the day it is written rather than on the day someone remembers a denylist
#: exists. The three listed are the ones the domain handlers render --
#: ``AccountSuspendedError.status`` (an account state an admin set) and
#: ``QuotaExceededError.quota`` / ``.spent`` (the caller's own numbers) -- each
#: already published as a structured field of the same body, beside the sentence
#: that renders it. Adding a fourth is a deliberate act that shows up in a diff.
_TYPED_EXCEPTION_FIELDS = {"quota", "spent", "status"}

#: Builtins that turn an object into a string.
_TEXT_RENDERERS = {"str", "repr", "format"}

#: Everything under here is a public surface, by construction. A router added
#: next month is covered the day it lands, rather than the day someone
#: remembers that a list of filenames exists somewhere in the tests.
_GUARDED_ROOT = "serving/servers"

#: The one deliberate exclusion. ``routers/admin/`` is an operator surface
#: behind admin authentication, where the exception text in a 400/503 is the
#: diagnostic the operator called the endpoint to get. Note this is about
#: *exception text in error envelopes* only -- the 422 validation policy makes
#: no such exemption, and ``TestEnvelope5RequestValidation`` drives ``/admin``
#: to prove it. If the judgement here ever changes, delete this constant and
#: the failures will enumerate the work.
_UNGUARDED_PREFIX = "serving/servers/routers/admin/"


def _renders_an_exception(node: ast.AST) -> bool:
    """True if ``node`` is an exception name, or a value reached from one.

    Walks back through attribute access, subscripting and calls, so
    ``exc.detail``, ``exc.args[0]`` and ``exc.errors()`` all resolve to ``exc``.
    A typed field (see ``_TYPED_EXCEPTION_FIELDS``) stops the walk: it is a
    number or a state, not the raiser's prose.
    """
    while True:
        if isinstance(node, ast.Attribute):
            if (
                isinstance(node.value, ast.Name)
                and node.value.id in _EXCEPTION_NAMES
                and node.attr in _TYPED_EXCEPTION_FIELDS
            ):
                return False
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            break
    return isinstance(node, ast.Name) and node.id in _EXCEPTION_NAMES


def _exception_derived(node: ast.AST) -> bool:
    """True if ``node`` renders an exception into text, by any of the five routes.

    ``str(exc)`` / ``str(exc.detail)`` / ``repr(exc)`` / ``format(exc)``,
    f-strings, ``"%s" % exc``, and ``"{}".format(exc)``. The docstring on the
    test below promises "no exception text reaches a client-facing builder";
    checking only ``str(<name>)`` and f-strings made that promise narrower than
    it read, and ``str(exc.detail)`` -- the exact call this change removed from
    the live handler -- walked straight through it.
    """
    for child in ast.walk(node):
        if isinstance(child, ast.FormattedValue) and _renders_an_exception(child.value):
            return True
        # "%s" % exc, and "%s: %s" % (code, exc)
        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Mod):
            right = child.right
            operands = right.elts if isinstance(right, ast.Tuple) else [right]
            if any(_renders_an_exception(operand) for operand in operands):
                return True
        if not isinstance(child, ast.Call):
            continue
        rendered = any(_renders_an_exception(arg) for arg in child.args)
        # str(exc), repr(exc), format(exc)
        if isinstance(child.func, ast.Name) and child.func.id in _TEXT_RENDERERS and rendered:
            return True
        # "{}".format(exc), "{e}".format(e=exc)
        if (
            isinstance(child.func, ast.Attribute)
            and child.func.attr == "format"
            and (rendered or any(_renders_an_exception(kw.value) for kw in child.keywords))
        ):
            return True
    return False


def _builder_leak(node: ast.Call) -> bool:
    """True if ``node`` is a client-facing error builder handed exception text.

    One function so the tree scan and the snippet-level regression test below
    exercise the same rule; two copies would let the scan drift away from the
    thing that claims to test it.
    """
    if isinstance(node.func, ast.Name):
        name = node.func.id
        if name not in _RESPONSE_BUILDERS:
            return False
    elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
        name = node.func.attr
        if (node.func.value.id, name) not in _QUALIFIED_BUILDERS:
            return False
    else:
        return False

    body_args = _BODY_ARGS.get(name)
    if body_args is None:
        checked = [*node.args, *(kw.value for kw in node.keywords)]
    else:
        # Starlette puts ``content`` first, so a positional call is the body
        # too; every other argument of such a builder is metadata.
        checked = list(node.args[:1])
        checked += [kw.value for kw in node.keywords if kw.arg in body_args]
    return any(_exception_derived(arg) for arg in checked)


def _guarded_modules(backend: pathlib.Path) -> list[str]:
    """Every public-surface module under ``serving/servers/``, admin excluded."""
    root = backend / _GUARDED_ROOT
    modules = [p.relative_to(backend).as_posix() for p in sorted(root.rglob("*.py"))]
    return [m for m in modules if not m.startswith(_UNGUARDED_PREFIX)]


def test_the_guard_covers_the_public_surface_by_construction() -> None:
    """A glob that matches nothing would make the guard below pass vacuously.

    This is the failure mode a glob trades for the one it removes: the old
    hand-maintained list could go stale silently, and a mistyped root here could
    guard zero files just as silently. So the shape of the match is asserted.
    """
    backend = pathlib.Path(__file__).resolve().parents[5] / "apps" / "backend"
    modules = _guarded_modules(backend)

    assert len(modules) > 20, f"the glob matched {len(modules)} files; the tree has many more"
    # A router, a middleware and a top-level module: the three shapes that live
    # under the root, so a glob that lost a directory level is caught.
    assert "serving/servers/routers/anthropic_messages.py" in modules
    assert "serving/servers/middleware/exception_handler.py" in modules
    assert "serving/servers/deps.py" in modules
    # The exclusion holds, and is the *only* exclusion.
    assert not any(m.startswith(_UNGUARDED_PREFIX) for m in modules)
    assert (backend / _UNGUARDED_PREFIX / "users.py").exists(), "admin surface moved"


def test_no_public_response_builder_is_handed_exception_text() -> None:
    """The provenance rule, enforced rather than documented.

    An envelope cannot tell developer-authored contract text from exception text
    -- both arrive as ``str`` -- so the rule has to hold where the text is
    produced: no call that builds a client-facing error may be handed text
    rendered from an exception. Redact at the raise site
    (``scrub_error_for_user``), pass a typed field, or write a static message.
    """
    backend = pathlib.Path(__file__).resolve().parents[5] / "apps" / "backend"
    offenders: list[str] = []

    for relative in _guarded_modules(backend):
        tree = ast.parse((backend / relative).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _builder_leak(node):
                offenders.append(f"{relative}:{node.lineno}")

    assert not offenders, (
        "exception-derived text is being handed to a client-facing error builder at: "
        + ", ".join(offenders)
    )


@pytest.mark.parametrize(
    "source",
    [
        "HTTPException(500, str(exc))",
        # The exact call this change removed from the live handler, which the
        # first version of the guard walked straight past.
        "HTTPException(500, str(exc.detail))",
        "HTTPException(500, repr(exc))",
        'HTTPException(500, f"failed: {exc}")',
        'HTTPException(500, f"failed: {exc.detail}")',
        'HTTPException(500, "failed: %s" % exc)',
        'HTTPException(500, "failed: %s (%s)" % (code, exc))',
        'HTTPException(500, "failed: {}".format(exc))',
        'HTTPException(500, "failed: {e}".format(e=exc.args[0]))',
        # Envelope 4 is assembled straight into a JSONResponse, keyword or
        # positional.
        'JSONResponse(content={"message": str(exc)})',
        'JSONResponse({"message": str(exc)}, status_code=500)',
        "_build_error_response(str(exc.errors()))",
    ],
)
def test_the_guard_detects_every_form_it_claims_to(source: str) -> None:
    """A guard that silently stops matching is worse than none: it reads as proof."""
    assert _builder_leak(ast.parse(source).body[0].value), f"no longer detected: {source}"


@pytest.mark.parametrize(
    "source",
    [
        # A typed field rendered into a developer-authored sentence -- what the
        # domain handlers do, and the reason _TYPED_EXCEPTION_FIELDS exists.
        'JSONResponse(content={"message": f"Quota exceeded: ${exc.spent:.2f}"})',
        'JSONResponse(content={"message": f"Account is {exc.status}"})',
        # Redacted at the raise site: the prescribed fix, which must stay legal.
        "HTTPException(429, scrub_error_for_user(exc, request_id, 429))",
        # A non-body argument of a body-only builder.
        "JSONResponse(content={}, headers=str(exc.headers))",
        # Server-side logging, which this change deliberately keeps intact.
        'logger.warning("http_error", extra={"detail": str(exc)})',
    ],
)
def test_the_guard_does_not_flag_the_prescribed_patterns(source: str) -> None:
    """False positives would push people to evade the guard rather than obey it."""
    assert not _builder_leak(ast.parse(source).body[0].value), f"false positive: {source}"
