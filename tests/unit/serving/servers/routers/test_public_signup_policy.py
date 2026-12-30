"""The signup API and public configuration must expose the same policy."""

import asyncio
import json
from unittest.mock import AsyncMock

import asyncpg
import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from serving.auth.signup_policy import (
    invalidate_allowlist_cache,
    invalidate_signup_policy_cache,
)
from serving.config import app_config
from serving.config.distribution import get_distribution_config
from serving.config.runtime_settings import init_runtime_settings
from serving.config.settings import get_settings
from serving.servers.deps import get_operational_store
from serving.servers.routers import auth_routes, phone_auth_routes, site_config
from serving.utils.request_ip import ClientIpInfo
from tests.fixtures.application_documents import seed_site
from tests.fixtures.auth_factories import create_signup_request


@pytest.fixture
async def signup_client(monkeypatch):
    monkeypatch.setenv("SIGNUP_ENABLED", "true")
    get_settings.cache_clear()
    get_distribution_config.cache_clear()
    invalidate_allowlist_cache()
    invalidate_signup_policy_cache()
    store = AsyncMock()
    store.get_setting.return_value = None
    store.get_user_by_email.return_value = None
    store.signup_allowlist_is_empty.return_value = True
    monkeypatch.setattr(auth_routes, "is_email_enabled", lambda: False)
    monkeypatch.setattr(auth_routes, "log_admin_action", AsyncMock())
    monkeypatch.setattr(
        auth_routes, "check_and_record_signup", AsyncMock(return_value=(True, None))
    )
    monkeypatch.setattr(auth_routes, "verify_turnstile_token", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(auth_routes.router)
    app.include_router(site_config.router)
    app.dependency_overrides[get_operational_store] = lambda: store
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, store
    invalidate_allowlist_cache()
    invalidate_signup_policy_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seeded,manifest_flag,env_enabled,runtime_override,expected",
    [
        (True, "false", True, True, False),
        (True, "true", True, False, False),
        (True, "true", False, True, True),
        (True, "true", True, None, True),
        (True, "null", True, None, True),
        (True, None, True, None, True),
        (False, None, False, None, False),
        (False, None, True, False, False),
        (False, None, False, True, True),
        (False, None, True, None, True),
    ],
)
async def test_signup_policy_matches_public_configuration(
    signup_client,
    monkeypatch,
    tmp_path,
    seeded,
    manifest_flag,
    env_enabled,
    runtime_override,
    expected,
):
    client, store = signup_client
    monkeypatch.setenv("SIGNUP_ENABLED", str(env_enabled))
    if seeded:
        manifest = tmp_path / "distribution.yaml"
        contents = "schema_version: 1\ndistribution: {id: policy-test}\n"
        if manifest_flag is not None:
            contents += f"features:\n  public_signup: {manifest_flag}\n"
        manifest.write_text(contents)
        seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    if runtime_override is not None:
        store.get_setting.side_effect = lambda key: (
            {"value": str(runtime_override), "value_type": "bool"}
            if key == "signup_enabled"
            else None
        )
    init_runtime_settings(store)

    configuration = await client.get("/site-config")
    response = await client.post("/auth/signup", json=create_signup_request())

    assert response.status_code == (201 if expected else 403)
    assert configuration.status_code == 200
    assert configuration.json()["features"]["public_signup"] is expected
    if expected:
        store.create_user.assert_awaited_once()
    else:
        assert "Public signup is currently disabled" in response.json()["detail"]
        store.create_user.assert_not_awaited()
        auth_routes.check_and_record_signup.assert_not_awaited()
        auth_routes.verify_turnstile_token.assert_not_awaited()
    if seeded and manifest_flag == "false":
        store.get_setting.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_signup_policy_without_runtime_settings(signup_client, monkeypatch, enabled):
    client, store = signup_client
    monkeypatch.setenv("SIGNUP_ENABLED", str(enabled))
    get_settings.cache_clear()

    configuration = await client.get("/site-config")
    response = await client.post("/auth/signup", json=create_signup_request())

    assert response.status_code == (201 if enabled else 403)
    assert configuration.json()["features"]["public_signup"] is enabled
    assert store.create_user.await_count == int(enabled)


def _join_code_policy(monkeypatch, enabled):
    site = {
        "schema_version": 1,
        "distribution": {"id": "test"},
        "features": {"join_codes": enabled},
    }
    monkeypatch.setenv("SITE_CONFIGURATION", json.dumps(site))
    get_distribution_config.cache_clear()


@pytest.mark.parametrize("value", [None, True])
async def test_join_codes_still_approve_and_tag_by_default(signup_client, monkeypatch, value):
    client, store = signup_client
    if value is not None:
        _join_code_policy(monkeypatch, value)
    store.signup_allowlist_is_empty.return_value = False
    store.is_signup_domain_allowed.return_value = False
    store.get_join_code.return_value = {
        "id": "class-1",
        "status": "live",
        "tag": "class",
        "max_uses": 40,
        "email_domain": None,
    }

    site = (await client.get("/site-config")).json()
    assert site.get("join_codes_enabled", True) is True
    assert "join_codes" not in site["features"]
    response = await client.post("/auth/signup", json=create_signup_request(join_code="ABCD"))
    assert response.status_code == 201, response.text
    assert response.json()["requires_approval"] is False
    assert store.create_user.await_args.kwargs["join_code_id"] == "class-1"


async def test_disabled_codes_refuse_signup_before_lookup_or_approval(signup_client, monkeypatch):
    client, store = signup_client
    _join_code_policy(monkeypatch, False)
    site = (await client.get("/site-config")).json()
    assert site["join_codes_enabled"] is False
    assert set(site["features"]) == {"routers", "public_signup", "rag"}
    assert site["features"]["public_signup"] is True
    response = await client.post("/auth/signup", json=create_signup_request(join_code=" ABCD "))
    assert response.status_code == 400
    assert "Join codes are disabled" in response.json()["detail"]
    store.get_join_code.assert_not_awaited()
    store.create_user.assert_not_awaited()
    auth_routes.check_and_record_signup.assert_not_awaited()
    auth_routes.verify_turnstile_token.assert_not_awaited()


@pytest.mark.parametrize("problem", ["invalid", "stale"])
async def test_unreadable_join_code_policy_fails_closed(signup_client, monkeypatch, problem):
    client, store = signup_client
    if problem == "invalid":
        _join_code_policy(monkeypatch, "typo")
    else:
        _join_code_policy(monkeypatch, True)
        monkeypatch.setattr(app_config, "seconds_since_read", lambda: float("inf"))
    assert (await client.get("/site-config")).json()["join_codes_enabled"] is False
    response = await client.post("/auth/signup", json=create_signup_request(join_code="ABCD"))
    assert response.status_code in {400, 403}
    store.get_join_code.assert_not_awaited()
    store.create_user.assert_not_awaited()


@pytest.mark.parametrize("fields", [{}, {"join_code": None}, {"join_code": ""}, {"join_code": " "}])
async def test_disabled_codes_keep_ordinary_signup_policy(signup_client, monkeypatch, fields):
    client, store = signup_client
    _join_code_policy(monkeypatch, False)
    store.signup_allowlist_is_empty.return_value = False
    store.is_signup_domain_allowed.return_value = False

    response = await client.post("/auth/signup", json=create_signup_request(**fields))
    assert response.status_code == 201, response.text
    assert response.json()["requires_approval"] is True
    assert "join_code_id" not in store.create_user.await_args.kwargs
    store.get_join_code.assert_not_awaited()


async def test_disabled_codes_cannot_be_ignored_on_phone_signup(signup_client, monkeypatch):
    client, store = signup_client
    _join_code_policy(monkeypatch, False)
    monkeypatch.setattr(phone_auth_routes, "is_sms_enabled", lambda: True)
    store.consume_phone_code.return_value = "ok"
    store.create_phone_user.return_value = True
    body = {"phone": "+8613800138000", "code": "123456", "user_name": "User", "accepted_tos": True}

    refused = await client.post("/auth/phone/signup", json={**body, "join_code": "ABCD"})
    assert refused.status_code == 400
    assert "Join codes are disabled" in refused.json()["detail"]
    store.consume_phone_code.assert_not_awaited()
    store.create_phone_user.assert_not_awaited()

    ordinary = await client.post("/auth/phone/signup", json=body)
    assert ordinary.status_code == 201, ordinary.text
    store.create_phone_user.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "email",
    ["someone@mailinator.com", "someone@sub.mailinator.com"],
)
async def test_signup_refuses_a_disposable_domain_and_its_subdomains(signup_client, email):
    client, store = signup_client

    response = await client.post("/auth/signup", json=create_signup_request(email=email))

    assert response.status_code == 400
    assert response.json()["detail"] == "This email domain is not allowed"
    store.create_user.assert_not_awaited()


def _refused_by(constraint: str) -> asyncpg.UniqueViolationError:
    """What asyncpg raises for a write the unique *constraint* refuses."""
    error = asyncpg.UniqueViolationError("duplicate key value violates unique constraint")
    error.constraint_name = constraint
    return error


@pytest.mark.asyncio
async def test_an_address_another_signup_took_meanwhile_is_a_409(signup_client):
    """The lookup misses a sign-up that commits in between; the constraint does not."""
    client, store = signup_client
    store.create_user.side_effect = _refused_by("users_email_key")

    response = await client.post("/auth/signup", json=create_signup_request())

    assert response.status_code == 409
    assert response.json()["detail"] == "Registration failed. Please try again."


@pytest.mark.asyncio
async def test_any_other_refused_write_at_signup_is_not_a_taken_address(signup_client):
    client, store = signup_client
    store.create_user.side_effect = _refused_by("users_pkey")

    with pytest.raises(asyncpg.UniqueViolationError):
        await client.post("/auth/signup", json=create_signup_request())


@pytest.mark.asyncio
async def test_signup_turnstile_omits_unresolved_remote_ip(monkeypatch):
    """Unresolved provenance must not be sent as Turnstile's ``remoteip``."""
    monkeypatch.setattr(auth_routes, "refresh_setup_state", AsyncMock(return_value=False))
    monkeypatch.setattr(auth_routes, "is_public_signup_enabled", AsyncMock(return_value=True))
    unresolved = ClientIpInfo(
        client_ip="unknown",
        peer_ip="10.0.0.2",
        source="unknown",
        trusted_proxy_headers=False,
        resolved=False,
    )
    monkeypatch.setattr(auth_routes, "get_client_ip_info", lambda _request: unresolved)
    check_signup = AsyncMock(return_value=(True, None))
    monkeypatch.setattr(auth_routes, "check_and_record_signup", check_signup)
    verify = AsyncMock(return_value=False)
    monkeypatch.setattr(auth_routes, "verify_turnstile_token", verify)

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/signup",
            "headers": [],
            "client": ("10.0.0.2", 12345),
        }
    )
    body = auth_routes.SignupRequest(
        email="new-user@signuptest.dev",
        password="SecurePass123!",
        user_name="New User",
        accepted_tos=True,
        turnstile_token="valid-token",
    )

    with pytest.raises(HTTPException) as excinfo:
        await auth_routes.signup(request, body, BackgroundTasks(), object())

    assert excinfo.value.status_code == 400
    check_signup.assert_awaited_once_with(unresolved)
    verify.assert_awaited_once_with("valid-token", None)


@pytest.mark.asyncio
async def test_runtime_toggle_updates_both_endpoints_without_restarting(signup_client):
    client, store = signup_client
    runtime_settings = init_runtime_settings(store)

    assert (await client.get("/site-config")).json()["features"]["public_signup"] is True
    store.get_setting.return_value = {"value": "false", "value_type": "bool"}
    runtime_settings.invalidate_key("signup_enabled")

    assert (await client.get("/site-config")).json()["features"]["public_signup"] is False
    assert (await client.post("/auth/signup", json=create_signup_request())).status_code == 403
    store.create_user.assert_not_awaited()

    store.get_setting.return_value = None
    runtime_settings.invalidate_key("signup_enabled")
    assert (await client.get("/site-config")).json()["features"]["public_signup"] is True
    assert (await client.post("/auth/signup", json=create_signup_request())).status_code == 201
    store.create_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_policy_invalidation_discards_an_inflight_stale_value(signup_client):
    client, store = signup_client
    runtime_settings = init_runtime_settings(store)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    read_count = 0

    async def read_setting(_key):
        nonlocal read_count
        read_count += 1
        if read_count == 1:
            read_started.set()
            await release_read.wait()
            return {"value": "true", "value_type": "bool"}
        return {"value": "false", "value_type": "bool"}

    store.get_setting.side_effect = read_setting
    pending = asyncio.create_task(client.get("/site-config"))
    await read_started.wait()

    # This is the synchronous invalidation sequence the admin handler runs
    # after persisting a new value.
    runtime_settings.invalidate_key("signup_enabled")
    invalidate_signup_policy_cache()
    release_read.set()

    configuration = await pending
    assert configuration.json()["features"]["public_signup"] is False
    assert read_count == 2
    assert (await client.post("/auth/signup", json=create_signup_request())).status_code == 403
    store.create_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_invalidation_discards_an_inflight_failure(signup_client):
    client, store = signup_client
    runtime_settings = init_runtime_settings(store)
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    read_count = 0

    async def read_setting(_key):
        nonlocal read_count
        read_count += 1
        if read_count == 1:
            read_started.set()
            await release_read.wait()
            raise ConnectionError("stale failure")
        return {"value": "true", "value_type": "bool"}

    store.get_setting.side_effect = read_setting
    pending = asyncio.create_task(client.get("/site-config"))
    await read_started.wait()

    runtime_settings.invalidate_key("signup_enabled")
    invalidate_signup_policy_cache()
    release_read.set()

    configuration = await pending
    assert configuration.json()["features"]["public_signup"] is True
    assert read_count == 2
    # The stale failure must not recreate the five-second fail-closed window.
    assert (await client.get("/site-config")).json()["features"]["public_signup"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "contents",
    [
        None,
        "not: [valid yaml",
        "schema_version: 1\ndistribution: {id: example}\nfeatures: {public-signup: false}\n",
    ],
)
async def test_invalid_active_manifest_cannot_create_accounts(
    signup_client, monkeypatch, tmp_path, contents
):
    client, store = signup_client
    manifest = tmp_path / "private-manifest.yaml"
    if contents is not None:
        manifest.write_text(contents)
    seed_site(monkeypatch, manifest)
    get_settings.cache_clear()

    response = await client.post("/auth/signup", json=create_signup_request())
    assert response.status_code == 403
    response = await client.get("/site-config")
    _assert_neutral_and_closed(response)
    assert "private-manifest" not in response.text
    store.create_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_site_document_is_logged_once_not_per_signup(
    signup_client, monkeypatch, caplog
):
    from serving.config import distribution

    client, store = signup_client
    monkeypatch.setattr(distribution, "_invalid_reported", False)
    monkeypatch.setenv("SITE_CONFIGURATION", "invalid")
    get_settings.cache_clear()

    with caplog.at_level("ERROR"):
        for _ in range(3):
            response = await client.post("/auth/signup", json=create_signup_request())
            assert response.status_code == 403
            _assert_neutral_and_closed(await client.get("/site-config"))

    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert len(errors) == 1
    assert "public signup is closed" in errors[0].getMessage()
    store.create_user.assert_not_awaited()


def _assert_neutral_and_closed(response):
    """An invalid site document leaves the console working, signup closed."""
    assert response.status_code == 200
    body = response.json()
    assert body["distribution"]["id"] == "neutral"
    assert body["features"]["public_signup"] is False
    assert body["configuration"]["incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("seeded", [False, True], ids=["no-site", "site"])
async def test_runtime_read_failure_preserves_identity_and_closes_signup(
    signup_client, monkeypatch, tmp_path, caplog, seeded
):
    failure = RuntimeError
    client, store = signup_client
    if seeded:
        manifest = tmp_path / "distribution.yaml"
        manifest.write_text(
            "schema_version: 1\ndistribution: {id: example, display_name: Example Router}\n"
            "site: {public_base_url: 'https://example.test'}\n"
            "features: {public_signup: true, rag: false}\n"
        )
        seed_site(monkeypatch, manifest)
    get_settings.cache_clear()
    runtime = init_runtime_settings(store)
    await runtime.get_bool("signup_enabled")
    # A previously enabled value must not survive an expired policy read.
    runtime.invalidate_key("signup_enabled")
    store.get_setting.side_effect = failure("private-database secret-canary")

    configuration = await client.get("/site-config")
    assert configuration.status_code == 200
    body = configuration.json()
    assert body["features"]["public_signup"] is False
    if seeded:
        assert body["distribution"]["display_name"] == "Example Router"
        assert body["site"]["public_base_url"] == "https://example.test"
        assert body["features"]["rag"] is False
    else:
        assert body["distribution"]["id"] == "neutral"
    assert (await client.post("/auth/signup", json=create_signup_request())).status_code == 403
    store.create_user.assert_not_awaited()
    assert "public signup is disabled" in caplog.text
    assert "secret-canary" not in caplog.text
    assert "private-database" not in caplog.text

    store.get_setting.side_effect = None
    # The fail-closed window stands until it expires or an administrator
    # writes the setting; a recovered store does not reopen signup mid-window.
    assert (await client.get("/site-config")).json()["features"]["public_signup"] is False
    invalidate_signup_policy_cache()
    assert (await client.get("/site-config")).json()["features"]["public_signup"] is True


@pytest.mark.asyncio
async def test_hung_runtime_read_cannot_exhaust_console_configuration_deadline(signup_client):
    client, store = signup_client
    cancelled = asyncio.Event()

    async def stuck_read(key):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    store.get_setting.side_effect = stuck_read
    init_runtime_settings(store)
    response = await asyncio.wait_for(client.get("/site-config"), timeout=2)

    assert response.status_code == 200
    assert response.json()["features"]["public_signup"] is False
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_concurrent_configuration_reads_share_one_policy_lookup(signup_client):
    """An expired policy TTL costs one store round-trip, not one per request."""
    client, store = signup_client
    reads = 0

    async def slow_read(key):
        nonlocal reads
        reads += 1
        await asyncio.sleep(0.05)
        return None

    store.get_setting.side_effect = slow_read
    init_runtime_settings(store)

    responses = await asyncio.gather(*(client.get("/site-config") for _ in range(8)))

    assert [r.json()["features"]["public_signup"] for r in responses] == [True] * 8
    assert reads == 1


@pytest.mark.asyncio
async def test_failed_policy_read_is_not_repeated_for_every_request(signup_client):
    """A store that is down costs one timeout per window, not one per request."""
    client, store = signup_client
    store.get_setting.side_effect = ConnectionError("store is down")
    init_runtime_settings(store)

    for _ in range(5):
        response = await client.get("/site-config")
        assert response.status_code == 200
        assert response.json()["features"]["public_signup"] is False

    assert (await client.post("/auth/signup", json=create_signup_request())).status_code == 403
    assert store.get_setting.await_count == 1
    store.create_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_hung_policy_read_stalls_only_the_first_window(signup_client):
    """Requests behind a hung store return promptly instead of queueing timeouts."""
    client, store = signup_client

    async def stuck_read(key):
        await asyncio.Event().wait()

    store.get_setting.side_effect = stuck_read
    init_runtime_settings(store)

    await asyncio.wait_for(client.get("/site-config"), timeout=2)
    started = asyncio.get_running_loop().time()
    for _ in range(3):
        response = await asyncio.wait_for(client.get("/site-config"), timeout=2)
        assert response.json()["features"]["public_signup"] is False
    # Three more requests must not cost three more one-second timeouts.
    assert asyncio.get_running_loop().time() - started < 1.0
    assert store.get_setting.await_count == 1
