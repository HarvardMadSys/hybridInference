"""What an organization takes from one member: a model, an API key. Over HTTP, on the real store.

An organization only restricts. Its list of models is its own, beside the one
the platform administrator keeps on the account: a model in either is refused,
and neither party writes the other's list. A key is revoked as its owner
revokes it, and is shown by its name, never by its value.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from fastapi import Request

from routing.routers import FixedRouter
from serving import organizations as organization_rules
from serving.model_access import disabled_models_of
from serving.servers import auth
from serving.servers.auth import generate_api_key, hash_api_key, verify_api_key
from serving.servers.deps import get_router
from serving.utils.application_accounts import handle_hash
from serving.utils.key_authorization import application_key_metadata
from tests.fixtures import organizations_app as shared
from tests.fixtures.completions import DummyAdapter, _mk_cfg
from tests.fixtures.on_behalf import on_behalf_request
from tests.fixtures.organizations_app import (
    HIDDEN,
    _carol,
    _organization_with_an_administrator,
)
from tests.fixtures.sso_app import existing_user

pytest_plugins = ["tests.fixtures.auth_backend", "tests.fixtures.sso_app"]
pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

# The fixtures of the organization tests, under the names pytest finds them by.
organization_routes = shared.organization_routes
clean_organizations = shared.clean_organizations
members_sign_straight_in = shared.members_sign_straight_in
deployment_models = shared.deployment_models

FOR_PRO = "model-for-pro-accounts"
FOR_ADMINISTRATORS = "model-for-platform-administrators"


@pytest.fixture
def role_gated_models(app):
    """A model for every account, one for ``pro`` and up, and one for administrators only.

    Listed by the real listing, which reads the member's own role;
    ``deployment_models`` lists the same models to every account.
    """
    router = FixedRouter()
    router.register_route("model-a", [(DummyAdapter(_mk_cfg("model-a")), 1.0)])
    router.register_route(FOR_PRO, [(DummyAdapter(_mk_cfg(FOR_PRO)), 1.0)], required_role="pro")
    router.register_route(
        FOR_ADMINISTRATORS,
        [(DummyAdapter(_mk_cfg(FOR_ADMINISTRATORS)), 1.0)],
        admin_only=True,
    )
    app.dependency_overrides[get_router] = lambda: router
    yield router
    app.dependency_overrides.pop(get_router, None)


async def _key(store, user_id: str, name: str) -> tuple[str, int]:
    key = generate_api_key()
    row = await store.create_key(
        key_hash=hash_api_key(key),
        key_prefix=key[:12],
        user_id=user_id,
        account_id=user_id,
        name=name,
    )
    return key, row["id"]


async def _at_the_door(store, key: str) -> list[str]:
    context = await verify_api_key(
        request=MagicMock(spec=Request),
        authorization=f"Bearer {key}",
        x_api_key=None,
        x_on_behalf_of=None,
        op_store=store._store,
    )
    return context["disabled_models"]


async def _audit(pool, action: str) -> list[dict]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT details FROM admin_audit_log WHERE action = $1 ORDER BY id", action
        )
    return [json.loads(row["details"]) for row in rows]


# -- a model -----------------------------------------------------------------------


async def test_an_organization_turns_a_model_off_for_a_member_and_never_one_on(
    app, idp, store, clean_organizations, members_sign_straight_in, deployment_models, monkeypatch
):
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    state = await _organization_with_an_administrator(app, idp, store)
    root, root_headers = state["root"]
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    key, _ = await _key(store, bob_id, "laptop")
    models = f"/user/organization/members/{bob_id}/models"
    by_platform = await root.patch(
        f"/admin/users/{bob_id}", json={"disabled_models": ["model-b"]}, headers=root_headers
    )
    assert by_platform.status_code == 200, by_platform.text
    # The cached lookup of the key, which the change below must not leave behind.
    assert disabled_models_of(await store.get_auth_context_by_key_hash(hash_api_key(key))) == [
        "model-b"
    ]

    before = await alice.get(models, headers=headers)
    changed = await alice.put(
        models, json={"disabled_models": ["model-a", "no-such-model", HIDDEN]}, headers=headers
    )

    assert before.json() == {
        "available": ["model-a", "model-c"],
        "disabled_models": [],
        "platform_disabled_models": ["model-b"],
    }
    assert changed.status_code == 200, changed.text
    # A model the member's role does not reach is not taken, and not named back.
    assert changed.json() == {
        "available": ["model-a", "model-c"],
        "disabled_models": ["model-a"],
        "platform_disabled_models": ["model-b"],
    }
    assert HIDDEN not in changed.text and HIDDEN not in before.text
    both = ["model-a", "model-b"]
    # Every way the request path reads the account refuses both.
    assert await _at_the_door(store, key) == both
    for lookup in (
        store.get_auth_context_by_key_hash,
        store.get_auth_context_with_spend,
        store.get_auth_context_lightweight,
    ):
        assert disabled_models_of(await lookup(hash_api_key(key))) == both, lookup.__name__
    assert disabled_models_of(await store.get_user_by_id(bob_id)) == both
    assert await organization_rules.disabled_models_of_account(store, bob_id) == both
    # The list of the platform administrator is as it was, in Admin too.
    in_admin = await root.get(f"/admin/users/{bob_id}/detail", headers=root_headers)
    assert in_admin.json()["disabled_models"] == ["model-b"]
    detail = await alice.get(f"/user/organization/members/{bob_id}", headers=headers)
    assert detail.json()["disabled_models"] == ["model-a"]
    assert detail.json()["platform_disabled_models"] == ["model-b"]

    cleared = await alice.put(models, json={"disabled_models": []}, headers=headers)

    assert cleared.status_code == 200, cleared.text
    # Nothing of the organization's is off any more; the platform's model stays off.
    assert await _at_the_door(store, key) == ["model-b"]
    assert disabled_models_of(await store.get_auth_context_by_key_hash(hash_api_key(key))) == [
        "model-b"
    ]
    assert [
        row["disabled_models"]
        for row in await _audit(clean_organizations, "organization.member_models.set")
    ] == [{"old": [], "new": ["model-a"]}, {"old": ["model-a"], "new": []}]


async def test_the_models_of_an_administrator_and_of_a_stranger_are_not_set(
    app, idp, store, members_sign_straight_in, deployment_models
):
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, alice_id = state["alice"]
    stranger_id = await existing_user(store, "someone@elsewhere.org")
    body = {"disabled_models": ["model-a"]}

    own = await alice.put(
        f"/user/organization/members/{alice_id}/models", json=body, headers=headers
    )
    own_read = await alice.get(f"/user/organization/members/{alice_id}/models", headers=headers)
    other = await alice.put(
        f"/user/organization/members/{stranger_id}/models", json=body, headers=headers
    )
    read = await alice.get(f"/user/organization/members/{stranger_id}/models", headers=headers)

    assert (own.status_code, own_read.status_code) == (409, 409)
    assert (other.status_code, read.status_code) == (404, 404)
    assert disabled_models_of(await store.get_user_by_id(alice_id)) == []


async def test_the_models_of_an_administrator_are_not_shown(
    app, idp, store, members_sign_straight_in, role_gated_models
):
    """An administrator's role reaches models no member's does: the read names none of them."""
    state = await _organization_with_an_administrator(app, idp, store)
    root, root_headers = state["root"]
    alice, headers, alice_id = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    _carol_browser, _carol_headers, carol_id = await _carol(app, idp, store)
    organization_id = state["organization_id"]

    def models(user_id: str):
        return alice.get(f"/user/organization/members/{user_id}/models", headers=headers)

    # A member is shown what its own role reaches, and no more.
    assert (await models(bob_id)).json()["available"] == ["model-a"]
    await store.update_user_fields(bob_id, role="pro")
    assert (await models(bob_id)).json()["available"] == ["model-a", FOR_PRO]

    # Bob takes the platform's administrator role, Carol the organization's.
    await store.update_user_fields(bob_id, role="admin")
    await shared._set_role(root, root_headers, organization_id, carol_id)
    refused = {
        "an account with the admin role": await models(bob_id),
        "another administrator of the organization": await models(carol_id),
        "the caller": await models(alice_id),
        # The same handler serves the platform administrator's page of the organization.
        "on the platform's page": await root.get(
            f"/admin/organizations/{organization_id}/members/{bob_id}/models",
            headers=root_headers,
        ),
    }

    for who, answer in refused.items():
        assert answer.status_code == 409, (who, answer.text)
        assert FOR_ADMINISTRATORS not in answer.text, who
        assert FOR_PRO not in answer.text and "model-a" not in answer.text, who


# -- a key -------------------------------------------------------------------------


async def test_an_organization_sees_the_keys_of_a_member_by_name_and_revokes_one(
    app, idp, store, clean_organizations, members_sign_straight_in
):
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, alice_id = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    _carol_browser, _carol_headers, carol_id = await _carol(app, idp, store)
    laptop, laptop_id = await _key(store, bob_id, "laptop")
    server, server_id = await _key(store, bob_id, "server")
    _, carols_id = await _key(store, carol_id, "carol's")
    _, alices_id = await _key(store, alice_id, "alice's")
    # Both keys are in the cache of the lookups before one is revoked.
    assert await store.get_auth_context_by_key_hash(hash_api_key(laptop)) is not None
    assert await store.get_auth_context_by_key_hash(hash_api_key(server)) is not None

    shown = await alice.get(f"/user/organization/members/{bob_id}", headers=headers)

    assert shown.status_code == 200, shown.text
    detail = shown.json()
    assert detail["account"] == {
        "has_key": True,
        "two_factor_enabled": False,
        "email_verified": True,
    }
    assert {key["name"]: key["status"] for key in detail["keys"]} == {
        "laptop": "active",
        "server": "active",
    }
    assert {key["id"] for key in detail["keys"]} == {laptop_id, server_id}
    assert [project["is_default"] for project in detail["projects"]] == [True]
    # By its name only: no value, and not the prefix that begins it.
    assert laptop[:12] not in shown.text and server[:12] not in shown.text
    assert "key_prefix" not in shown.text and "key_masked" not in shown.text
    assert "budget" not in shown.text and "allowed_models" not in shown.text

    def revoke(user_id: str, key_id: int):
        return alice.post(
            f"/user/organization/members/{user_id}/keys/{key_id}/revoke", headers=headers
        )

    revoked = await revoke(bob_id, laptop_id)
    again = await revoke(bob_id, laptop_id)
    not_bobs = await revoke(bob_id, carols_id)
    an_administrators = await revoke(alice_id, alices_id)

    assert revoked.status_code == 200, revoked.text
    assert (again.status_code, not_bobs.status_code, an_administrators.status_code) == (
        409,
        404,
        409,
    )
    # The revoked key is refused at once, and only that one.
    assert await store.get_auth_context_by_key_hash(hash_api_key(laptop)) is None
    assert await store.get_auth_context_by_key_hash(hash_api_key(server)) is not None
    after = (await alice.get(f"/user/organization/members/{bob_id}", headers=headers)).json()
    assert {key["name"]: key["status"] for key in after["keys"]} == {
        "laptop": "revoked",
        "server": "active",
    }
    async with clean_organizations.acquire() as conn:
        statuses = await conn.fetch(
            "SELECT id, status FROM api_keys WHERE id = ANY($1::bigint[])",
            [carols_id, alices_id],
        )
    assert {row["status"] for row in statuses} == {"active"}
    recorded = await _audit(clean_organizations, "organization.member_key.revoke")
    assert [row["key_name"] for row in recorded] == ["laptop"]
    assert laptop[:12] not in json.dumps(recorded)


async def test_revoking_an_applications_key_disconnects_the_application(
    app, idp, store, clean_organizations, members_sign_straight_in
):
    """As when the owner revokes it: the application would ask for another key."""
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    _, key_id = await _key(store, bob_id, "agents")
    await clean_organizations.execute(
        "UPDATE api_keys SET metadata = $2::jsonb WHERE id = $1",
        key_id,
        json.dumps(application_key_metadata("agents.example.org")),
    )
    binding = {"application": "agents.example.org", "handle_hash": handle_hash("b" * 43)}
    await store.link_application_account(**binding, user_id=bob_id)

    revoked = await alice.post(
        f"/user/organization/members/{bob_id}/keys/{key_id}/revoke", headers=headers
    )

    assert revoked.status_code == 200, revoked.text
    assert await store.application_account_user(**binding) is None
    [entry] = await _audit(clean_organizations, "organization.member_key.revoke")
    assert entry["disconnected_application"] is True


async def test_the_audit_log_of_the_organization_has_the_category_access(
    app, idp, store, members_sign_straight_in, deployment_models
):
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    _, key_id = await _key(store, bob_id, "laptop")
    await alice.put(
        f"/user/organization/members/{bob_id}/models",
        json={"disabled_models": ["model-c"]},
        headers=headers,
    )
    await alice.post(f"/user/organization/members/{bob_id}/keys/{key_id}/revoke", headers=headers)

    listed = await alice.get("/user/organization/audit-log?category=access", headers=headers)

    assert listed.status_code == 200, listed.text
    entries = listed.json()["entries"]
    assert [entry["action"] for entry in entries] == [
        "organization.member_key.revoke",
        "organization.member_models.set",
    ]
    assert {entry["category"] for entry in entries} == {"access"}
    assert entries[1]["details"]["disabled_models"] == {"old": [], "new": ["model-c"]}
    assert entries[0]["details"]["key_name"] == "laptop"


async def test_a_model_is_refused_on_behalf_of_a_member_as_for_its_own_key(
    app, idp, store, members_sign_straight_in, deployment_models, monkeypatch
):
    """The doc assistant calls the gateway with its own key, on behalf of the signed-in account."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    service_id = await existing_user(store, "service@elsewhere.org")
    service_key, _ = await _key(store, service_id, "service")
    monkeypatch.setattr(
        auth, "_impersonation_service_key_hashes", lambda: frozenset({hash_api_key(service_key)})
    )
    off = await alice.put(
        f"/user/organization/members/{bob_id}/models",
        json={"disabled_models": ["model-a"]},
        headers=headers,
    )
    assert off.status_code == 200, off.text

    context = await verify_api_key(
        request=on_behalf_request(bob_id),
        authorization=f"Bearer {service_key}",
        x_api_key=None,
        x_on_behalf_of=bob_id,
        op_store=store._store,
    )

    assert context["user_id"] == bob_id
    assert context["disabled_models"] == ["model-a"]


async def test_what_an_organization_turned_off_does_not_hold_an_administrator(
    app, idp, store, members_sign_straight_in, deployment_models, monkeypatch
):
    """As a limit from before the role does not: the organization does not set its models."""
    monkeypatch.setenv("USER_AUTH_ENABLED", "1")
    state = await _organization_with_an_administrator(app, idp, store)
    root, root_headers = state["root"]
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    key, _ = await _key(store, bob_id, "laptop")
    await alice.put(
        f"/user/organization/members/{bob_id}/models",
        json={"disabled_models": ["model-a"]},
        headers=headers,
    )
    assert await _at_the_door(store, key) == ["model-a"]
    assert disabled_models_of(await store.get_user_by_id(bob_id)) == ["model-a"]

    await shared._set_role(root, root_headers, state["organization_id"], bob_id)

    # At once, in the cached lookups too.
    assert await _at_the_door(store, key) == []
    assert disabled_models_of(await store.get_auth_context_by_key_hash(hash_api_key(key))) == []
    assert disabled_models_of(await store.get_user_by_id(bob_id)) == []
    assert await organization_rules.disabled_models_of_account(store, bob_id) == []

    await shared._set_role(root, root_headers, state["organization_id"], bob_id, "member")

    # The list was kept: it holds the member again when the role goes.
    assert await _at_the_door(store, key) == ["model-a"]
    assert disabled_models_of(await store.get_user_by_id(bob_id)) == ["model-a"]


async def test_a_key_from_before_the_membership_is_not_shown(
    app, idp, store, clean_organizations, members_sign_straight_in
):
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    ids = {name: (await _key(store, bob_id, name))[1] for name in ("gone", "ended", "live")}
    async with clean_organizations.acquire() as conn:
        # Revoked and last used before Bob was a member: not the organization's to see.
        await conn.execute(
            "UPDATE api_keys SET status = 'revoked', created_at = NOW() - INTERVAL '30 days', "
            "last_used_at = NOW() - INTERVAL '20 days' WHERE id = $1",
            ids["gone"],
        )
        # Made before, used as a member, then revoked: shown.
        await conn.execute(
            "UPDATE api_keys SET status = 'revoked', created_at = NOW() - INTERVAL '30 days', "
            "last_used_at = NOW() + INTERVAL '1 minute' WHERE id = $1",
            ids["ended"],
        )
        # Live, last used before: shown, without that time.
        await conn.execute(
            "UPDATE api_keys SET created_at = NOW() - INTERVAL '30 days', "
            "last_used_at = NOW() - INTERVAL '20 days' WHERE id = $1",
            ids["live"],
        )

    shown = await alice.get(f"/user/organization/members/{bob_id}", headers=headers)
    too_large = await alice.post(
        f"/user/organization/members/{bob_id}/keys/99999999999999999999/revoke", headers=headers
    )

    keys = {key["name"]: key for key in shown.json()["keys"]}
    assert set(keys) == {"ended", "live"}
    assert keys["live"]["last_used_at"] is None
    assert keys["ended"]["last_used_at"] is not None
    assert too_large.status_code == 422

    # A key from before, never used as a member: the organization revokes it and still sees it.
    revoked = await alice.post(
        f"/user/organization/members/{bob_id}/keys/{ids['live']}/revoke", headers=headers
    )
    assert revoked.status_code == 200, revoked.text
    after = await alice.get(f"/user/organization/members/{bob_id}", headers=headers)
    assert {key["name"]: key["status"] for key in after.json()["keys"]} == {
        "ended": "revoked",
        "live": "revoked",
    }


async def test_the_keys_of_a_removed_member_stay_in_its_panel(
    app, idp, store, clean_organizations, members_sign_straight_in
):
    state = await _organization_with_an_administrator(app, idp, store)
    alice, headers, _ = state["alice"]
    _bob, _bob_headers, bob_id = state["bob"]
    _, key_id = await _key(store, bob_id, "from-before")
    async with clean_organizations.acquire() as conn:
        await conn.execute(
            "UPDATE api_keys SET created_at = NOW() - INTERVAL '30 days' WHERE id = $1", key_id
        )

    removed = await alice.post(f"/user/organization/members/{bob_id}/remove", headers=headers)

    assert removed.status_code == 200, removed.text
    shown = await alice.get(f"/user/organization/members/{bob_id}", headers=headers)
    assert {key["name"]: key["status"] for key in shown.json()["keys"]} == {
        "from-before": "revoked"
    }
