"""Admin signup-domains endpoint tests.

Mock-based: exercises validation, error handling, and audit-log writes
without spinning up PostgreSQL. Database-level wiring is covered by the
integration tests in ``test_signup_flow.py`` (which run under ``dbtest``).

Adding or removing an entry is confirmed by a signed-in administrator, so
those tests use :func:`sign_in_console_admin`; ``ADMIN_TOKEN`` still lists the
allowlist and is refused a change.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from serving.audit import AuditTarget
from serving.auth import signup_policy
from serving.servers.deps import AppServices
from serving.servers.routers import admin as admin_router
from tests.fixtures.console_admin import PASSWORD, sign_in_console_admin

AUTH = {"Authorization": "Bearer test-admin"}
_NOW = datetime(2025, 6, 15, tzinfo=UTC)


@pytest.fixture
def mock_stores():
    """Operational store with the signup-domains methods mocked."""
    op_store = MagicMock()
    op_store.list_signup_allowed_domains = AsyncMock(return_value=[])
    op_store.add_signup_allowed_domain = AsyncMock()
    op_store.remove_signup_allowed_domain = AsyncMock(return_value=True)
    op_store.signup_allowlist_is_empty = AsyncMock(return_value=True)
    op_store.is_signup_domain_allowed = AsyncMock(return_value=False)
    op_store.get_user_by_email = AsyncMock(return_value=None)
    op_store.get_user_by_id = AsyncMock(return_value=None)
    op_store.session_is_live = AsyncMock(return_value=True)
    op_store.log_admin_action = AsyncMock()

    log_store = MagicMock()
    return op_store, log_store


@pytest.fixture
async def admin_client(monkeypatch, mock_stores):
    op_store, log_store = mock_stores
    app = FastAPI(title="Signup Domains Test")

    services = AppServices(
        router=MagicMock(),
        db_pools=MagicMock(),
        operational_store=op_store,
        log_store=log_store,
        routing_manager=None,
    )
    app.state.services = services  # type: ignore[attr-defined]
    app.include_router(admin_router.router)

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://test")

    mock_log_action = AsyncMock()
    monkeypatch.setattr(
        "serving.servers.routers.admin.signup_domains.log_admin_action", mock_log_action
    )
    # verify_admin_access tries JWT first; provide a JWT secret so the
    # decode call doesn't crash the dependency before the ADMIN_TOKEN
    # fallback runs.
    monkeypatch.setenv("JWT_SECRET_KEY", "test-secret-key-32-chars-long!!")
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("API_KEY_SECRET", "unit-test-secret")
    monkeypatch.setenv("SIGNUP_REQUIRE_EMAIL_VERIFICATION", "0")

    client.app = app  # type: ignore[attr-defined]
    try:
        yield client, op_store, log_store, mock_log_action
    finally:
        await client.aclose()


@pytest.fixture
def console_client(admin_client, monkeypatch):
    """``admin_client`` signed in as an administrator who confirms by :data:`PASSWORD`."""
    client, op_store, _log_store, _audit = admin_client
    sign_in_console_admin(client.app, op_store, monkeypatch)
    return admin_client


def _add(client: AsyncClient, domain: str, **body: Any):
    """Add *domain*, confirmed by the administrator's password."""
    return client.post(
        "/admin/signup-domains", headers=AUTH, json={"domain": domain, "password": PASSWORD, **body}
    )


def _remove(client: AsyncClient, path: str, **body: Any):
    """DELETE ``/admin/signup-domains/{path}``, confirmed by the administrator's password."""
    return client.request(
        "DELETE", f"/admin/signup-domains/{path}", headers=AUTH, json={"password": PASSWORD, **body}
    )


def _row(domain: str, *, is_wildcard: bool = False) -> dict[str, Any]:
    return {
        "domain": domain,
        "is_wildcard": is_wildcard,
        "created_at": _NOW,
        "created_by": None,
        "created_by_email": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("adding", [True, False], ids=["add-first", "remove-last"])
async def test_admin_mutation_supersedes_inflight_allowlist_read(
    console_client, monkeypatch, adding
):
    """A pre-mutation DB snapshot cannot restore or return the invalidated flag."""
    client, op_store, _log, _audit = console_client
    op_store.list_signup_allowed_domains.return_value = [] if adding else [_row("acme.com")]
    monkeypatch.setattr(signup_policy, "_ALLOWLIST_EMPTY_LOCK", asyncio.Lock())
    signup_policy.invalidate_allowlist_cache()
    query_started = asyncio.Event()
    release_query = asyncio.Event()
    empty = adding
    reads = 0

    async def read_empty():
        nonlocal reads
        reads += 1
        snapshot = empty
        if reads == 1:
            query_started.set()
            await release_query.wait()
        return snapshot

    async def mutate(*args, **kwargs):
        nonlocal empty
        empty = not adding
        return _row("acme.com") if adding else True

    op_store.signup_allowlist_is_empty.side_effect = read_empty
    op_store.add_signup_allowed_domain.side_effect = mutate
    op_store.remove_signup_allowed_domain.side_effect = mutate
    pending = asyncio.create_task(signup_policy.allowlist_is_empty(op_store))
    try:
        await asyncio.wait_for(query_started.wait(), timeout=2)
        if adding:
            response = await _add(client, "acme.com")
            assert response.status_code == 201
        else:
            response = await _remove(client, "acme.com")
            assert response.status_code == 204
        release_query.set()
        assert await asyncio.wait_for(pending, timeout=2) is (not adding)
        assert await signup_policy.allowlist_is_empty(op_store) is (not adding)
        assert reads == 2
    finally:
        release_query.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        signup_policy.invalidate_allowlist_cache()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        pytest.param("GET", "/admin/signup-domains", None, id="list"),
        pytest.param("POST", "/admin/signup-domains", {"domain": "acme.com"}, id="post"),
        pytest.param("DELETE", "/admin/signup-domains/acme.com", None, id="delete"),
    ],
)
async def test_signup_domain_routes_require_admin(admin_client, method, path, body):
    """Missing token → 401."""
    client, _op, _log, _audit = admin_client
    response = await client.request(method, path, json=body)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_non_admin_jwt_forbidden(admin_client):
    """Non-admin user gets 403 (not 401)."""
    client, op_store, _log, _audit = admin_client
    # Wire a JWT path that resolves to a free-tier user.
    op_store.get_user_by_id = AsyncMock(
        return_value={
            "id": "u1",
            "email": "user@example.com",
            "status": "active",
            "email_verified": True,
            "role": "free",
        }
    )

    from serving.utils.jwt import create_access_token

    token, _jti = create_access_token("u1", "user@example.com")
    response = await client.get(
        "/admin/signup-domains",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# GET
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_rows(admin_client):
    client, op_store, _log, _audit = admin_client
    op_store.list_signup_allowed_domains.return_value = [
        _row("acme.com"),
        _row("partner.io", is_wildcard=True),
    ]
    response = await client.get("/admin/signup-domains", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert {d["domain"] for d in data["domains"]} == {"acme.com", "partner.io"}
    by_domain = {d["domain"]: d for d in data["domains"]}
    assert by_domain["acme.com"]["is_wildcard"] is False
    assert by_domain["partner.io"]["is_wildcard"] is True


# ---------------------------------------------------------------------------
# POST validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_normalizes_and_persists(console_client):
    """Admin POST normalizes case/whitespace before storing."""
    client, op_store, _log, audit = console_client
    op_store.add_signup_allowed_domain.return_value = _row("acme.com")
    response = await _add(client, "  ACME.com  ")
    assert response.status_code == 201
    op_store.add_signup_allowed_domain.assert_awaited_once()
    kwargs = op_store.add_signup_allowed_domain.await_args.kwargs
    assert kwargs["domain"] == "acme.com"
    assert kwargs["is_wildcard"] is False
    audit.assert_awaited()
    audit_args = audit.await_args
    assert audit_args.kwargs["action"] == "signup_domain.add"
    assert audit_args.kwargs["details"] == {"domain": "acme.com", "is_wildcard": False}
    assert audit_args.kwargs["target"] == AuditTarget("signup_domain", "acme.com")
    assert audit_args.kwargs["actor"].type == "admin"
    assert kwargs["created_by"] == "u-admin"


@pytest.mark.asyncio
async def test_post_wildcard_prefix_detected(console_client):
    """Leading '*.' flips is_wildcard and is stripped from stored value."""
    client, op_store, _log, _audit = console_client
    op_store.add_signup_allowed_domain.return_value = _row("partner.io", is_wildcard=True)
    response = await _add(client, "*.partner.io")
    assert response.status_code == 201
    kwargs = op_store.add_signup_allowed_domain.await_args.kwargs
    assert kwargs["domain"] == "partner.io"
    assert kwargs["is_wildcard"] is True


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "*.",
        "no-tld",
        "ac me.com",
        "acme@com",
        "*acme.com",  # internal star
        "acme.*",
        "x.123",  # numeric TLD
        "*..acme.com",
        # Leading/trailing hyphens per label are invalid per RFC 1035.
        "-foo.com",
        "foo-.com",
        "sub.-foo.com",
        "sub.foo-.com",
        "-foo-.com",
        "bücher",
        "bücher..de",
        "foo.xn--",
    ],
)
@pytest.mark.asyncio
async def test_post_rejects_malformed(admin_client, value):
    """Malformed entries return 400 without touching the store.

    ``ADMIN_TOKEN`` cannot confirm a change, so a 400 here also shows the
    entry is validated before the confirmation, which spends no sign-in attempt.
    """
    client, op_store, _log, _audit = admin_client
    response = await client.post(
        "/admin/signup-domains",
        headers=AUTH,
        json={"domain": value},
    )
    assert response.status_code in (400, 422), value
    op_store.add_signup_allowed_domain.assert_not_awaited()


@pytest.mark.parametrize(
    ("value", "domain", "is_wildcard"),
    [
        ("bücher.de", "xn--bcher-kva.de", False),
        ("*.BÜCHER.de", "xn--bcher-kva.de", True),
        ("例子.中国", "xn--fsqu00a.xn--fiqs8s", False),
        ("xn--fsqu00a.xn--fiqs8s", "xn--fsqu00a.xn--fiqs8s", False),
    ],
)
@pytest.mark.asyncio
async def test_post_stores_an_internationalized_domain_in_its_xn_form(
    console_client, value, domain, is_wildcard
):
    client, op_store, _log, _audit = console_client
    op_store.add_signup_allowed_domain.return_value = _row(domain, is_wildcard=is_wildcard)
    response = await _add(client, value)
    assert response.status_code == 201, response.text
    kwargs = op_store.add_signup_allowed_domain.await_args.kwargs
    assert (kwargs["domain"], kwargs["is_wildcard"]) == (domain, is_wildcard)


@pytest.mark.parametrize(
    "value",
    [
        "a.com",  # single-char label
        "a-b.com",  # interior hyphen
        "1foo.com",  # numeric leading char
        "x1-y2.example.io",
    ],
)
@pytest.mark.asyncio
async def test_post_accepts_valid_label_shapes(console_client, value):
    """Labels with interior hyphens and digits are accepted."""
    client, op_store, _log, _audit = console_client
    op_store.add_signup_allowed_domain.return_value = _row(value)
    response = await _add(client, value)
    assert response.status_code == 201, value


@pytest.mark.asyncio
async def test_post_returns_409_on_asyncpg_unique_violation(console_client):
    """A typed asyncpg.UniqueViolationError is recognized as 409.

    Duplicate-key detection now relies *only* on the typed exception
    path; untyped exceptions are propagated as 500 so unrelated DB
    errors aren't silently masked as duplicates.
    """
    import asyncpg

    client, op_store, _log, _audit = console_client
    op_store.add_signup_allowed_domain.side_effect = asyncpg.UniqueViolationError("any message")
    response = await _add(client, "acme.com")
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_post_does_not_mask_unrelated_db_errors_as_409(console_client):
    """Plain Exception("...constraint...") is NOT classified as a duplicate.

    Previously a string-matching fallback could turn unrelated DB errors
    (FK violations, syntax errors mentioning "constraint", etc.) into a
    spurious 409. The new policy lets them propagate as a 500 — the
    endpoint does not catch the untyped exception.
    """
    client, op_store, _log, _audit = console_client
    op_store.add_signup_allowed_domain.side_effect = Exception(
        "duplicate key value violates unique constraint"
    )
    # ASGITransport re-raises app exceptions to the caller by default.
    # That re-raise is itself proof the endpoint did not classify the
    # error as 409 — if it had, we'd get a Response back instead.
    with pytest.raises(Exception, match="duplicate key value"):
        await _add(client, "acme.com")


# ---------------------------------------------------------------------------
# DELETE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_exact_default_wildcard_false(console_client):
    client, op_store, _log, audit = console_client
    op_store.list_signup_allowed_domains.return_value = [_row("acme.com")]
    op_store.remove_signup_allowed_domain.return_value = True
    response = await _remove(client, "acme.com")
    assert response.status_code == 204
    kwargs = op_store.remove_signup_allowed_domain.await_args.kwargs
    assert kwargs == {"domain": "acme.com", "is_wildcard": False}
    audit.assert_awaited()
    audit_args = audit.await_args
    assert audit_args.kwargs["action"] == "signup_domain.remove"
    assert audit_args.kwargs["details"] == {"domain": "acme.com", "is_wildcard": False}
    assert audit_args.kwargs["target"] == AuditTarget("signup_domain", "acme.com")
    assert audit_args.kwargs["actor"].type == "admin"


@pytest.mark.asyncio
async def test_delete_takes_an_internationalized_domain_in_either_form(console_client):
    client, op_store, _log, _audit = console_client
    op_store.list_signup_allowed_domains.return_value = [_row("xn--bcher-kva.de")]
    response = await _remove(client, "bücher.de")
    assert response.status_code == 204
    kwargs = op_store.remove_signup_allowed_domain.await_args.kwargs
    assert kwargs == {"domain": "xn--bcher-kva.de", "is_wildcard": False}


@pytest.mark.asyncio
async def test_delete_wildcard_query_param(console_client):
    """wildcard=true picks the wildcard row for the same domain string."""
    client, op_store, _log, _audit = console_client
    op_store.list_signup_allowed_domains.return_value = [
        _row("partner.io"),
        _row("partner.io", is_wildcard=True),
    ]
    op_store.remove_signup_allowed_domain.return_value = True
    response = await _remove(client, "partner.io?wildcard=true")
    assert response.status_code == 204
    kwargs = op_store.remove_signup_allowed_domain.await_args.kwargs
    assert kwargs == {"domain": "partner.io", "is_wildcard": True}


@pytest.mark.asyncio
async def test_delete_returns_404_when_missing(admin_client):
    """An entry that is not listed is refused before any confirmation."""
    client, op_store, _log, _audit = admin_client
    op_store.list_signup_allowed_domains.return_value = [_row("nope.com", is_wildcard=True)]
    response = await client.delete("/admin/signup-domains/nope.com", headers=AUTH)
    assert response.status_code == 404
    op_store.remove_signup_allowed_domain.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_returns_404_when_the_row_is_gone_by_then(console_client):
    """A row removed between the check and the delete is still a 404."""
    client, op_store, _log, audit = console_client
    op_store.list_signup_allowed_domains.return_value = [_row("acme.com")]
    op_store.remove_signup_allowed_domain.return_value = False
    response = await _remove(client, "acme.com")
    assert response.status_code == 404
    audit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_token_cannot_change_the_allowlist(admin_client):
    """``ADMIN_TOKEN`` has no account to confirm with: adding and removing are refused."""
    client, op_store, _log, audit = admin_client
    op_store.list_signup_allowed_domains.return_value = [_row("acme.com")]

    added = await client.post(
        "/admin/signup-domains", headers=AUTH, json={"domain": "evil.example", "password": "x"}
    )
    removed = await client.request(
        "DELETE", "/admin/signup-domains/acme.com", headers=AUTH, json={"password": "x"}
    )

    assert added.status_code == 403
    assert "admin token cannot confirm" in added.json()["detail"]
    assert removed.status_code == 403
    op_store.add_signup_allowed_domain.assert_not_awaited()
    op_store.remove_signup_allowed_domain.assert_not_awaited()
    audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_missing_or_wrong_password_changes_nothing(console_client):
    client, op_store, _log, audit = console_client
    op_store.list_signup_allowed_domains.return_value = [_row("acme.com")]

    responses = [
        await client.post("/admin/signup-domains", headers=AUTH, json={"domain": "evil.example"}),
        await _add(client, "evil.example", password="wrong"),
        await client.delete("/admin/signup-domains/acme.com", headers=AUTH),
        await _remove(client, "acme.com", password="wrong"),
    ]

    assert [r.status_code for r in responses] == [400, 400, 400, 400], [r.text for r in responses]
    op_store.add_signup_allowed_domain.assert_not_awaited()
    op_store.remove_signup_allowed_domain.assert_not_awaited()
    audit.assert_not_awaited()
