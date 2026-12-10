"""The one access check behind every surface that serves or lists models.

Before it existed the same rules were written out six times across the two
inference handlers, the three model listings and the agent catalog. The copies
already disagreed on one point, which id to check, and the handler-level tests
in ``tests/unit/serving/servers/test_model_access_aliases.py`` hold the surfaces to it. These
tests pin the check itself: its reasons, their order, and the id each reads.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serving.model_access import (
    ModelAccessDenial,
    baseline_required_role,
    default_required_role_for_model,
    model_access_denial,
    model_cost_is_unknown_remote,
    route_canonical_model_id,
)

CANONICAL = "canonical-model"


def _route(*, published: bool = True, required_role: str = "free", admin_only: bool = False):
    adapter = SimpleNamespace(config=SimpleNamespace(id=CANONICAL))
    return SimpleNamespace(
        adapters=[(adapter, 1.0)],
        published=published,
        required_role=required_role,
        admin_only=admin_only,
    )


class _RecordingResolver:
    """A visibility resolver that remembers which ids it was asked about."""

    def __init__(self, overrides: dict[str, str]):
        self._overrides = overrides
        self.asked: list[str] = []

    async def get_effective_required_role(self, model_id: str, default_role: str) -> str:
        self.asked.append(model_id)
        return self._overrides.get(model_id, default_role)


def _ctx(**extra) -> dict:
    return {"user_id": "user-1", "role": "pro", **extra}


_ZERO_PRICE = {"prompt": "0", "completion": "0"}
_REMOTE_COMPAT = {"kind": "openai_compat", "base_url": "https://api.example.test/v1"}
_LOCAL_PROXY = {"kind": "openai_compat", "base_url": "http://localhost:8080/v1"}


def _engine(kind: str) -> dict:
    return {"kind": kind, "base_url": "http://localhost:12003/v1"}


@pytest.mark.asyncio
async def test_an_open_model_is_allowed():
    assert await model_access_denial(_route(), CANONICAL, _ctx()) is None


class TestDefaultRequiredRoleForModel:
    """The loader's default tier for a models.yaml entry (issue #1576)."""

    @pytest.mark.parametrize(
        ("model", "role"),
        [
            pytest.param({"pricing": {"prompt": "1.2", "completion": "4.8"}}, "pro", id="paid"),
            pytest.param({"pricing": {"prompt": "market"}}, "pro", id="unparseable-price"),
            pytest.param(
                {"pricing_schedule": {"effective_at": "2026-01-01T00:00:00Z"}},
                "pro",
                id="pricing-schedule",
            ),
            pytest.param(
                {"pricing_source": {"provider": "deepseek", "model": "x"}},
                "pro",
                id="pricing-source",
            ),
            pytest.param(
                {
                    "pricing": _ZERO_PRICE,
                    "route": [
                        {
                            "kind": "openai_compat",
                            "base_url": "http://local",
                            "pricing": {"prompt": "0.3"},
                        },
                        {"kind": "openai_compat", "base_url": "http://cloud"},
                    ],
                },
                "pro",
                id="route-level-price",
            ),
            # Deliberate free-tier access stays a configuration decision: an
            # explicit required_role is never overridden by the cost default.
            pytest.param(
                {"required_role": "free", "route": [_LOCAL_PROXY]},
                "free",
                id="explicit-free-over-unknown-cost",
            ),
            pytest.param(
                {"required_role": "free", "pricing": {"prompt": "2.0"}},
                "free",
                id="explicit-free-over-paid",
            ),
            # The legacy precedence register_route has always applied: the
            # contradictory pair must not open an admin-only model to free users.
            pytest.param(
                {"admin_only": True, "required_role": "free"},
                "admin",
                id="admin-only-beside-explicit-free",
            ),
            # The registry validates and fails closed to admin; the default
            # helper must not swallow the typo.
            pytest.param({"required_role": "freee"}, "freee", id="invalid-explicit-role-untouched"),
        ],
    )
    def test_a_price_or_an_explicit_role_decides_the_role(self, model, role):
        assert default_required_role_for_model({"id": "m", **model}) == role

    @pytest.mark.parametrize(
        ("model", "unknown"),
        [
            # The #1605 gap: an externally billed upstream configured with no
            # pricing metadata and no role cannot be proven free.
            pytest.param(
                {
                    "route": [
                        {
                            "kind": "openrouter",
                            "base_url": "https://openrouter.ai/api/v1",
                            "api_keys": ["${OPENROUTER_API_KEY}"],
                            "provider_model_id": "meta-llama/llama-3.3-70b-instruct",
                        }
                    ]
                },
                True,
                id="remote-route",
            ),
            # Zero user-facing pricing proves nothing about the upstream's cost.
            pytest.param(
                {"pricing": _ZERO_PRICE, "route": [_REMOTE_COMPAT]}, True, id="zero-price-remote"
            ),
            pytest.param(
                {"pricing": _ZERO_PRICE, "route": [_LOCAL_PROXY]}, True, id="zero-price-local-proxy"
            ),
            # The one free-by-construction exemption: a route whose kind names a
            # self-hosted engine API on a local host. An engine API is not a
            # forwarding dialect.
            pytest.param({"route": [_engine("sglang")]}, False, id="sglang-on-a-local-host"),
            pytest.param({"route": [_engine("vllm")]}, False, id="vllm-on-a-local-host"),
            pytest.param({"route": [_engine("ollama")]}, False, id="ollama-on-a-local-host"),
            # The registry fills an omitted route base_url from the top-level
            # config; the classifier mirrors that.
            pytest.param(
                {
                    "provider": "sglang",
                    "base_url": "http://localhost:12003/v1",
                    "route": [{"kind": "sglang", "weight": 1.0}],
                },
                False,
                id="route-inherits-the-model-base-url",
            ),
            # A ${VAR} base_url cannot be classified from the raw config: the
            # registry expands it, this gate must not guess.
            pytest.param(
                {"route": [{"kind": "sglang", "base_url": "${LOCAL_ENGINE_URL}"}]},
                True,
                id="env-template-base-url",
            ),
            # openai_compat on localhost is a forwarding dialect: the proxy can
            # relay to a paid remote provider (audit, 2026-10-20).
            pytest.param({"route": [_LOCAL_PROXY]}, True, id="local-compat-proxy"),
            # Any other kind stays unknown-cost even on a local host; an omitted
            # kind inherits the model's provider.
            pytest.param(
                {"provider": "zai", "route": [{"base_url": "http://127.0.0.1:9000/v1"}]},
                True,
                id="no-kind-on-a-local-host",
            ),
            pytest.param(
                {"route": [{"kind": "openrouter", "base_url": "http://127.0.0.1:9000/v1"}]},
                True,
                id="remote-api-kind-on-a-local-host",
            ),
            pytest.param(
                {"route": [{"kind": "staging", "base_url": "http://127.0.0.1:9000/v1"}]},
                True,
                id="canary-kind-on-a-local-host",
            ),
            # With no route list the registry synthesizes one route from the
            # model's provider and base_url, so the same rule applies.
            pytest.param({"provider": "anthropic"}, True, id="endpointless-anthropic"),
            pytest.param(
                {"base_url": "https://api.example.io/v1"}, True, id="top-level-base-url-only"
            ),
            pytest.param(
                {"provider": "openai_compat", "base_url": "http://localhost:8080/v1"},
                True,
                id="synthesized-compat-proxy",
            ),
            pytest.param(
                {"provider": "sglang", "base_url": "http://localhost:12003/v1"},
                False,
                id="synthesized-local-engine",
            ),
            # One remote route with no pricing metadata is enough: the model as a
            # whole can cost money.
            pytest.param(
                {
                    "route": [
                        _engine("sglang"),
                        {"kind": "openrouter", "base_url": "https://openrouter.ai/api/v1"},
                    ]
                },
                True,
                id="local-engine-beside-a-remote-route",
            ),
        ],
    )
    def test_without_a_price_only_a_local_engine_is_free(self, model, unknown):
        model = {"id": "m", **model}
        assert model_cost_is_unknown_remote(model) is unknown
        assert default_required_role_for_model(model) == ("pro" if unknown else "free")

    @pytest.mark.parametrize("routes", [None, []])
    def test_an_empty_route_list_is_classified_like_an_omitted_one(self, routes):
        # The registry reads ``m.get("route") or [synthesized]``: ``route: []``
        # and ``route: null`` synthesize the same single route from the
        # model-level provider / base_url as an omitted list. An empty list
        # must not read as "no routes, so nothing can cost".
        remote = {"id": "m", "provider": "openai_compat", "base_url": "https://api.example.test/v1"}
        engine = {"id": "m", "provider": "sglang", "base_url": "http://localhost:12003/v1"}
        for base, unknown, role in ((remote, True, "pro"), (engine, False, "free")):
            model = {**base, "route": routes}
            assert model_cost_is_unknown_remote(model) is unknown, model
            assert default_required_role_for_model(model) == role, model

    def test_an_empty_route_list_keeps_explicit_role_and_paid_pricing(self):
        remote = {
            "id": "m",
            "provider": "openai_compat",
            "base_url": "https://api.example.test/v1",
            "route": [],
        }
        assert default_required_role_for_model({**remote, "required_role": "free"}) == "free"
        paid = {**remote, "pricing": {"prompt": "1.0"}}
        assert model_cost_is_unknown_remote(paid) is False
        assert default_required_role_for_model(paid) == "pro"

    @pytest.mark.parametrize("role", ["pro", "internal", "admin"])
    def test_any_other_explicit_role_replaces_admin_only(self, role):
        model = {"id": "legacy", "admin_only": True, "required_role": role}
        assert default_required_role_for_model(model) == role


@pytest.mark.asyncio
async def test_each_reason_is_reported():
    assert (
        await model_access_denial(_route(published=False), CANONICAL, _ctx())
        is ModelAccessDenial.UNPUBLISHED
    )
    assert (
        await model_access_denial(_route(required_role="admin"), CANONICAL, _ctx())
        is ModelAccessDenial.ROLE
    )
    assert (
        await model_access_denial(_route(), CANONICAL, _ctx(disabled_models=[CANONICAL]))
        is ModelAccessDenial.DISABLED
    )
    assert (
        await model_access_denial(_route(), CANONICAL, _ctx(agent_allowed_models=["other"]))
        is ModelAccessDenial.OUTSIDE_GRANT
    )


@pytest.mark.asyncio
async def test_an_unpublished_route_is_refused_before_anything_is_read():
    """A staged route is refused even to an admin, without a visibility lookup."""
    resolver = _RecordingResolver({})

    denial = await model_access_denial(
        _route(published=False), CANONICAL, _ctx(role="admin"), visibility_resolver=resolver
    )

    assert denial is ModelAccessDenial.UNPUBLISHED
    assert resolver.asked == []


@pytest.mark.asyncio
async def test_every_check_reads_the_canonical_id_for_an_alias():
    """Overrides, denylists and grants are all keyed by canonical id."""
    resolver = _RecordingResolver({CANONICAL: "admin"})

    denial = await model_access_denial(
        _route(), "model-alias", _ctx(), visibility_resolver=resolver
    )

    assert denial is ModelAccessDenial.ROLE
    assert resolver.asked == [CANONICAL]
    assert (
        await model_access_denial(_route(), "model-alias", _ctx(disabled_models=[CANONICAL]))
        is ModelAccessDenial.DISABLED
    )
    assert (
        await model_access_denial(_route(), "model-alias", _ctx(agent_allowed_models=[CANONICAL]))
        is None
    )


@pytest.mark.asyncio
async def test_the_override_can_open_a_model_as_well_as_close_it():
    resolver = _RecordingResolver({CANONICAL: "free"})

    denial = await model_access_denial(
        _route(required_role="internal"), CANONICAL, _ctx(), visibility_resolver=resolver
    )

    assert denial is None


@pytest.mark.parametrize("user_ctx", [None, {}, {"role": None}, {"role": ""}])
@pytest.mark.asyncio
async def test_a_caller_without_a_role_is_free(user_ctx):
    assert await model_access_denial(_route(), CANONICAL, user_ctx) is None
    assert (
        await model_access_denial(_route(required_role="pro"), CANONICAL, user_ctx)
        is ModelAccessDenial.ROLE
    )


@pytest.mark.asyncio
async def test_grant_scope_can_be_left_out():
    """The listings and the agent catalog have never applied a grant's list."""
    ctx = _ctx(agent_allowed_models=[])

    assert await model_access_denial(_route(), CANONICAL, ctx) is ModelAccessDenial.OUTSIDE_GRANT
    assert await model_access_denial(_route(), CANONICAL, ctx, grant_scope=False) is None


def test_a_route_without_adapters_falls_back_to_the_name_it_was_found_by():
    route = SimpleNamespace(adapters=[])

    assert route_canonical_model_id(route, "looked-up") == "looked-up"
    assert route_canonical_model_id(_route(), "model-alias") == CANONICAL


def test_baseline_required_role():
    assert baseline_required_role(_route(required_role="pro")) == "pro"
    assert baseline_required_role(_route(required_role="", admin_only=True)) == "admin"
    assert baseline_required_role(_route(required_role="")) == "free"
