"""Which key a route install uses, and what an admin sees when verification fails.

``_resolve_credentials_http`` picks the key material for every route, candidate and
model install: all of the provider's active keys, one settings ("env") key by
id, or one row from the Keys tab. A disabled key must not be selectable, by id
or otherwise, a row belonging to another provider must not be borrowed, and a
store failure must be a 503 rather than an install with fewer keys than the
admin thinks.

``_verify_provider_route`` sends one tiny request before a target change is
accepted; its failure detail is what the admin reads, so it is checked too.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import aiohttp
import pytest
from fastapi import HTTPException

from serving.adapters import dynamic_keys
from serving.servers.routers.admin import provider_routes
from serving.storage.base import ProviderDefinitionRow

pytestmark = pytest.mark.asyncio

ENV_A = "sk-env-aaaaaaaaaaaaaaaa"
ENV_B = "sk-env-bbbbbbbbbbbbbbbb"
POOL_P = "sk-pool-pppppppppppppppp"
DB_C = "sk-db-cccccccccccccccccc"
NOW = datetime(2026, 12, 11, tzinfo=UTC)


class Store:
    def __init__(self, *, disabled=(), db_keys=(), rows=None, fail=()):
        self.disabled = [dynamic_keys.env_key_hash(key) for key in disabled]
        self.db_keys = list(db_keys)
        self.rows = rows or {}
        self.fail = set(fail)

    async def list_provider_env_key_min_roles(self, provider):
        return {}

    async def list_provider_key_min_roles(self, provider):
        return {}

    async def list_disabled_provider_env_key_hashes(self, provider):
        if "disabled" in self.fail:
            raise RuntimeError("disabled list down")
        return self.disabled

    async def list_provider_keys_full(self, provider, *, exclude_ids=None):
        if "db" in self.fail:
            raise RuntimeError("keys table down")
        return list(self.db_keys)

    async def list_all_provider_route_configs(self):
        return []

    async def list_all_provider_route_candidates(self):
        return []

    async def get_provider_key_full(self, key_id):
        return self.rows.get(key_id)


@pytest.fixture
def keys(monkeypatch):
    """The provider's pools, pool-less static and settings keys, and tier declarations."""
    state: dict[str, Any] = {
        "pool": [],
        "static": [],
        "settings": [],
        "declared": [],
    }

    class Pool:
        def snapshot_keys(self):
            return list(state["pool"])

    monkeypatch.setattr(dynamic_keys, "get_pools_for_provider", lambda provider: [Pool()])
    # As in dynamic_keys: the pool keys, then statics of adapters that have no pool.
    monkeypatch.setattr(
        dynamic_keys,
        "list_candidate_env_keys",
        lambda provider: _unique(state["pool"] + state["static"]),
    )
    monkeypatch.setattr(
        dynamic_keys, "configured_env_keys_for_provider", lambda provider: list(state["settings"])
    )
    monkeypatch.setattr(dynamic_keys, "is_env_key_disabled", lambda provider, key_hash: False)

    async def declare(store, provider):
        state["declared"].append(provider)

    monkeypatch.setattr(dynamic_keys, "load_min_role_declarations_for_provider", declare)
    return state


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


async def _resolve_credentials(store, api_key_id=None, provider="zai"):
    return await provider_routes._resolve_credentials_http(
        store, key_provider=provider, api_key_id=api_key_id
    )


async def _resolve(store, api_key_id=None, provider="zai"):
    credentials = await _resolve_credentials(store, api_key_id=api_key_id, provider=provider)
    return credentials.api_key, credentials.api_keys


async def _status(store, api_key_id=None) -> tuple[int, str]:
    with pytest.raises(HTTPException) as caught:
        await _resolve(store, api_key_id)
    return caught.value.status_code, caught.value.detail


# --- every active key --------------------------------------------------------------


async def test_without_a_key_id_every_active_key_is_used_once(keys):
    keys["pool"] = [POOL_P, ENV_A, " "]
    keys["settings"] = [ENV_A, ENV_B]
    store = Store(disabled=[ENV_B], db_keys=[DB_C, ENV_A, ""])
    mark_before = dynamic_keys.credential_mutation_mark()

    credentials = await _resolve_credentials(store)
    assert (credentials.api_key, credentials.api_keys) == (None, [POOL_P, ENV_A, DB_C])
    # Pre-commit key resolution stays side-effect-free; RoutingReconciler commits
    # tier declarations and DB-key provenance atomically upon publication.
    assert credentials.db_keys_to_mark == (DB_C, ENV_A, "")
    assert keys["declared"] == []
    assert dynamic_keys.credential_mutation_mark() == mark_before
    assert not dynamic_keys._db_injected_keys


async def test_a_single_key_adapter_without_a_pool_supplies_its_key(keys):
    keys["static"] = [ENV_A]

    assert await _resolve(Store()) == (None, [ENV_A])
    assert await _resolve(Store(), dynamic_keys.env_key_id(ENV_A)) == (None, [ENV_A])


async def test_pool_less_static_keys_come_after_the_pool_and_settings_keys(keys):
    keys["pool"] = [POOL_P]
    keys["static"] = [ENV_B, POOL_P]
    keys["settings"] = [ENV_A]

    assert await _resolve(Store()) == (None, [POOL_P, ENV_A, ENV_B])


async def test_a_key_disabled_in_the_live_cache_is_left_out(keys, monkeypatch):
    keys["settings"] = [ENV_A, ENV_B]
    hash_b = dynamic_keys.env_key_hash(ENV_B)
    monkeypatch.setattr(
        dynamic_keys, "is_env_key_disabled", lambda provider, key_hash: key_hash == hash_b
    )

    assert await _resolve(Store()) == (None, [ENV_A])


async def test_a_provider_with_no_usable_key_is_refused(keys):
    keys["settings"] = [ENV_A]

    assert await _status(Store(disabled=[ENV_A], db_keys=["  "])) == (
        400,
        "No API keys configured for provider 'zai'",
    )


@pytest.mark.parametrize(
    ("fail", "detail"),
    [
        ("disabled", "Failed to load disabled env keys for zai: disabled list down"),
        ("db", "Failed to load provider keys for zai: keys table down"),
    ],
)
async def test_an_unreadable_store_is_a_503_not_a_smaller_key_set(keys, fail, detail):
    keys["settings"] = [ENV_A]

    assert await _status(Store(fail={fail})) == (503, detail)


# --- a custom provider given no key: a server that takes none ----------------------


def _definition(*, serves_without_key: bool, status: str = "active") -> ProviderDefinitionRow:
    return ProviderDefinitionRow(
        provider="gpu-box",
        display_name="GPU box",
        adapter_kind="openai_compat",
        default_base_url="http://10.20.30.40:8000/v1",
        status=status,
        created_at=NOW,
        updated_at=NOW,
        serves_without_key=serves_without_key,
    )


class KeyRowsStore(Store):
    """A store whose Keys tab lists *listed* rows for the provider, enabled or not.

    Its definition row is *definition*: by default one created without a key.
    """

    def __init__(self, *, listed=(), definition=None, **kwargs):
        super().__init__(**kwargs)
        self.listed = list(listed)
        self.definition = _definition(serves_without_key=True) if definition is None else definition
        self.listings: list[str] = []

    async def get_provider_definition(self, provider):
        if "definition" in self.fail:
            raise RuntimeError("definitions down")
        if self.definition is False or provider != "gpu-box":
            return None
        return self.definition

    async def list_provider_keys(self, provider):
        self.listings.append(provider)
        if "listed" in self.fail:
            raise RuntimeError("key rows down")
        return list(self.listed)


@pytest.fixture
def gpu_box(monkeypatch):
    """``gpu-box`` is a custom provider, as Connect GPU server adds one."""
    monkeypatch.setattr(
        provider_routes.provider_registry,
        "get_provider_definition",
        lambda provider: object() if provider == "gpu-box" else None,
    )


async def _gpu_box_refusal(store) -> tuple[int, str]:
    with pytest.raises(HTTPException) as caught:
        await _resolve(store, provider="gpu-box")
    return caught.value.status_code, caught.value.detail


NO_KEYS = (400, "No API keys configured for provider 'gpu-box'")


async def test_a_custom_provider_created_without_a_key_serves_without_one(keys, gpu_box):
    assert await _resolve(KeyRowsStore(), provider="gpu-box") == (None, None)


async def test_a_custom_provider_created_with_a_key_needs_one_once_it_is_gone(keys, gpu_box):
    """Its last key deleted, a provider created with one is refused, not served without one."""
    store = KeyRowsStore(definition=_definition(serves_without_key=False))

    assert await _gpu_box_refusal(store) == NO_KEYS
    assert store.listings == []  # decided by its definition, before its keys


@pytest.mark.parametrize(
    "definition",
    [False, _definition(serves_without_key=True, status="disabled")],
    ids=["no-row", "disabled-row"],
)
async def test_a_definition_the_database_no_longer_has_active_is_refused(keys, gpu_box, definition):
    """The registry here may be stale: the row read now decides."""
    assert await _gpu_box_refusal(KeyRowsStore(definition=definition)) == NO_KEYS


async def test_a_custom_provider_whose_keys_are_all_disabled_is_refused(keys, gpu_box):
    """Disabling the last key stops a provider's routes; it never sends requests without one."""
    store = KeyRowsStore(listed=["a disabled row"])

    assert await _gpu_box_refusal(store) == NO_KEYS


async def test_a_custom_provider_the_environment_gives_a_key_is_refused(keys, gpu_box):
    # A settings key by the provider's name pools under it, disabled or not.
    keys["settings"] = [ENV_A]

    assert await _gpu_box_refusal(KeyRowsStore(disabled=[ENV_A])) == NO_KEYS


async def test_a_custom_provider_whose_catalog_key_was_disabled_is_refused(keys, gpu_box):
    """A disabled catalog key is in no pool and no candidate list, only in its tombstone."""
    # Once disabled, the catalog route's key left its adapter's pool, and the
    # adapter's statics are no candidates once it has one: nothing lists it.
    assert dynamic_keys.env_key_candidates("gpu-box") == []

    assert await _gpu_box_refusal(KeyRowsStore(disabled=[ENV_A])) == NO_KEYS


@pytest.mark.parametrize(
    ("fail", "detail"),
    [
        ("definition", "Failed to load provider keys for gpu-box: definitions down"),
        ("listed", "Failed to load provider keys for gpu-box: key rows down"),
    ],
)
async def test_a_custom_providers_unreadable_definition_or_key_rows_are_a_503(
    keys, gpu_box, fail, detail
):
    assert await _gpu_box_refusal(KeyRowsStore(fail={fail})) == (503, detail)


async def test_a_built_in_provider_given_no_key_is_refused_unasked(keys, gpu_box):
    store = KeyRowsStore()

    assert await _status(store) == (400, "No API keys configured for provider 'zai'")
    assert store.listings == []


# --- one settings key by id ---------------------------------------------------------


async def test_a_settings_key_is_chosen_by_its_id(keys):
    keys["settings"] = [ENV_A, ENV_B]
    mark_before = dynamic_keys.credential_mutation_mark()

    credentials = await _resolve_credentials(Store(), dynamic_keys.env_key_id(ENV_B))
    assert (credentials.api_key, credentials.api_keys) == (None, [ENV_B])
    assert credentials.db_keys_to_mark == ()  # a settings key is not DB-sourced
    assert dynamic_keys.credential_mutation_mark() == mark_before
    assert not dynamic_keys._db_injected_keys


async def test_a_disabled_settings_key_cannot_be_chosen_by_id(keys):
    keys["settings"] = [ENV_A]

    status = await _status(Store(disabled=[ENV_A]), dynamic_keys.env_key_id(ENV_A))

    assert status == (404, "Env provider key not found")


# --- one Keys-tab row ------------------------------------------------------------------


async def test_a_key_row_is_used_alone_without_precommit_pool_mutation(keys):
    store = Store(rows={"row-1": ("zai", DB_C)}, db_keys=[DB_C])
    mark_before = dynamic_keys.credential_mutation_mark()

    credentials = await _resolve_credentials(store, "row-1")
    assert (credentials.api_key, credentials.api_keys) == (None, [DB_C])
    assert credentials.db_keys_to_mark == (DB_C,)
    assert credentials.bound_db_keys == (DB_C,)
    assert keys["declared"] == []
    assert dynamic_keys.credential_mutation_mark() == mark_before
    assert not dynamic_keys._db_injected_keys


async def test_a_disabled_key_row_is_not_key_material(keys):
    # A restart restores every stored route through here: building one with a
    # disabled row would serve the revoked credential again.
    store = Store(rows={"row-1": ("zai", DB_C)})
    mark_before = dynamic_keys.credential_mutation_mark()

    assert await _status(store, "row-1") == (409, "Provider key is disabled")
    assert dynamic_keys.credential_mutation_mark() == mark_before
    assert not dynamic_keys._db_injected_keys


async def test_a_key_row_whose_status_cannot_be_read_is_a_503(keys):
    store = Store(rows={"row-1": ("zai", DB_C)}, db_keys=[DB_C], fail={"db"})

    assert await _status(store, "row-1") == (
        503,
        "Failed to load provider keys for zai: keys table down",
    )


async def test_another_providers_key_row_is_not_borrowed(keys):
    store = Store(rows={"row-1": ("deepseek", DB_C)})
    mark_before = dynamic_keys.credential_mutation_mark()

    assert await _status(store, "row-1") == (
        400,
        "Provider key belongs to 'deepseek', expected 'zai'",
    )
    assert dynamic_keys.credential_mutation_mark() == mark_before
    assert not dynamic_keys._db_injected_keys


async def test_an_unknown_key_row_is_a_404(keys):
    assert await _status(Store(), "row-missing") == (404, "Provider key not found")


# --- verification ------------------------------------------------------------------------


class Adapter:
    def __init__(self, outcome: BaseException | None = None, delay: float = 0.0):
        self.outcome = outcome
        self.delay = delay
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    async def chat_completion(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        await asyncio.sleep(self.delay)
        if self.outcome is not None:
            raise self.outcome
        return {"choices": []}


def _upstream_error(status: int, body: str) -> aiohttp.ClientResponseError:
    exc = aiohttp.ClientResponseError(request_info=None, history=(), status=status)
    exc.error_body = body
    return exc


async def _verify(adapter: Adapter) -> HTTPException | None:
    update = type("Update", (), {"adapter": adapter})()
    try:
        await provider_routes._verify_provider_route(update)
    except HTTPException as exc:
        return exc
    return None


async def test_verification_sends_one_minimal_request():
    adapter = Adapter()

    assert await _verify(adapter) is None
    assert adapter.calls == [
        ([{"role": "user", "content": "ping"}], {"max_tokens": 1, "temperature": 0})
    ]


@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        (
            _upstream_error(401, '  {"error": "bad key"}  '),
            "Provider verification failed with HTTP 401: bad key",
        ),
        (
            _upstream_error(404, '{"error": {"message": "model x not found", "type": "x"}}'),
            "Provider verification failed with HTTP 404: model x not found",
        ),
        (_upstream_error(502, ""), "Provider verification failed with HTTP 502"),
        # An OS error names the address it could not reach: only its kind is shown.
        (
            ConnectionRefusedError(111, "Connect call failed ('10.0.0.5', 8000)"),
            "Provider verification failed (ConnectionRefusedError).",
        ),
        (ValueError(), "Provider verification failed (ValueError)."),
    ],
    ids=[
        "openai-error-string",
        "openai-error-object",
        "http-without-body",
        "os-error",
        "error-without-message",
    ],
)
async def test_a_failed_verification_tells_the_admin_why(outcome, detail):
    exc = await _verify(Adapter(outcome))

    assert exc is not None
    assert (exc.status_code, exc.detail) == (400, detail)


@pytest.mark.parametrize(
    "body",
    [
        "x" * 2000,
        '{"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "abc123"}',
    ],
)
async def test_a_body_that_is_not_an_api_error_is_never_echoed(body):
    """Review: route verification echoed up to 500 characters of any upstream's answer."""
    exc = await _verify(Adapter(_upstream_error(400, body)))

    assert exc is not None
    assert exc.detail == "Provider verification failed with HTTP 400"


async def test_a_long_error_message_is_cut_short():
    exc = await _verify(
        Adapter(_upstream_error(400, '{"error": {"message": "%s"}}' % ("x" * 2000)))
    )

    assert exc is not None
    assert exc.detail == f"Provider verification failed with HTTP 400: {'x' * 160}"


async def test_a_verification_that_hangs_is_cut_off(monkeypatch):
    monkeypatch.setattr(provider_routes, "VERIFY_TIMEOUT_SEC", 0.05)

    exc = await _verify(Adapter(delay=5))

    assert exc is not None
    assert (exc.status_code, exc.detail) == (400, "Provider verification timed out after 0s")


async def test_an_adapter_error_quoting_the_answer_is_named_by_its_type_alone():
    """Review: Gemini's adapter puts the whole unparsed answer in a ``ValueError``."""
    answer = '{"AccessKeyId": "ASIAEXAMPLE", "SecretAccessKey": "abc123", "Token": "t"}'

    exc = await _verify(Adapter(ValueError(f"Unexpected Gemini response structure: {answer}")))

    assert exc is not None
    assert exc.detail == "Provider verification failed (ValueError)."


class _Pool:
    def __init__(self, keys: list[str]) -> None:
        self.keys = keys

    def snapshot_keys(self) -> list[str]:
        return list(self.keys)


async def test_every_key_the_route_could_send_is_masked_in_an_error_message():
    """Review: only ``config.api_key`` was masked; a pooled route sends one of many keys."""
    adapter = Adapter(
        _upstream_error(
            401,
            '{"error": {"message": "keys sk-static, sk-listed-2 and sk-runtime-9 are revoked"}}',
        )
    )
    adapter.config = type(
        "Config", (), {"api_key": "sk-static", "api_keys": ["sk-listed-1", "sk-listed-2"]}
    )()
    adapter._key_pool = _Pool(["sk-listed-1", "sk-listed-2", "sk-runtime-9"])

    exc = await _verify(adapter)

    assert exc is not None
    assert exc.detail == (
        "Provider verification failed with HTTP 401: keys ***, *** and *** are revoked"
    )
