"""A provider with a second adapter kind is one provider in Admin and in routing.

A backend extension can serve a provider through a kind of its own, such as a
subscription endpoint that needs another request shape. Registered with
``provider=``, that kind's routes are the provider's. Before, their keys were
listed under one name and their routes under the other, so Admin showed the
provider with "No routes" beside a second one with no registry row, and an edit
that chose the listed one was refused.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from routing.routers import FixedRouter
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys, provider_registry
from serving.config import app_config, provider_names
from serving.observability import alert_rules
from serving.observability.alert_config import ProviderHourlySpend
from serving.routing_runtime import provider_specs, specs
from serving.routing_runtime.errors import RoutingValidationError
from serving.routing_runtime.provider_specs import ProviderTarget
from serving.schemas_admin import UpdateProviderRouteRequest
from serving.servers import registry
from serving.servers.routers.admin import (
    config_backup,
    provider_definitions,
    provider_routes,
    providers,
)
from tests.fixtures.app_config_store import RoutingConfigStore
from tests.fixtures.application_documents import seed_models

PLAN_URL = "https://plan.acme.example/v1"
MODEL = "acme-chat"

CATALOG = f"""
models:
  - id: {MODEL}
    name: Acme Chat
    provider: acme
    route:
      - kind: acme_plan
        base_url: {PLAN_URL}
        api_keys: [plan-key-1234567890]
        provider_model_id: acme-chat-plan
"""


class _PlanAdapter(OpenAICompatAdapter):
    """Stands for the extension's adapter: only its kind builds one."""


@pytest.fixture(autouse=True)
def acme(monkeypatch):
    """Register ``acme_plan`` as a kind of ``acme``, as an extension's register() does."""
    monkeypatch.setattr(provider_names, "_PROVIDER_BY_KIND", {})
    dynamic_keys.reset()
    provider_registry.reset()
    registry.register_adapter_factory(
        "acme_plan", lambda cfg: _PlanAdapter(ModelConfig(**cfg)), provider="acme"
    )
    monkeypatch.setitem(
        provider_specs.PROVIDER_TARGETS,
        "acme",
        ProviderTarget(
            provider="acme",
            label="Acme",
            kind="acme_plan",
            key_provider="acme",
            default_base_url=PLAN_URL,
        ),
    )
    yield
    # Removed from the tables themselves: other modules hold references to them.
    registry.ADAPTER_FACTORIES.pop("acme_plan")
    registry.RESERVED_PROVIDER_LABELS.discard("acme_plan")
    dynamic_keys.reset()
    provider_registry.reset()


@pytest.fixture
def services(tmp_path, monkeypatch):
    """The catalog above, registered as at start."""
    path = tmp_path / "models.yaml"
    path.write_text(CATALOG, encoding="utf-8")
    seed_models(monkeypatch, path)
    from serving.config.documents import get

    router = FixedRouter()
    registry.register_from_models_document(router, get("models"))
    return SimpleNamespace(router=router, model_router_registry=None)


def _store(**methods):
    empty = {
        "list_all_provider_route_candidates": [],
        "list_all_provider_route_configs": [],
        "list_provider_definitions": [],
        "list_provider_keys": [],
        "list_provider_keys_full": [],
        "list_disabled_provider_env_key_hashes": [],
        "list_disabled_providers": [],
        "list_settings": [],
        "list_provider_env_key_min_roles": {},
        "list_provider_key_min_roles": {},
    }
    return SimpleNamespace(
        **{name: AsyncMock(return_value=value) for name, value in {**empty, **methods}.items()}
    )


def _adapter(services):
    return services.router.routes[MODEL].adapters[0][0]


def test_the_kinds_route_is_the_providers_and_keeps_its_endpoint(services):
    adapter = _adapter(services)

    assert isinstance(adapter, _PlanAdapter)
    assert adapter.config.provider == "acme"
    # Weights, health and saved edits are stored under this id, which names the kind.
    assert adapter.config.endpoint_id == f"{MODEL}:acme_plan-api"
    assert dynamic_keys.get_registered_base_urls("acme") == [PLAN_URL]
    assert dynamic_keys.get_registered_base_urls("acme_plan") == []


@pytest.mark.asyncio
async def test_the_registry_and_the_routing_table_name_one_provider(services):
    listed = await provider_definitions.list_provider_definitions(
        _admin_id="admin", op_store=_store(), services=services
    )
    routable = await providers.admin_list_routable_providers(
        _admin_id="admin", op_store=_store(), services=services
    )

    assert [(row.provider, row.display_name, row.models_count) for row in listed.providers] == [
        ("acme", "Acme", 1)
    ]
    assert [(row.provider, row.endpoint_count) for row in routable.providers] == [("acme", 1)]


def test_the_provider_is_offered_once_as_a_route_target(services):
    options = [
        (option.provider, option.kind, option.default_base_url)
        for option in provider_routes._provider_options()
        if option.provider.startswith("acme")
    ]

    assert options == [("acme", "acme_plan", PLAN_URL)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["acme", "acme_plan"])
async def test_a_route_edit_keeps_the_kind_whichever_name_it_sends(services, monkeypatch, name):
    """A console opened before the change still sends the kind as the provider."""
    monkeypatch.setattr(
        provider_routes, "_validate_base_url", AsyncMock(side_effect=lambda base_url: base_url)
    )
    store = _store()
    monkeypatch.setattr(app_config, "attached_store", lambda: RoutingConfigStore(store))

    context = await provider_routes._prepare_update_context_from_payload(
        services,
        store,
        model_route_path=f"{MODEL}/{MODEL}:acme_plan-api",
        payload=UpdateProviderRouteRequest(
            upstream_provider=name, base_url=PLAN_URL, provider_model_id="acme-chat-v2"
        ),
    )

    update = context.update
    assert isinstance(update.adapter, _PlanAdapter)
    assert (update.upstream_provider, update.key_provider) == ("acme", "acme")
    assert update.adapter.config.provider == "acme"
    assert update.endpoint_id == f"{MODEL}:acme_plan-api"


@pytest.mark.parametrize("name", ["acme", "acme_plan"])
def test_either_name_resolves_to_the_providers_target(name):
    target = provider_specs.target_for_provider(name)

    assert (target.provider, target.kind) == ("acme", "acme_plan")
    assert provider_specs.credential_owner(name) == "acme"
    assert provider_specs.same_upstream_target(target, "acme_plan")
    assert provider_specs.model_config_provider_for_target(target) == "acme"


def test_another_providers_route_may_not_use_its_host():
    """The host check still separates providers, and names this one by its one name."""
    other = provider_specs.target_for_provider("minimax")

    with pytest.raises(RoutingValidationError, match="belongs to provider 'acme'"):
        specs.validate_base_url_for_target(other, PLAN_URL)


@pytest.mark.parametrize("label", ["acme", "acme_plan"])
def test_a_catalog_label_naming_the_provider_or_the_kind_is_the_provider(label):
    route = {"kind": "acme_plan", "provider": label}
    registry._check_provider_label({"provider": "acme"}, route, "acme_plan", "acme_plan", "here")

    assert registry.parse_route_provider_label(route, "acme", MODEL) == ("acme", None)
    assert provider_specs.route_provider_slug(route, "acme", "acme") == "acme"


def test_another_route_may_not_borrow_the_kind_as_its_label():
    route = {"kind": "vllm", "provider": "acme_plan"}

    with pytest.raises(registry.RegistryConfigError, match="reserved"):
        registry._check_provider_label({}, route, "vllm", "vllm", "here")
    with pytest.raises(ValueError, match="reserved"):
        registry.parse_route_provider_label(route, "vllm", MODEL)


def test_a_route_type_policy_naming_the_kind_limits_the_provider(monkeypatch):
    def policy(raw):
        monkeypatch.setattr(
            specs, "get_settings", lambda: SimpleNamespace(provider_route_types=raw)
        )
        return specs.route_type_policy()

    assert policy("acme_plan=quota") == {"acme": frozenset({"quota"})}
    # The provider's own entry wins, whichever comes first.
    assert policy("acme=concurrency,acme_plan=quota") == {"acme": frozenset({"concurrency"})}
    assert policy("acme_plan=quota,acme=concurrency") == {"acme": frozenset({"concurrency"})}


def test_catalog_metadata_naming_the_kind_does_not_read_as_an_override_provider():
    """RouteWise counts a quota route locally when these two names differ."""
    router = FixedRouter()
    registry.register_from_models_document(
        router,
        {
            "models": [
                {
                    "id": MODEL,
                    "name": "Acme Chat",
                    "provider": "acme",
                    "route": [
                        {
                            "kind": "acme_plan",
                            "base_url": PLAN_URL,
                            "api_keys": ["plan-key-1234567890"],
                            "route_metadata": {
                                "route_provider": "acme_plan",
                                "upstream_provider": "acme",
                            },
                        }
                    ],
                }
            ]
        },
    )

    metadata = router.routes[MODEL].adapters[0][0].config.route_metadata
    assert (metadata["route_provider"], metadata["upstream_provider"]) == ("acme", "acme")


@pytest.mark.parametrize(("backed_up", "changed"), [("acme_plan", False), ("other", True)])
def test_restoring_an_older_backup_does_not_move_the_route(backed_up, changed):
    stored = {"provider": "acme", "base_url": PLAN_URL, "api_key_id": None}
    target = SimpleNamespace(
        provider=backed_up, base_url=PLAN_URL, api_key_id=None, deployment_type=None
    )

    assert (
        config_backup._route_target_changed(stored, target, allow_none_deployment_type=True)
        is changed
    )


@pytest.mark.asyncio
async def test_an_hourly_budget_for_the_kind_covers_the_provider(monkeypatch):
    alerted: list[str] = []

    async def alert(*, key, **_):
        alerted.append(key)

    monkeypatch.setattr(alert_rules._alerts, "alert_on_transition", alert)
    store = SimpleNamespace(query_provider_hourly_spend=AsyncMock(return_value={"acme": 9.0}))
    job = alert_rules.ProviderHourlySpendJob(
        ProviderHourlySpend(enabled=True, budgets={"acme_plan": 5.0}), store
    )

    await job.run()

    assert len(alerted) == 1
    assert alerted[0].startswith("provider_spend:acme:")


def test_a_custom_provider_may_not_take_the_kinds_name():
    assert "acme_plan" in provider_specs.config_managed_provider_names({})


@pytest.mark.parametrize("provider", ["", "Not A Slug", "a" * 65])
def test_an_invalid_provider_is_refused_and_registers_nothing(provider):
    with pytest.raises(ValueError):
        registry.register_adapter_factory("other_plan", lambda cfg: None, provider=provider)

    assert "other_plan" not in registry.ADAPTER_FACTORIES
    assert "other_plan" not in provider_names.assigned_kinds()


def test_a_built_in_kind_stays_its_own_provider():
    with pytest.raises(ValueError, match="its own provider"):
        registry.register_adapter_factory("zai", lambda cfg: None, override=True, provider="acme")

    assert "zai" not in registry.ADAPTER_FACTORIES
