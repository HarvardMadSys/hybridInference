"""Verify the OperationalStore ABC: the methods it declares, and a default it implements."""

import inspect

import pytest

from serving.storage.base import OperationalStore, PasswordChangedError


def test_count_active_keys_for_role_signature():
    sig = inspect.signature(OperationalStore.count_active_keys_for_role)
    assert list(sig.parameters) == ["self", "role"]


def test_apply_role_quota_signature():
    sig = inspect.signature(OperationalStore.apply_role_quota)
    assert list(sig.parameters) == ["self", "role", "quota"]


def test_weight_override_signatures():
    assert list(inspect.signature(OperationalStore.list_weight_overrides_for_model).parameters) == [
        "self",
        "model_id",
    ]
    assert list(inspect.signature(OperationalStore.list_all_weight_overrides).parameters) == [
        "self"
    ]
    assert list(inspect.signature(OperationalStore.upsert_weight_override).parameters) == [
        "self",
        "model_id",
        "endpoint_id",
        "weight",
        "updated_by",
    ]
    assert list(inspect.signature(OperationalStore.delete_weight_override).parameters) == [
        "self",
        "model_id",
        "endpoint_id",
    ]


def test_provider_route_config_signatures():
    assert list(
        inspect.signature(OperationalStore.list_provider_route_configs_for_model).parameters
    ) == [
        "self",
        "model_id",
    ]
    assert list(inspect.signature(OperationalStore.list_all_provider_route_configs).parameters) == [
        "self"
    ]
    assert list(inspect.signature(OperationalStore.upsert_provider_route_config).parameters) == [
        "self",
        "model_id",
        "route_id",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "updated_by",
        "deployment_type",
        "deployment_type_inferred",
    ]
    assert list(inspect.signature(OperationalStore.delete_provider_route_config).parameters) == [
        "self",
        "model_id",
        "route_id",
    ]


def test_provider_route_candidate_signatures():
    assert list(
        inspect.signature(OperationalStore.list_provider_route_candidates_for_model).parameters
    ) == [
        "self",
        "model_id",
    ]
    assert list(
        inspect.signature(OperationalStore.list_all_provider_route_candidates).parameters
    ) == ["self"]
    assert list(inspect.signature(OperationalStore.upsert_provider_route_candidate).parameters) == [
        "self",
        "model_id",
        "route_id",
        "route_type",
        "provider",
        "openrouter_sort",
        "base_url",
        "api_key_id",
        "provider_model_id",
        "quota_limit",
        "concurrency_limit",
        "weight",
        "pricing",
        "capabilities",
        "updated_by",
        "deployment_type",
        "endpoint_id",
        "deployment_type_inferred",
    ]
    assert list(inspect.signature(OperationalStore.delete_provider_route_candidate).parameters) == [
        "self",
        "model_id",
        "route_id",
    ]
    assert list(
        inspect.signature(OperationalStore.delete_provider_route_candidate_with_config).parameters
    ) == [
        "self",
        "model_id",
        "route_id",
    ]
    assert list(inspect.signature(OperationalStore.delete_runtime_model_state).parameters) == [
        "self",
        "model_id",
        "setting_keys",
    ]


def test_routewise_probe_sample_signatures():
    assert list(inspect.signature(OperationalStore.insert_routewise_probe_sample).parameters) == [
        "self",
        "model_id",
        "endpoint_id",
        "ttft_ms",
        "ok",
        "error",
        "cost_usd",
        "checked_at",
    ]
    assert list(inspect.signature(OperationalStore.list_routewise_probe_samples).parameters) == [
        "self",
        "model_id",
        "endpoint_id",
        "since",
        "after_id",
        "newest_first",
        "limit",
    ]
    assert list(
        inspect.signature(OperationalStore.try_acquire_routewise_probe_lease).parameters
    ) == [
        "self",
        "lease_key",
        "holder_id",
        "ttl_sec",
    ]


class _Accounts:
    """Just what ``OperationalStore.set_user_password``'s default reads and writes."""

    def __init__(self, **hashes: str) -> None:
        self.hashes = hashes

    async def get_user_by_id(self, user_id: str) -> dict | None:
        if user_id not in self.hashes:
            return None
        return {"id": user_id, "password_hash": self.hashes[user_id]}

    async def update_user_fields(self, user_id: str, **fields) -> None:
        if user_id in self.hashes:
            self.hashes[user_id] = fields["password_hash"]


async def test_the_default_password_write_compares_the_password_it_replaces():
    accounts = _Accounts(owner="hash-checked")
    write = OperationalStore.set_user_password

    assert await write(accounts, "owner", "hash-new", replacing="hash-checked") is True
    assert accounts.hashes == {"owner": "hash-new"}
    # Replaced since the caller checked it: refused, nothing written.
    with pytest.raises(PasswordChangedError):
        await write(accounts, "owner", "hash-other", replacing="hash-checked")
    assert accounts.hashes == {"owner": "hash-new"}
    # Gone since: nothing to write, as the PostgreSQL store answers.
    assert await write(accounts, "deleted", "hash-new", replacing="hash-checked") is False
    assert accounts.hashes == {"owner": "hash-new"}
    # A write that checked no password (an operator's reset) compares nothing.
    assert await write(accounts, "owner", "hash-reset") is True
    assert accounts.hashes == {"owner": "hash-reset"}
