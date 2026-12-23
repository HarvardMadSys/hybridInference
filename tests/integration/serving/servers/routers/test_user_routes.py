"""Integration tests for user routes.

Run with: make test-db
"""

import asyncio
import json

import pytest
from httpx import AsyncClient

# Import fixtures from conftest_auth
pytest_plugins = ["tests.fixtures.auth_backend"]

pytestmark = pytest.mark.dbtest

#: Stands in for the per-account key ceiling, so the tests that reach it stay
#: quick and do not depend on its production value.
_SMALL_CEILING = 3


class TestUserInfo:
    """Test user info endpoint."""

    @pytest.mark.asyncio
    async def test_get_user_me_success(self, auth_app_client: AsyncClient, test_user, auth_headers):
        """Test getting current user info."""
        response = await auth_app_client.get("/user/me", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == test_user["id"]
        assert data["email"] == test_user["email"].lower()  # Email is stored in lowercase
        assert data["user_name"] == test_user["user_name"]
        assert data["status"] == test_user["status"]
        assert data["email_verified"] == test_user["email_verified"]
        assert "password" not in data
        assert "password_hash" not in data

    @pytest.mark.asyncio
    async def test_get_user_me_without_auth(self, auth_app_client: AsyncClient):
        """Test getting user info without authentication fails."""
        response = await auth_app_client.get("/user/me")

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_get_user_me_invalid_token(self, auth_app_client: AsyncClient):
        """Test getting user info with invalid token fails."""
        headers = {"Authorization": "Bearer invalid-token"}
        response = await auth_app_client.get("/user/me", headers=headers)

        assert response.status_code == 401


class TestAPIKeyManagement:
    """Test API key management endpoints."""

    @pytest.mark.asyncio
    async def test_create_api_key_success(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_db_pools
    ):
        """Test creating API key."""
        response = await auth_app_client.post("/user/api-keys", headers=auth_headers)

        assert response.status_code == 201
        data = response.json()
        assert "api_key" in data
        assert data["api_key"].startswith("hyi-")  # Changed from sk-
        assert len(data["api_key"]) > 20
        assert "key_prefix" in data

        async with auth_db_pools.pool.acquire() as conn:
            audit_row = await conn.fetchrow(
                """
                SELECT action, details, success, actor_type, actor_id,
                       target_type, target_id
                FROM admin_audit_log
                WHERE target_user_id = $1 AND action = 'create_key'
                ORDER BY timestamp DESC
                LIMIT 1
                """,
                test_user["id"],
            )
        assert audit_row is not None
        assert audit_row["success"] is True
        details = audit_row["details"]
        if isinstance(details, str):
            details = json.loads(details)
        assert details["actor"] == "user"
        assert details["key_prefix"] == data["key_prefix"]
        assert data["api_key"] not in json.dumps(details)
        # The account acted on itself through its own session: a user actor
        # with its stable id, and the same account as the typed target.
        assert (audit_row["actor_type"], audit_row["actor_id"]) == ("user", test_user["id"])
        assert (audit_row["target_type"], audit_row["target_id"]) == ("user", test_user["id"])

    @pytest.mark.asyncio
    async def test_a_second_key_is_active_alongside_the_first(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        """An account may hold several keys; adding one leaves the existing key live."""
        response = await auth_app_client.post(
            "/user/api-keys", headers=auth_headers, json={"name": "  ci runner  "}
        )

        assert response.status_code == 201
        created = response.json()
        assert created["name"] == "ci runner"
        listed = (await auth_app_client.get("/user/api-keys/all", headers=auth_headers)).json()
        active = {key["key_prefix"]: key for key in listed["keys"] if key["status"] == "active"}
        assert set(active) == {test_user_with_key["key_prefix"], created["key_prefix"]}
        assert active[created["key_prefix"]]["name"] == "ci runner"

    def test_the_safety_ceiling_is_high_enough_not_to_be_a_product_limit(self):
        """The ceiling only stops runaway scripts; the console does not present it as a limit."""
        from serving.servers.routers import user_routes

        assert user_routes.MAX_ACTIVE_API_KEYS_PER_ACCOUNT >= 100

    @pytest.mark.asyncio
    async def test_the_key_past_the_safety_ceiling_is_refused(
        self, auth_app_client: AsyncClient, test_user, auth_headers, monkeypatch
    ):
        from serving.servers.routers import user_routes

        monkeypatch.setattr(user_routes, "MAX_ACTIVE_API_KEYS_PER_ACCOUNT", _SMALL_CEILING)
        for _ in range(_SMALL_CEILING):
            assert (
                await auth_app_client.post("/user/api-keys", headers=auth_headers)
            ).status_code == 201

        response = await auth_app_client.post("/user/api-keys", headers=auth_headers)

        assert response.status_code == 409
        assert str(_SMALL_CEILING) in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_a_revoked_key_frees_its_slot(
        self, auth_app_client: AsyncClient, test_user, auth_headers, monkeypatch
    ):
        from serving.servers.routers import user_routes

        monkeypatch.setattr(user_routes, "MAX_ACTIVE_API_KEYS_PER_ACCOUNT", _SMALL_CEILING)
        prefixes = [
            (await auth_app_client.post("/user/api-keys", headers=auth_headers)).json()[
                "key_prefix"
            ]
            for _ in range(_SMALL_CEILING)
        ]
        revoked = await auth_app_client.delete(
            f"/user/api-keys/{prefixes[0]}", headers=auth_headers
        )
        assert revoked.status_code == 200

        response = await auth_app_client.post("/user/api-keys", headers=auth_headers)

        assert response.status_code == 201

    @pytest.mark.asyncio
    async def test_a_new_key_takes_the_account_quota_not_the_role_default(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Every key spends one account quota, so a custom one is not reset by adding a key."""
        async with auth_db_pools.pool.acquire() as conn:
            # As an admin quota edit writes it: the account's record and its keys.
            await conn.execute(
                "UPDATE api_keys SET quota_daily_cost_usd = 3.5 WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )
            await conn.execute(
                "UPDATE account_quotas SET quota_daily_cost_usd = 3.5 WHERE user_id = $1",
                test_user_with_key["id"],
            )

        created = (await auth_app_client.post("/user/api-keys", headers=auth_headers)).json()

        async with auth_db_pools.pool.acquire() as conn:
            quota = await conn.fetchval(
                "SELECT quota_daily_cost_usd FROM api_keys WHERE key_prefix = $1",
                created["key_prefix"],
            )
        assert float(quota) == 3.5

    @pytest.mark.asyncio
    async def test_list_api_keys_no_key(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Test listing API keys when user has no key."""
        response = await auth_app_client.get("/user/api-keys/all", headers=auth_headers)

        assert response.status_code == 200
        assert response.json() == {"keys": []}

    @pytest.mark.asyncio
    async def test_list_api_keys_success(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Test listing active and revoked API key records."""
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE api_keys
                SET status = 'revoked'
                WHERE key_prefix = $1
                """,
                test_user_with_key["key_prefix"],
            )

        response = await auth_app_client.post("/user/api-keys", headers=auth_headers)
        assert response.status_code == 201

        response = await auth_app_client.get("/user/api-keys/all", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert len(data["keys"]) == 2
        assert data["keys"][0]["status"] == "active"
        assert data["keys"][1]["status"] == "revoked"
        assert "api_key" not in data["keys"][1]
        assert "key_masked" in data["keys"][0]
        assert "*" in data["keys"][0]["key_masked"]

    @pytest.mark.asyncio
    async def test_a_saved_key_is_masked_in_the_listing_and_revealed_on_request(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """The listing never carries the full key; the reveal route shows it.

        The plaintext round-trips through the stored ciphertext
        (``encrypt`` at create time -> DB -> ``decrypt`` at reveal time).
        """
        create = await auth_app_client.post("/user/api-keys", headers=auth_headers)
        assert create.status_code == 201
        created = create.json()

        response = await auth_app_client.get("/user/api-keys/all", headers=auth_headers)
        assert response.status_code == 200
        keys = response.json()["keys"]
        assert len(keys) == 1
        assert keys[0]["status"] == "active"
        assert "api_key" not in keys[0]
        assert keys[0]["revealable"] is True
        assert created["api_key"] not in response.text

        revealed = await auth_app_client.post(
            f"/user/api-keys/{created['key_prefix']}/reveal", headers=auth_headers
        )
        assert revealed.status_code == 200
        assert revealed.json() == {
            "key_prefix": created["key_prefix"],
            "api_key": created["api_key"],
        }

    @pytest.mark.asyncio
    async def test_list_api_keys_reveals_revoked_key_without_restoring_auth(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        """An owner can recover a revoked key's value, not authenticate with it."""
        from serving.servers.auth import hash_api_key
        from tests.fixtures.auth_helpers import login_and_get_auth_headers, seed_test_user

        store, _, _, _ = auth_backend
        create = await auth_app_client.post("/user/api-keys", headers=auth_headers)
        assert create.status_code == 201
        created = create.json()
        key_hash = hash_api_key(created["api_key"])
        assert await store.get_auth_context_by_key_hash(key_hash) is not None

        revoke = await auth_app_client.delete(
            f"/user/api-keys/{created['key_prefix']}", headers=auth_headers
        )
        assert revoke.status_code == 200
        assert await store.get_auth_context_by_key_hash(key_hash) is None

        response = await auth_app_client.get("/user/api-keys/all", headers=auth_headers)
        assert response.status_code == 200
        keys = response.json()["keys"]
        assert len(keys) == 1
        assert keys[0]["status"] == "revoked"
        assert "api_key" not in keys[0]
        assert keys[0]["revealable"] is True
        assert "*" in keys[0]["key_masked"]
        revealed = await auth_app_client.post(
            f"/user/api-keys/{created['key_prefix']}/reveal", headers=auth_headers
        )
        assert revealed.json()["api_key"] == created["api_key"]
        assert await store.get_auth_context_by_key_hash(key_hash) is None

        # Listing is session-authenticated and scoped to the owner, including
        # when the saved secret belongs to a key that has been revoked.
        assert (await auth_app_client.get("/user/api-keys/all")).status_code == 401
        reveal_path = f"/user/api-keys/{created['key_prefix']}/reveal"
        assert (await auth_app_client.post(reveal_path)).status_code == 401
        other = await seed_test_user(store, id="other-key-owner", email="other-owner@example.com")
        other_headers = await login_and_get_auth_headers(
            auth_app_client, email=other["email"], password=other["password"]
        )
        other_list = await auth_app_client.get("/user/api-keys/all", headers=other_headers)
        assert other_list.status_code == 200
        assert other_list.json()["keys"] == []
        other_reveal = await auth_app_client.post(
            f"/user/api-keys/{created['key_prefix']}/reveal", headers=other_headers
        )
        assert other_reveal.status_code == 404

    @pytest.mark.asyncio
    async def test_list_api_keys_legacy_key_masked(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        """A legacy active key (``api_key_encrypted`` NULL) stays masked."""
        response = await auth_app_client.get("/user/api-keys/all", headers=auth_headers)
        assert response.status_code == 200
        keys = response.json()["keys"]
        assert len(keys) == 1
        assert keys[0]["status"] == "active"
        assert "api_key" not in keys[0]
        assert keys[0]["revealable"] is False
        assert "*" in keys[0]["key_masked"]

    @pytest.mark.asyncio
    async def test_delete_api_key_revokes_active_key(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Test deleting an API key revokes the active key."""
        response = await auth_app_client.delete(
            f"/user/api-keys/{test_user_with_key['key_prefix']}",
            headers=auth_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["key_prefix"] == test_user_with_key["key_prefix"]
        assert data["status"] == "revoked"

        async with auth_db_pools.pool.acquire() as conn:
            key_row = await conn.fetchrow(
                "SELECT status FROM api_keys WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )
            audit_count = await conn.fetchval(
                """
                SELECT count(*) FROM admin_audit_log
                WHERE action = 'revoke_key' AND success
                  AND target_user_id = $1 AND actor_id = target_user_id
                  AND details->>'key_prefix' = $2
                """,
                test_user_with_key["id"],
                test_user_with_key["key_prefix"],
            )
        assert key_row["status"] == "revoked"
        assert audit_count == 1

    @pytest.mark.asyncio
    async def test_delete_api_key_invalidates_auth_cache(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_backend
    ):
        """Regression: revoking a key via DELETE must clear the auth cache.

        Before the fix, delete_api_key used db_pools.pool directly, bypassing
        CachedOperationalStore. The 30s auth cache entry remained valid after
        revocation, allowing the key to still pass authentication.
        """
        from serving.servers.auth import hash_api_key

        operational_store, _, _, _ = auth_backend
        key_hash = hash_api_key(test_user_with_key["api_key"])

        # Warm the cache with the active key's auth context
        ctx_before = await operational_store.get_auth_context_by_key_hash(key_hash)
        assert ctx_before is not None, "Key should be active and cacheable before revoke"

        # Revoke via the user self-service endpoint
        response = await auth_app_client.delete(
            f"/user/api-keys/{test_user_with_key['key_prefix']}",
            headers=auth_headers,
        )
        assert response.status_code == 200

        # Cache must be cleared: subsequent lookup should return None
        ctx_after = await operational_store.get_auth_context_by_key_hash(key_hash)
        assert ctx_after is None, "Auth cache must be invalidated after key revocation"

    @pytest.mark.asyncio
    async def test_removing_a_revoked_key_invalidates_the_audit_cache(
        self,
        auth_app_client: AsyncClient,
        test_user_with_key,
        auth_headers,
        auth_backend,
        auth_db_pools,
    ):
        """Removing a revoked key must not leave it still naming its owner.

        ``get_key_owner_for_audit`` caches rows the auth lookups never did — a
        revoked key among them — so this branch has to evict them too. Without
        that, an ``ip_blocked`` row keeps naming the former owner of a key the
        database no longer holds, for the rest of the TTL.
        """
        from serving.servers.auth import hash_api_key

        operational_store, _, _, _ = auth_backend
        key_hash = hash_api_key(test_user_with_key["api_key"])

        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET status = 'revoked' WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )

        warmed = await operational_store.get_key_owner_for_audit(key_hash)
        assert warmed is not None, "a revoked key is exactly what this lookup answers for"
        assert warmed["key_status"] == "revoked"

        response = await auth_app_client.delete(
            f"/user/api-keys/{test_user_with_key['key_prefix']}",
            headers=auth_headers,
        )
        assert response.status_code == 200
        assert response.json()["status"] == "deleted"

        assert await operational_store.get_key_owner_for_audit(key_hash) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "expected_status"), [("revoke_key", "revoked"), ("delete_key", None)]
    )
    async def test_key_change_is_visible_before_a_failed_audit(
        self,
        auth_app_client,
        test_user_with_key,
        auth_headers,
        auth_backend,
        monkeypatch,
        action,
        expected_status,
    ):
        """An audit outage cannot leave old entries in any of the three identity caches."""
        from serving.servers.auth import hash_api_key

        store, _, pools, _ = auth_backend
        prefix = test_user_with_key["key_prefix"]
        key_hash = hash_api_key(test_user_with_key["api_key"])
        if action == "delete_key":
            await pools.pool.execute(
                "UPDATE api_keys SET status = 'revoked' WHERE key_hash = $1", key_hash
            )
        else:
            assert await store.get_auth_context_by_key_hash(key_hash) is not None
            assert await store.get_auth_context_lightweight(key_hash) is not None
        owner = await store.get_key_owner_for_audit(key_hash)
        assert owner["key_status"] == ("active" if action == "revoke_key" else "revoked")

        async def fail_audit(**kwargs):
            # Check inside the audit call so clearing in an outer finally would fail too.
            assert kwargs["action"] == action
            assert await store.get_auth_context_by_key_hash(key_hash) is None
            assert await store.get_auth_context_lightweight(key_hash) is None
            owner = await store.get_key_owner_for_audit(key_hash)
            assert (owner["key_status"] if owner else None) == expected_status
            raise RuntimeError("audit unavailable")

        monkeypatch.setattr(store, "log_admin_action", fail_audit)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            await auth_app_client.delete(f"/user/api-keys/{prefix}", headers=auth_headers)
        assert (
            await pools.pool.fetchval("SELECT status FROM api_keys WHERE key_hash = $1", key_hash)
            == expected_status
        )

    @pytest.mark.asyncio
    async def test_removing_a_revoked_key_waits_for_a_concurrent_quota_cut(
        self, auth_app_client, test_user_with_key, auth_headers, auth_db_pools
    ):
        """A pending monthly cap must protect the last key when the delete reaches it."""
        from serving.storage.postgres_operational import _lock_account_keys

        pool = auth_db_pools.pool
        prefix = test_user_with_key["key_prefix"]
        await pool.execute("UPDATE api_keys SET status = 'revoked' WHERE key_prefix = $1", prefix)
        # Release the transaction's lock before joining the task that needs it.
        async with (
            asyncio.timeout(10),
            asyncio.TaskGroup() as tasks,
            pool.acquire() as conn,
            conn.transaction(),
        ):
            await _lock_account_keys(conn, test_user_with_key["id"])
            removal = tasks.create_task(
                auth_app_client.delete(f"/user/api-keys/{prefix}", headers=auth_headers)
            )
            # Change the quota only once PostgreSQL sees the delete waiting for this lock.
            while not await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            ):
                assert not removal.done(), "delete finished without taking the account lock"
            await conn.execute(
                "UPDATE api_keys SET quota_monthly_cost_usd = 5 WHERE key_prefix = $1",
                prefix,
            )

        assert removal.result().status_code == 409
        assert (
            await pool.fetchval(
                "SELECT quota_monthly_cost_usd FROM api_keys WHERE key_prefix = $1", prefix
            )
            == 5
        )

    @pytest.mark.asyncio
    async def test_delete_api_key_not_found(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Test deleting an API key that does not belong to the user."""
        response = await auth_app_client.delete("/user/api-keys/hyi-missing", headers=auth_headers)

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_api_key_removes_revoked_key(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Test deleting an already-revoked API key removes it."""
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET status = 'revoked' WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )

        response = await auth_app_client.delete(
            f"/user/api-keys/{test_user_with_key['key_prefix']}",
            headers=auth_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["key_prefix"] == test_user_with_key["key_prefix"]
        assert data["status"] == "deleted"

        async with auth_db_pools.pool.acquire() as conn:
            key_row = await conn.fetchrow(
                "SELECT status FROM api_keys WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )
        assert key_row is None

    @pytest.mark.asyncio
    async def test_revoking_every_key_does_not_lift_an_admin_cut(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """A key made after every key was revoked keeps the account's cut and monthly cap."""
        prefix = test_user_with_key["key_prefix"]
        async with auth_db_pools.pool.acquire() as conn:
            # As an admin quota edit writes it: the account's record and its keys.
            await conn.execute(
                "UPDATE api_keys SET quota_daily_cost_usd = 2, quota_monthly_cost_usd = 20 "
                "WHERE key_prefix = $1",
                prefix,
            )
            await conn.execute(
                "UPDATE account_quotas SET quota_daily_cost_usd = 2, quota_monthly_cost_usd = 20 "
                "WHERE user_id = $1",
                test_user_with_key["id"],
            )
        revoked = await auth_app_client.delete(f"/user/api-keys/{prefix}", headers=auth_headers)
        assert revoked.json()["status"] == "revoked"

        created = (await auth_app_client.post("/user/api-keys", headers=auth_headers)).json()

        async with auth_db_pools.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT quota_daily_cost_usd, quota_monthly_cost_usd FROM api_keys "
                "WHERE key_prefix = $1",
                created["key_prefix"],
            )
        assert (float(row["quota_daily_cost_usd"]), float(row["quota_monthly_cost_usd"])) == (
            2.0,
            20.0,
        )

    @pytest.mark.asyncio
    async def test_the_revoked_key_holding_a_cut_is_kept_while_no_key_is_live(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Removing it would let the next key start without the cut."""
        prefix = test_user_with_key["key_prefix"]
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET status = 'revoked', quota_daily_cost_usd = 2 "
                "WHERE key_prefix = $1",
                prefix,
            )

        refused = await auth_app_client.delete(f"/user/api-keys/{prefix}", headers=auth_headers)

        assert refused.status_code == 409
        assert "Create a new key first" in refused.json()["detail"]
        created = await auth_app_client.post("/user/api-keys", headers=auth_headers)
        assert created.status_code == 201
        removed = await auth_app_client.delete(f"/user/api-keys/{prefix}", headers=auth_headers)
        assert removed.status_code == 200
        assert removed.json()["status"] == "deleted"

    @pytest.mark.asyncio
    async def test_regenerate_api_key_success(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Test regenerating API key."""
        old_key_prefix = test_user_with_key["key_prefix"]

        response = await auth_app_client.post(
            f"/user/api-keys/{old_key_prefix}/regenerate", headers=auth_headers
        )

        assert response.status_code == 200
        data = response.json()
        assert "api_key" in data  # Changed from new_api_key
        assert "old_key_prefix" in data
        assert data["old_key_prefix"] == old_key_prefix
        assert data["api_key"].startswith("hyi-")  # Changed from new_api_key
        assert data["api_key"] != test_user_with_key["api_key"]  # Changed from new_api_key

        async with auth_db_pools.pool.acquire() as conn:
            audit_row = await conn.fetchrow(
                """
                SELECT action, details, success
                FROM admin_audit_log
                WHERE target_user_id = $1 AND action = 'regenerate_key'
                ORDER BY timestamp DESC
                LIMIT 1
                """,
                test_user_with_key["id"],
            )
        assert audit_row is not None
        assert audit_row["success"] is True
        details = audit_row["details"]
        if isinstance(details, str):
            details = json.loads(details)
        assert details["actor"] == "user"
        assert details["old_key_prefix"] == old_key_prefix
        assert details["new_key_prefix"] == data["key_prefix"]
        assert data["api_key"] not in json.dumps(details)

    @pytest.mark.asyncio
    async def test_regenerating_one_key_leaves_the_others_live(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        second = (
            await auth_app_client.post(
                "/user/api-keys", headers=auth_headers, json={"name": "nightly"}
            )
        ).json()

        response = await auth_app_client.post(
            f"/user/api-keys/{second['key_prefix']}/regenerate", headers=auth_headers
        )

        assert response.status_code == 200
        rotated = response.json()
        assert rotated["old_key_prefix"] == second["key_prefix"]
        keys = {
            key["key_prefix"]: key
            for key in (
                await auth_app_client.get("/user/api-keys/all", headers=auth_headers)
            ).json()["keys"]
        }
        assert keys[test_user_with_key["key_prefix"]]["status"] == "active"
        # The same key with a new secret: the old prefix is gone, not revoked.
        assert second["key_prefix"] not in keys
        assert keys[rotated["key_prefix"]]["status"] == "active"
        assert keys[rotated["key_prefix"]]["name"] == "nightly"

    @pytest.mark.asyncio
    async def test_regenerating_a_key_keeps_the_account_quota(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """A custom quota is the account's; rotating a key must not reset it to the role default."""
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET quota_daily_cost_usd = 7.25 WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )

        rotated = (
            await auth_app_client.post(
                f"/user/api-keys/{test_user_with_key['key_prefix']}/regenerate",
                headers=auth_headers,
            )
        ).json()

        async with auth_db_pools.pool.acquire() as conn:
            quota = await conn.fetchval(
                "SELECT quota_daily_cost_usd FROM api_keys WHERE key_prefix = $1",
                rotated["key_prefix"],
            )
        assert float(quota) == 7.25

    @pytest.mark.asyncio
    async def test_regenerating_a_revoked_or_unknown_key_is_not_found(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET status = 'revoked' WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )

        for prefix in (test_user_with_key["key_prefix"], "hyi-missing"):
            response = await auth_app_client.post(
                f"/user/api-keys/{prefix}/regenerate", headers=auth_headers
            )
            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_rename_sets_and_clears_a_keys_name(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        prefix = test_user_with_key["key_prefix"]

        renamed = await auth_app_client.patch(
            f"/user/api-keys/{prefix}", headers=auth_headers, json={"name": " laptop "}
        )
        assert renamed.status_code == 200
        assert renamed.json() == {
            "key_prefix": prefix,
            "name": "laptop",
            "budget_daily_usd": None,
            "budget_monthly_usd": None,
            "allowed_models": None,
        }

        cleared = await auth_app_client.patch(
            f"/user/api-keys/{prefix}", headers=auth_headers, json={"name": "   "}
        )
        assert cleared.json()["name"] is None
        listed = (await auth_app_client.get("/user/api-keys/all", headers=auth_headers)).json()
        assert listed["keys"][0]["name"] is None

    @pytest.mark.asyncio
    async def test_rename_rejects_an_overlong_name(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        response = await auth_app_client.patch(
            f"/user/api-keys/{test_user_with_key['key_prefix']}",
            headers=auth_headers,
            json={"name": "x" * 65},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_rename_of_a_revoked_or_unknown_key_is_not_found(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                "UPDATE api_keys SET status = 'revoked' WHERE key_prefix = $1",
                test_user_with_key["key_prefix"],
            )

        for prefix in (test_user_with_key["key_prefix"], "hyi-missing"):
            response = await auth_app_client.patch(
                f"/user/api-keys/{prefix}", headers=auth_headers, json={"name": "x"}
            )
            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_regenerate_api_key_transaction(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_backend
    ):
        """Test that regenerate uses transaction (old key revoked, new key created)."""
        operational_store, _, _, _ = auth_backend

        # Regenerate
        response = await auth_app_client.post(
            f"/user/api-keys/{test_user_with_key['key_prefix']}/regenerate", headers=auth_headers
        )
        assert response.status_code == 200

        # Verify via store: the user should still have exactly one active key
        has_active = await operational_store.check_active_key_exists(test_user_with_key["id"])
        assert has_active, "User should have exactly one active key after regeneration"


class TestUsageStatistics:
    """Test usage statistics endpoint."""

    @pytest.mark.asyncio
    async def test_get_usage_success(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        """Test getting usage statistics."""
        response = await auth_app_client.get("/user/usage", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        # Check nested structure
        assert "usage" in data
        assert "quota" in data
        assert "period" in data
        # Check usage fields
        assert "requests" in data["usage"]
        assert "cost_usd" in data["usage"]
        assert isinstance(data["usage"]["requests"], int)
        assert isinstance(data["usage"]["cost_usd"], int | float)
        # Check quota fields
        assert "daily_limit_usd" in data["quota"]
        assert "remaining_today_usd" in data["quota"]
        assert "reset_at" in data["quota"]
        assert data["quota"]["reset_timezone"] == "UTC"
        # An overlay-less deployment has no support address. Site-specific
        # tests cover the configured identity separately.
        assert data["quota"]["contact_email"] == ""

    @pytest.mark.asyncio
    async def test_get_usage_with_data(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_backend
    ):
        """Test getting usage statistics with actual usage data."""
        _, log_store, _, _ = auth_backend

        # Insert usage rows via log store
        for i in range(2):
            await log_store.log_request(
                request_id=f"req-usage-{test_user_with_key['id']}-{i}",
                model_id="test-model",
                provider="test-provider",
                prompt="test",
                response="test",
                usage={
                    "prompt_tokens": 100 + i * 100,
                    "completion_tokens": 50 + i * 30,
                    "cache_read_tokens": 40 + i * 10,
                    "cache_write_tokens": 20,
                    "reasoning_tokens": 7 + i,
                },
                latency_ms=100,
                status_code=200,
                metadata={"user_id": test_user_with_key["id"]},
                pricing={"prompt": "0.0001", "completion": "0.0001"},
            )

        # Flush buffered writes when the log store supports it.
        if hasattr(log_store, "flush"):
            await log_store.flush()

        response = await auth_app_client.get("/user/usage?period=all", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        assert data["usage"]["requests"] >= 2
        assert data["usage"]["cost_usd"] > 0
        # i=0: 100/50, i=1: 200/80 → totals 300 / 130
        assert data["usage"]["prompt_tokens"] >= 300
        assert data["usage"]["completion_tokens"] >= 130
        # i=0: 40/20/7, i=1: 50/20/8 → totals 90 / 40 / 15
        assert data["usage"]["cache_read_tokens"] >= 90
        assert data["usage"]["cache_write_tokens"] >= 40
        assert data["usage"]["reasoning_tokens"] >= 15
        assert data["usage"]["reasoning_tokens_known_requests"] >= 2

    @pytest.mark.asyncio
    async def test_get_usage_defaults_new_token_fields(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers
    ):
        """No logged usage: cache counts read 0, and reasoning reads unknown, not 0.

        A reasoning sum over rows that reported none is not a measured 0; the
        dashboard shows it as not reported.
        """
        response = await auth_app_client.get("/user/usage?period=today", headers=auth_headers)

        assert response.status_code == 200
        usage = response.json()["usage"]
        for field in ("cache_read_tokens", "cache_write_tokens"):
            assert usage[field] == 0
        assert usage["reasoning_tokens"] is None
        assert usage["reasoning_tokens_known_requests"] == 0


class TestRecentRequests:
    """Test recent request listing endpoint."""

    @pytest.mark.asyncio
    async def test_recent_requests_filters_by_model(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """Test model_id filtering supports case-insensitive partial matching."""
        model_a = f"gpt-4o-mini-{test_user_with_key['id']}"
        model_b = f"claude-sonnet-{test_user_with_key['id']}"
        request_id_a = f"req-recent-{test_user_with_key['id']}-a"
        request_id_b = f"req-recent-{test_user_with_key['id']}-b"

        async with auth_db_pools.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO api_logs (
                    request_id, model_id, provider, user_id, status_code
                )
                VALUES
                    ($1, $2, 'test-provider', $3, 200),
                    ($4, $5, 'test-provider', $3, 200)
                """,
                request_id_a,
                model_a,
                test_user_with_key["id"],
                request_id_b,
                model_b,
            )

        response = await auth_app_client.get(
            "/user/recent-requests?model_id=4O-MINI",
            headers=auth_headers,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert [request["request_id"] for request in data["requests"]] == [request_id_a]
        assert data["requests"][0]["model_id"] == model_a

    @pytest.mark.asyncio
    async def test_recent_requests_surfaces_minimax_cached_tokens(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_app_services
    ):
        """Nested MiniMax cache usage must surface as cache_read_tokens in recent requests."""
        request_id = f"req-recent-minimax-cache-{test_user_with_key['id']}"

        await auth_app_services.log_store.log_request(
            request_id=request_id,
            model_id="minimax-m2.7",
            provider="minimax",
            prompt=[{"role": "user", "content": "hi"}],
            response=None,
            usage={
                "prompt_tokens": 200,
                "completion_tokens": 12,
                "total_tokens": 212,
                "input_tokens_details": {"cached_tokens": 80},
            },
            latency_ms=123,
            status_code=200,
            metadata={"user_id": test_user_with_key["id"]},
        )

        response = await auth_app_client.get("/user/recent-requests", headers=auth_headers)

        assert response.status_code == 200
        data = response.json()
        matching = [request for request in data["requests"] if request["request_id"] == request_id]
        assert len(matching) == 1
        assert matching[0]["cache_read_tokens"] == 80

    @pytest.mark.asyncio
    async def test_recent_requests_scrub_a_stored_error_whole(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """A user sees all of a stored error scrubbed, and no host in it.

        The host before ``timed out`` ends 2000 characters into the upstream's
        message, where the scrubber once stopped reading, and was shown.
        """
        lead = "Upstream said: the request failed. "
        host = "Connection to engine-a"
        message = (
            lead + " " * (2000 - len(lead) - len(host)) + host + " timed out (connect timeout=10)"
        )

        shown = await _shown_error(
            auth_app_client,
            auth_headers,
            auth_db_pools,
            test_user_with_key["id"],
            error=f"ClientPayloadError: Response payload is not completed | upstream_body={message}",
            status_code=504,
        )

        assert shown == lead + "Connection to timed out (connect timeout=10)"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("before", "after", "shown"),
        [
            pytest.param(
                "Connection to engine-a",
                " timed out (connect timeout=10) and more",
                "Upstream said: the request",
                id="a host before timed out",
            ),
            pytest.param(
                "Connect call failed ('gpu-node-7', 8000",
                ", 0, 0) and more",
                "Upstream said: the request failed. Connect",
                id="a socket address",
            ),
            pytest.param(
                "You exceeded your current quo",
                "ta, please check your plan.",
                "Upstream said: the request failed. You",
                id="a quota phrase",
            ),
        ],
    )
    async def test_recent_requests_show_none_of_what_a_stored_errors_cut_fell_in(
        self,
        auth_app_client: AsyncClient,
        test_user_with_key,
        auth_headers,
        auth_db_pools,
        before,
        after,
        shown,
    ):
        """A stored error its writer cut loses the words the cut leaves in doubt.

        ``format_exception_for_db`` keeps the start of a long error and marks
        where it cut it, wherever the length falls. Read as a whole message, the
        row showed the host before a ``timed out`` the cut dropped, the host of a
        socket address it left open and the words of a quota phrase it split, all
        of which the live answer hides. The row now ends four words before the cut.
        """
        import aiohttp

        from serving.utils.errors import TRUNCATED_SUFFIX, format_exception_for_db

        stored = "ClientPayloadError: Response payload is not completed | upstream_body="
        kept = len(format_exception_for_db(ValueError("x" * 8000))) - len(TRUNCATED_SUFFIX)
        lead = "Upstream said: the request failed. "
        answer = aiohttp.ClientPayloadError("Response payload is not completed")
        answer.error_body = (  # type: ignore[attr-defined]
            lead + " " * (kept - len(stored) - len(lead) - len(before)) + before + after
        )
        error = format_exception_for_db(answer)
        assert error.endswith(before + TRUNCATED_SUFFIX)

        assert (
            await _shown_error(
                auth_app_client,
                auth_headers,
                auth_db_pools,
                test_user_with_key["id"],
                error=error,
                status_code=502,
            )
            == shown
        )

    @pytest.mark.asyncio
    async def test_recent_requests_show_a_deeply_nested_error_as_text(
        self, auth_app_client: AsyncClient, test_user_with_key, auth_headers, auth_db_pools
    ):
        """An upstream body nested deeper than the JSON parser goes is read as text.

        The parser raised ``RecursionError`` for it, and the user's whole request
        log answered 500. A row is read as stored: the gateway keeps at most 4096
        characters of an error, which nest too deep for the parser on Python
        3.11, and a row stored before errors were bounded can be longer.
        """
        shown = await _shown_error(
            auth_app_client,
            auth_headers,
            auth_db_pools,
            test_user_with_key["id"],
            error="ClientPayloadError: Response payload is not completed | upstream_body="
            + "[" * 20_000,
            status_code=502,
        )

        assert shown == "[" * 499 + "…"


async def _shown_error(
    client: AsyncClient, headers, db_pools, user_id: str, *, error: str, status_code: int
) -> str | None:
    """Log a failed request of *user_id* with *error*; return what their request log shows."""
    request_id = f"req-recent-error-{user_id}"
    async with db_pools.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO api_logs (request_id, model_id, provider, user_id, status_code, error) "
            "VALUES ($1, 'test-model', 'test-provider', $2, $3, $4)",
            request_id,
            user_id,
            status_code,
            error,
        )

    response = await client.get("/user/recent-requests", headers=headers)

    assert response.status_code == 200
    (row,) = [row for row in response.json()["requests"] if row["request_id"] == request_id]
    return row["error"]


class TestUserProfile:
    """Test user profile update endpoint."""

    @pytest.mark.asyncio
    async def test_update_profile_success(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Test updating user profile."""
        new_name = "Updated Name"

        response = await auth_app_client.patch(
            "/user/profile", headers=auth_headers, json={"user_name": new_name}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["user_name"] == new_name

    @pytest.mark.asyncio
    async def test_an_updated_profile_describes_the_account_as_me_does(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        chosen = await auth_app_client.put(
            "/user/preferences/locale", headers=auth_headers, json={"locale": "zh-CN"}
        )
        assert chosen.status_code == 200, chosen.text

        updated = await auth_app_client.patch(
            "/user/profile", headers=auth_headers, json={"user_name": "Updated Name"}
        )
        me = await auth_app_client.get("/user/me", headers=auth_headers)

        assert updated.json()["locale"]["value"] == "zh-CN"
        assert updated.json() == me.json()

    @pytest.mark.asyncio
    async def test_update_profile_empty_update(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Test updating profile with no changes."""
        response = await auth_app_client.patch("/user/profile", headers=auth_headers, json={})

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_update_profile_blank_username(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Test updating profile with a blank username fails."""
        response = await auth_app_client.patch(
            "/user/profile", headers=auth_headers, json={"user_name": "  "}
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user_name",
        [
            "ev\x00il",
            "ev\nil",
            "a\r\nb",
            "x\x1b[31my",
            "a\x7fb",
            "a\u2028b",
            "a\u202eb",
            "\x01\x02",
        ],
        ids=["nul", "lf", "crlf", "esc", "del", "line separator", "rlo", "only controls"],
    )
    async def test_update_profile_username_with_a_control_character(
        self, auth_app_client: AsyncClient, test_user, auth_headers, user_name
    ):
        """A name with a control character is refused, and the stored name stays.

        A NUL used to reach PostgreSQL, which cannot store it: a 500.
        """
        response = await auth_app_client.patch(
            "/user/profile", headers=auth_headers, json={"user_name": user_name}
        )

        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "user_name"]
        me = await auth_app_client.get("/user/me", headers=auth_headers)
        assert me.json()["user_name"] == test_user["user_name"]

    @pytest.mark.asyncio
    async def test_update_profile_keeps_the_spaces_and_joiners_of_real_names(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        """Full-width and no-break spaces and the zero-width joiners are not controls."""
        for name in ("山田\u3000太郎", "Jean\xa0Dupont", "می\u200cخواهم"):  # noqa: RUF001
            response = await auth_app_client.patch(
                "/user/profile", headers=auth_headers, json={"user_name": name}
            )

            assert response.status_code == 200, response.text
            assert response.json()["user_name"] == name


class TestLLMProberLayout:
    """Test llm-prober layout preference endpoints."""

    @pytest.mark.asyncio
    async def test_get_llm_prober_layout_defaults(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        response = await auth_app_client.get(
            "/user/preferences/llm-prober-layout",
            headers=auth_headers,
        )

        assert response.status_code == 200
        assert response.json() == {
            "layout": {"direct_models": [], "direct_providers": {}, "e2e_models": []}
        }

    @pytest.mark.asyncio
    async def test_update_and_reset_llm_prober_layout(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        operational_store, _, _, _ = auth_backend
        layout = {
            "direct_models": ["glm-4.7", "glm-5", "qwen3-coder-30b"],
            "direct_providers": {
                "glm-4.7": ["glm-4.7::ollama::ollama-com", "glm-4.7::zai::api-z-ai"],
                "minimax-m2.7": ["a", "b", "c"],
            },
            "e2e_models": ["glm-4.7-flash", "minimax-m2.7"],
        }

        update_response = await auth_app_client.put(
            "/user/preferences/llm-prober-layout",
            headers=auth_headers,
            json=layout,
        )

        assert update_response.status_code == 200
        assert update_response.json() == {"layout": layout}

        fetch_response = await auth_app_client.get(
            "/user/preferences/llm-prober-layout",
            headers=auth_headers,
        )
        assert fetch_response.status_code == 200
        assert fetch_response.json() == {"layout": layout}

        # Verify preferences stored correctly via store
        prefs = await operational_store.get_user_preferences(test_user["id"])
        assert prefs.get("llm_prober_layout") == layout

        reset_response = await auth_app_client.delete(
            "/user/preferences/llm-prober-layout",
            headers=auth_headers,
        )
        assert reset_response.status_code == 200
        assert reset_response.json() == {
            "layout": {"direct_models": [], "direct_providers": {}, "e2e_models": []}
        }

    @pytest.mark.asyncio
    async def test_a_layout_too_large_to_store_is_refused(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        operational_store, _, _, _ = auth_backend
        saved = {"direct_models": ["glm-4.7"], "direct_providers": {}, "e2e_models": []}
        assert (
            await auth_app_client.put(
                "/user/preferences/llm-prober-layout", headers=auth_headers, json=saved
            )
        ).status_code == 200
        # Within every element bound, over the document's: 200 names of 100 bytes.
        oversized = {
            "direct_models": [f"{i:0100d}" for i in range(200)],
            "direct_providers": {},
            "e2e_models": [],
        }

        response = await auth_app_client.put(
            "/user/preferences/llm-prober-layout", headers=auth_headers, json=oversized
        )

        assert response.status_code == 413
        prefs = await operational_store.get_user_preferences(test_user["id"])
        assert prefs["llm_prober_layout"] == saved

    @pytest.mark.asyncio
    async def test_a_layout_the_database_cannot_store_is_a_400(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        """A NUL in a name is a 400 that says why, and the saved layout stays.

        The layout is stored as jsonb, which refuses the escape a NUL becomes
        there: the request used to fail with a 500.
        """
        operational_store, _, _, _ = auth_backend
        saved = {"direct_models": ["glm-4.7"], "direct_providers": {}, "e2e_models": []}
        assert (
            await auth_app_client.put(
                "/user/preferences/llm-prober-layout", headers=auth_headers, json=saved
            )
        ).status_code == 200

        response = await auth_app_client.put(
            "/user/preferences/llm-prober-layout",
            headers=auth_headers,
            json={"direct_models": ["glm\x00-4.7"], "direct_providers": {}, "e2e_models": []},
        )

        assert response.status_code == 400, response.text
        assert "cannot be stored" in response.json()["detail"]
        prefs = await operational_store.get_user_preferences(test_user["id"])
        assert prefs["llm_prober_layout"] == saved


class TestLocalePreference:
    """The account's interface language, through /user/me and its PUT."""

    @pytest.mark.asyncio
    async def test_me_reports_no_language_until_one_is_chosen(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        response = await auth_app_client.get("/user/me", headers=auth_headers)

        assert response.status_code == 200
        assert response.json()["locale"] is None

    @pytest.mark.asyncio
    async def test_choose_then_read_back_newest_wins(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        operational_store, _, _, _ = auth_backend

        chosen = await auth_app_client.put(
            "/user/preferences/locale", headers=auth_headers, json={"locale": "zh-CN"}
        )
        assert chosen.status_code == 200
        assert chosen.json()["value"] == "zh-CN"

        me = await auth_app_client.get("/user/me", headers=auth_headers)
        assert me.json()["locale"] == chosen.json()

        # A choice carried in from before is older than the stored one: kept out.
        older = await auth_app_client.put(
            "/user/preferences/locale",
            headers=auth_headers,
            json={"locale": "en", "chosen_at": "2020-01-01T00:00:00Z"},
        )
        assert older.status_code == 200
        assert older.json() == chosen.json()

        prefs = await operational_store.get_user_preferences(test_user["id"])
        assert prefs["locale"]["value"] == "zh-CN"

    @pytest.mark.asyncio
    async def test_unsupported_language_is_refused(
        self, auth_app_client: AsyncClient, test_user, auth_headers
    ):
        response = await auth_app_client.put(
            "/user/preferences/locale", headers=auth_headers, json={"locale": "fr"}
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_requires_authentication(self, auth_app_client: AsyncClient):
        response = await auth_app_client.put("/user/preferences/locale", json={"locale": "en"})
        assert response.status_code == 401


class TestConcurrentAPIKeyCreation:
    """Concurrent key creation against the per-account cap."""

    @pytest.mark.asyncio
    async def test_concurrent_creates_never_pass_the_cap(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend, monkeypatch
    ):
        """The count and the insert are serialized per account, so a race cannot overfill it."""
        import asyncio

        from serving.servers.routers import user_routes

        monkeypatch.setattr(user_routes, "MAX_ACTIVE_API_KEYS_PER_ACCOUNT", _SMALL_CEILING)
        operational_store, _, _, _ = auth_backend
        attempts = _SMALL_CEILING + 5

        responses = await asyncio.gather(
            *(auth_app_client.post("/user/api-keys", headers=auth_headers) for _ in range(attempts))
        )

        status_codes = sorted(r.status_code for r in responses)
        assert status_codes == [201] * _SMALL_CEILING + [409] * 5
        assert await operational_store.count_active_keys(test_user["id"]) == _SMALL_CEILING


class TestAuthenticationEdgeCases:
    """Test edge cases in authentication."""

    @pytest.mark.asyncio
    async def test_expired_token(self, auth_app_client: AsyncClient, test_user, auth_env):
        """Test that expired access token is rejected."""
        from datetime import timedelta

        from serving.utils.jwt import create_access_token

        # Create an expired token
        expired_token, _ = create_access_token(
            user_id=test_user["id"],
            email=test_user["email"],
            expires_delta=timedelta(seconds=-1),  # Already expired
        )

        headers = {"Authorization": f"Bearer {expired_token}"}
        response = await auth_app_client.get("/user/me", headers=headers)

        assert response.status_code == 401
        assert "expired" in response.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_suspended_user_cannot_access(
        self, auth_app_client: AsyncClient, test_user, auth_headers, auth_backend
    ):
        """Test that suspended user cannot access protected endpoints."""
        operational_store, _, _, _ = auth_backend
        await operational_store.update_user_fields(test_user["id"], status="suspended")

        response = await auth_app_client.get("/user/me", headers=auth_headers)

        assert response.status_code == 403
        assert "suspended" in response.json()["detail"].lower()
