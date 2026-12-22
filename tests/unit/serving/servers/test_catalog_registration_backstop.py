"""A stored catalog isolates invalid model entries at startup and never stops boot.

Startup reads the catalog from the database, where Admin keeps it, and Admin
runs in the same process: a catalog every worker refused to start on would
lock the administrator out with the gateway. A catalog whose top-level JSON or
credential rules fail serves nothing; individual invalid model entries are
logged and skipped so every remaining valid model (before and after the bad
entry, with its per-model router configuration intact) keeps serving while an
administrator repairs or removes the broken entry.
"""

from __future__ import annotations

import logging

import pytest

from routing.routers import FixedRouter
from serving.servers import bootstrap, model_availability


def _model(model_id: str, **route_fields) -> dict:
    return {
        "id": model_id,
        "name": model_id,
        "provider": "openai_compat",
        "router": "fixed",
        "route": [
            {
                "kind": "openai_compat",
                "weight": 1.0,
                "base_url": f"https://{model_id}.example/v1",
                **route_fields,
            }
        ],
    }


def _catalog(middle: dict) -> dict:
    return {"models": [_model("valid-before"), middle, _model("valid-after")]}


def _serve(monkeypatch, document) -> None:
    monkeypatch.setattr(bootstrap, "get_document", lambda kind: document)


def _errors(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


# --- startup never stops on a stored catalog, and isolates bad model entries ---


@pytest.mark.parametrize(
    "middle",
    [
        _model("invalid-middle", provider="Not A Slug!"),
        _model("invalid-middle", include_usage_in_stream="false"),
        _model("invalid-middle", embeddings_path="/v1/../embeddings"),
        {**_model("invalid-middle"), "router": "skylark"},
        _model("invalid-middle", kind="sglang", deployment_type="self_hosted", admission="nimbus"),
    ],
    ids=[
        "provider label",
        "capability flag",
        "embeddings path",
        "router",
        "nimbus without lease socket",
    ],
)
async def test_startup_skips_a_refused_entry_and_serves_valid_models_around_it(
    monkeypatch, caplog, middle
):
    model_availability.reset()
    before = {
        **_model("valid-before"),
        "router": "routewise",
        "router_params": {"latency_slo_sec": 2.5},
    }
    after = _model("valid-after")
    _serve(monkeypatch, {"models": [before, {**middle, "aliases": ["bad-alias"]}, after]})
    router = FixedRouter()

    embedding, infos = await bootstrap._init_router_and_models(router)

    assert embedding == {}
    assert set(router.routes) == {"valid-before", "valid-after"}
    assert [(info.model_id, info.router, info.router_params) for info in infos] == [
        ("valid-before", "routewise", {"latency_slo_sec": 2.5}),
        ("valid-after", "fixed", None),
    ]
    assert any("invalid-middle" in message for message in _errors(caplog))
    assert "unavailable because this deployment's configuration is incomplete" in (
        model_availability.model_not_found_detail("invalid-middle", user_ctx={"role": "admin"})
    )
    assert "unavailable because this deployment's configuration is incomplete" in (
        model_availability.model_not_found_detail("bad-alias", user_ctx={"role": "admin"})
    )
    assert (
        model_availability.model_not_found_detail("invalid-middle", user_ctx={"role": "free"})
        == "Model 'invalid-middle' not found"
    )


async def test_startup_survives_a_catalog_that_is_not_json(monkeypatch, caplog):
    for name in ("MODEL_CATALOG",):
        monkeypatch.setenv(name, "models:\n  - id: yaml-not-json\n")
    router = FixedRouter()

    assert await bootstrap._init_router_and_models(router) == ({}, [])

    assert router.routes == {}
    assert any("must be a valid JSON object" in message for message in _errors(caplog))


async def test_startup_does_not_serve_an_inline_credential_admin_refuses(monkeypatch, caplog):
    secret = "sk-live-inline-0099"
    model = _model("inline", api_key=secret)
    _serve(monkeypatch, {"models": [model]})
    router = FixedRouter()

    assert await bootstrap._init_router_and_models(router) == ({}, [])

    assert router.routes == {}
    assert "must reference a separate secret setting" in caplog.text
    assert secret not in caplog.text


async def test_startup_keeps_serving_a_catalog_that_holds_a_cookie_inline(monkeypatch, caplog):
    """Stored before cookies counted as credentials: Admin no longer saves one, startup serves it."""
    cookie = "sid=inline-session-0099"
    _serve(monkeypatch, {"models": [_model("served")], "session_cookies": {"chat": cookie}})
    router = FixedRouter()

    _embedding, infos = await bootstrap._init_router_and_models(router)

    assert set(router.routes) == {"served"}
    assert [info.model_id for info in infos] == ["served"]
    assert _errors(caplog) == []
    assert cookie not in caplog.text


# --- a route a cleared key setting leaves with no key is not served ------------


def _clear_zai_api_key(monkeypatch) -> None:
    """The environment still holds the key; a stored empty row clears it."""
    from serving.config import app_config
    from serving.config.app_config_store import ConfigRow

    monkeypatch.setenv("ZAI_API_KEY", "removed-but-still-in-env")
    for index in range(1, 21):
        monkeypatch.delenv(f"ZAI_API_KEY{index}", raising=False)
    row = ConfigRow(key="ZAI_API_KEY", value="", secret=True, source="admin", updated_by="a")
    app_config._STATE.effective["ZAI_API_KEY"] = row
    app_config._STATE.generation += 1


def _zai_model() -> dict:
    return {
        "id": "glm-cleared",
        "name": "glm-cleared",
        "provider": "zai",
        "route": [
            {
                "kind": "zai",
                "weight": 1.0,
                "base_url": "https://api.z.example/v1",
                "api_key": "${ZAI_API_KEY}",
            }
        ],
    }


@pytest.mark.parametrize(
    ("shared", "served"),
    [(frozenset({"zai"}), True), (frozenset(), False), (None, True)],
    ids=["keys-tab-key", "no-key-anywhere", "unknown"],
)
async def test_startup_serves_a_cleared_route_only_when_boot_gives_it_a_key(
    monkeypatch, shared, served
):
    _clear_zai_api_key(monkeypatch)
    _serve(monkeypatch, {"models": [_model("valid-before"), _zai_model()]})
    router = FixedRouter()

    await bootstrap._init_router_and_models(router, shared_db_key_providers=shared)

    assert "valid-before" in router.routes
    assert ("glm-cleared" in router.routes) is served


async def test_shared_db_key_providers_is_unknown_when_the_read_fails(monkeypatch, caplog):
    async def fail(store):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("serving.adapters.dynamic_keys.providers_with_shared_db_keys", fail)

    assert await bootstrap._shared_db_key_providers(object()) is None
    assert "database unavailable" in caplog.text


async def test_router_registry_unregister_model_cleans_up_canonical_and_aliases():
    from routing.model_router_registry import ModelRouterRegistry

    router = FixedRouter()
    reg = ModelRouterRegistry(
        models_config={
            "bad": {"router_params": {"local_fraction": 2}},
            "bad-alias": {"router_params": {"local_fraction": 2}},
            "good": {},
        },
        default_router_name="fixed",
        alias_to_model={"bad-alias": "bad"},
        shared_fixed_router=router,
    )
    with pytest.raises(ValueError):
        reg.get_router("bad")
    reg.unregister_model("bad")
    assert not reg.has_model("bad")
    assert not reg.has_model("bad-alias")
    assert reg.get_router("good") is router
