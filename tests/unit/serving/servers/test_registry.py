from __future__ import annotations

from pathlib import Path

import pytest

from routing.routers import FixedRouter
from serving.model_access import baseline_required_role
from serving.servers import registry
from tests.fixtures.model_catalog import register_models_file


@pytest.mark.unit
def test_optional_route_skipped_when_env_base_url_unset(tmp_path, monkeypatch):
    """An optional route whose env-backed base_url is unset is dropped, while the
    model's other routes stay registered — no ``<model>:unknown-api`` endpoint.

    Regression for the glm-5.1 sglang RC leg (base_url ${RC_DEPLOYMENT_URL}):
    an empty base_url used to silently register a dead provider that streamed to
    a host-less ``/v1/chat/completions`` and tripped the circuit breaker.
    """
    yaml_text = (
        "models:\n"
        "  - id: glm-test\n"
        "    name: GLM Test\n"
        "    provider: openai_compat\n"
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://api.example.test/v1\n"
        "      - kind: sglang\n"
        "        weight: 1.0\n"
        "        optional: true\n"
        "        base_url: ${RC_DEPLOYMENT_URL}\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.delenv("RC_DEPLOYMENT_URL", raising=False)

    exe = FixedRouter()
    count, _infos = register_models_file(exe, Path(p))

    assert count == 1
    adapters = exe.routes["glm-test"].adapters
    assert len(adapters) == 1  # optional sglang route dropped, openai_compat kept
    endpoint_ids = [adapter.config.endpoint_id for adapter, _ in adapters]
    assert all("unknown-api" not in eid for eid in endpoint_ids)


@pytest.mark.unit
def test_required_route_missing_base_url_skips_model_when_continue_on_missing_env(
    tmp_path, monkeypatch
):
    """With continue_on_missing_env=True (production bootstrap), a missing
    env-backed base_url skips the model with a warning instead of crashing boot."""
    yaml_text = (
        "models:\n"
        "  - id: oss-test\n"
        "    name: OSS Test\n"
        "    provider: vllm\n"
        "    route:\n"
        "      - kind: vllm\n"
        "        weight: 1.0\n"
        "        base_url: ${SPARK_DEPLOYMENT_URL}\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.delenv("SPARK_DEPLOYMENT_URL", raising=False)

    exe = FixedRouter()
    count, _infos = register_models_file(exe, Path(p), continue_on_missing_env=True)

    assert count == 0
    assert "oss-test" not in exe.routes


@pytest.mark.unit
def test_top_level_env_base_url_unset_skips_default_route(tmp_path, monkeypatch):
    """A top-level env-backed base_url (no explicit ``route:`` list) that
    resolves blank must not register a dead ``<model>:unknown-api`` route.

    Regression for the default/inherited-route path: ``top_cfg["base_url"]`` used
    to be expanded before the route loop, so the empty-base_url guard never saw
    the original ``${VAR}`` template for the synthesized single route.
    """
    yaml_text = (
        "models:\n"
        "  - id: top-level-test\n"
        "    name: Top Level Test\n"
        "    provider: vllm\n"
        "    base_url: ${MISSING_BASE_URL}\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.delenv("MISSING_BASE_URL", raising=False)

    # A required (non-optional) blank base_url fails loudly.
    exe = FixedRouter()
    with pytest.raises(registry.MissingEnvBackedKeyError):
        register_models_file(exe, Path(p))

    # Production bootstrap (continue_on_missing_env=True) skips the model instead.
    exe2 = FixedRouter()
    count, _infos = register_models_file(exe2, Path(p), continue_on_missing_env=True)
    assert count == 0
    assert "top-level-test" not in exe2.routes


@pytest.mark.unit
@pytest.mark.parametrize(
    "routes",
    ["", "    route:\n      - kind: chutes\n        base_url: https://llm.chutes.ai/v1\n"],
    ids=["default-route", "route-list"],
)
def test_an_unset_model_level_api_key_skips_the_model(tmp_path, monkeypatch, routes):
    """A route inheriting the model's ``api_key: ${VAR}`` is held to it like its own.

    Expanded in place, the model-level value reached the route as None, past
    the check that skips a model whose env-backed key is unset: the model was
    registered with no credential and every request went upstream unauthenticated.
    """
    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n"
        "  - id: keyed-model\n"
        "    name: Keyed\n"
        "    provider: chutes\n"
        "    base_url: https://llm.chutes.ai/v1\n"
        "    api_key: ${REPRO_PROVIDER_API_KEY}\n" + routes
    )
    monkeypatch.delenv("REPRO_PROVIDER_API_KEY", raising=False)

    exe = FixedRouter()
    report = registry.ModelLoadReport()
    count, _infos = register_models_file(exe, path, continue_on_missing_env=True, report=report)

    assert count == 0
    assert "keyed-model" not in exe.routes
    assert report.skipped_models == {"keyed-model": []}
    assert report.unset_env_vars == {"REPRO_PROVIDER_API_KEY"}


@pytest.mark.unit
def test_kimi_profile_does_not_support_guided_json():
    """Kimi (Moonshot) speaks OpenAI response_format, not vLLM guided_json."""
    from serving.adapters.profiles import ProviderProfile, supports_guided_json

    assert supports_guided_json(ProviderProfile.KIMI) is False


@pytest.mark.unit
def test_register_compatible_routes_get_distinct_endpoint_ids(tmp_path, monkeypatch):
    """Compatible upstreams get independent endpoint health tracking."""
    yaml_text = (
        "models:\n"
        "  - id: kimi-k2.7\n"
        "    name: Kimi K2.7\n"
        "    provider: kimi\n"
        "    route:\n"
        "      - kind: kimi\n"
        "        weight: 1.0\n"
        "        base_url: ${COMPAT_BASE_URL}\n"
        "        api_keys:\n"
        "          - ${COMPAT_API_KEY}\n"
        '        provider_model_id: "kimi-k2.7"\n'
        "      - kind: kimi\n"
        "        weight: 0.1\n"
        "        base_url: ${MOONSHOT_BASE_URL}\n"
        "        api_keys:\n"
        "          - ${MOONSHOT_API_KEY}\n"
        '        provider_model_id: "kimi-latest"\n'
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.setenv("COMPAT_BASE_URL", "https://api.compat.example/v1")
    monkeypatch.setenv("COMPAT_API_KEY", "sk-compat")
    monkeypatch.setenv("MOONSHOT_BASE_URL", "https://api.moonshot.ai/v1")
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-moonshot")

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    adapters = exe.routes["kimi-k2.7"].adapters
    assert len(adapters) == 2
    compatible, moonshot = adapters[0][0], adapters[1][0]
    assert compatible.config.base_url == "https://api.compat.example/v1"
    assert compatible.config.provider_model_id == "kimi-k2.7"
    # Distinct endpoint IDs keep circuit-breaker / availability tracking separate.
    assert compatible.config.endpoint_id == "kimi-k2.7:compat-api"
    assert moonshot.config.endpoint_id == "kimi-k2.7:moonshot-api"
    assert compatible.config.endpoint_id != moonshot.config.endpoint_id


@pytest.mark.unit
def test_register_skips_missing_single_api_key_in_bootstrap_mode(tmp_path, monkeypatch, caplog):
    yaml_text = (
        "models:\n"
        "  - id: qwen3.6-35b\n"
        "    name: Qwen3.6 35B\n"
        "    provider: sglang\n"
        "    route:\n"
        "      - kind: sglang\n"
        "        weight: 1.0\n"
        "        base_url: http://host.docker.internal:8001\n"
        "        api_key: ${SGLANG_API_KEY}\n"
        "  - id: gpt-5.5\n"
        "    name: GPT-5.5\n"
        "    provider: cliproxy\n"
        "    required_role: internal\n"
        "    route:\n"
        "      - kind: cliproxy\n"
        "        weight: 1.0\n"
        "        base_url: ${CLI_PROXY_BASE_URL}\n"
        "        api_key: ${CLI_PROXY_API_KEY}\n"
        "        provider_model_id: gpt-5.5\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.delenv("SGLANG_API_KEY", raising=False)
    monkeypatch.setenv("CLI_PROXY_BASE_URL", "http://cliproxy.local/v1")
    monkeypatch.setenv("CLI_PROXY_API_KEY", "sk-test")

    exe = FixedRouter()
    with caplog.at_level("WARNING"):
        count, infos = register_models_file(exe, Path(p), continue_on_missing_env=True)

    assert count == 1
    assert "qwen3.6-35b" not in exe.routes
    assert "gpt-5.5" in exe.routes
    assert "Skipping model 'qwen3.6-35b'" in caplog.text
    assert "Traceback" not in caplog.text
    assert [info.model_id for info in infos] == ["gpt-5.5"]


@pytest.mark.unit
def test_register_does_not_register_dynamic_keys_for_skipped_model(tmp_path, monkeypatch):
    from serving.adapters import dynamic_keys

    yaml_text = (
        "models:\n"
        "  - id: mixed-model\n"
        "    name: Mixed Model\n"
        "    provider: zai\n"
        "    route:\n"
        "      - kind: zai\n"
        "        weight: 1.0\n"
        "        base_url: https://api.example.com\n"
        "        api_keys:\n"
        "          - ${LIVE_KEY}\n"
        "      - kind: zai\n"
        "        weight: 0.5\n"
        "        base_url: https://api.example.com\n"
        "        api_keys:\n"
        "          - ${MISSING_KEY}\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.setenv("LIVE_KEY", "live-key")
    monkeypatch.delenv("MISSING_KEY", raising=False)

    exe = FixedRouter()
    register_models_file(exe, Path(p), continue_on_missing_env=True)

    assert "mixed-model" not in exe.routes
    assert "zai" not in dynamic_keys.get_known_providers()
    assert dynamic_keys.get_pools_for_provider("zai") == []


@pytest.mark.unit
def test_embedding_model_single_route_uses_plain_adapter(tmp_path, monkeypatch):
    """When the optional staging route is skipped (key unset), the embedding
    model is left with a single route and keeps using its plain adapter — no
    fallback wrapper, preserving prior behavior.
    """
    from serving.servers.embedding_fallback import FallbackEmbeddingAdapter

    yaml_text = (
        "models:\n"
        "  - id: emb-solo\n"
        "    name: Emb Solo\n"
        "    type: embedding\n"
        "    provider: sglang\n"
        "    context_length: 8192\n"
        "    max_output_length: 0\n"
        "    route:\n"
        "      - kind: sglang\n"
        "        weight: 1.0\n"
        "        base_url: http://local.test/v1\n"
        '        provider_model_id: "BAAI/emb"\n'
        "      - kind: staging\n"
        "        optional: true\n"
        "        base_url: https://staging.test/v1\n"
        "        api_keys:\n"
        "          - ${STAGING_API_KEY}\n"
        '        provider_model_id: "emb-solo"\n'
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    # Unset STAGING_API_KEY -> the optional staging route is dropped at load.
    monkeypatch.delenv("STAGING_API_KEY", raising=False)

    exe = FixedRouter()
    emb: dict = {}
    register_models_file(exe, Path(p), embedding_adapters=emb)

    adapter = emb["emb-solo"]
    assert not isinstance(adapter, FallbackEmbeddingAdapter)
    assert adapter.config.provider == "sglang"


@pytest.mark.unit
def test_two_models_claiming_one_alias_is_reported_without_changing_routing(
    tmp_path, monkeypatch, caplog
):
    """An ambiguous alias is reported, and routing is left exactly as it was.

    `register_route` writes aliases into the route table unconditionally, so
    the second model to claim a name already wins today. Refusing to start
    would turn a deployment that has been serving that way into one that will
    not boot — from a change whose only purpose is to hand the cloud agent a
    translation table.

    So the load warns and carries on, and the *shipped* configuration is what
    CI holds to a stricter standard. Fail-closed at startup is a later,
    separate decision, once the live configs are known clean.
    """
    yaml_text = (
        "models:\n"
        "  - id: model-a\n"
        "    name: Model A\n"
        "    provider: zai\n"
        "    base_url: ${ZAI_BASE_URL}\n"
        "    api_key: ${LLAMA_API_KEY}\n"
        '    aliases: ["shared-name"]\n'
        "  - id: model-b\n"
        "    name: Model B\n"
        "    provider: zai\n"
        "    base_url: ${ZAI_BASE_URL}\n"
        "    api_key: ${LLAMA_API_KEY}\n"
        '    aliases: ["shared-name"]\n'
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.setenv("ZAI_BASE_URL", "http://zai.local")
    monkeypatch.setenv("LLAMA_API_KEY", "sk-test")

    exe = FixedRouter()
    with caplog.at_level("WARNING"):
        register_models_file(exe, Path(p))

    assert any("shared-name" in record.getMessage() for record in caplog.records)
    # Unchanged behaviour: last one loaded still wins, exactly as before.
    assert exe.routes["shared-name"].canonical_model_id == "model-b"


@pytest.mark.unit
def test_an_existing_alias_still_reaches_the_same_adapter(tmp_path, monkeypatch):
    """**The regression this whole change must not cause.**

    The internal catalog is additive: it tells the cloud agent which canonical
    id an alias means. Nothing about how an ordinary request is routed may
    move — same route, same canonical id, same adapter object as the canonical
    id resolves to.

    Asserted on identity, not equality: the alias and the canonical share one
    `RouteConfig` by reference, and a copy would be a behaviour change that
    compares equal.
    """
    yaml_text = (
        "models:\n"
        "  - id: real-model\n"
        "    name: Real Model\n"
        "    provider: zai\n"
        "    base_url: ${ZAI_BASE_URL}\n"
        "    api_key: ${LLAMA_API_KEY}\n"
        '    aliases: ["legacy-name"]\n'
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)
    monkeypatch.setenv("ZAI_BASE_URL", "http://zai.local")
    monkeypatch.setenv("LLAMA_API_KEY", "sk-test")

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    assert exe.routes["legacy-name"] is exe.routes["real-model"]
    assert exe.canonical_id("legacy-name") == "real-model"
    assert exe.routes["legacy-name"].adapters[0][0] is exe.routes["real-model"].adapters[0][0]


@pytest.mark.unit
def test_endpointless_anthropic_defaults_to_pro_through_yaml_registry(tmp_path):
    p = tmp_path / "models.yaml"
    p.write_text(
        "models:\n"
        "  - id: claude-endpointless\n"
        "    name: Claude Endpointless\n"
        "    provider: anthropic\n"
    )

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    assert exe.routes["claude-endpointless"].required_role == "pro"


@pytest.mark.unit
def test_admin_only_model_without_required_role_stays_admin(tmp_path):
    """An omitted role must not weaken the explicit admin_only policy."""
    p = tmp_path / "models.yaml"
    p.write_text(
        "models:\n"
        "  - id: admin-paid\n"
        "    name: Admin Paid\n"
        "    provider: openai_compat\n"
        "    admin_only: true\n"
        "    pricing:\n"
        '      prompt: "2.00"\n'
        '      completion: "8.00"\n'
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://paid.example.test/v1\n"
    )

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    assert exe.routes["admin-paid"].admin_only is True
    assert exe.routes["admin-paid"].required_role == "admin"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("prompt_price", "completion_price"),
    [
        pytest.param("2.00", "8.00", id="paid-route"),
        pytest.param("0", "0", id="zero-priced-remote-route"),
    ],
)
def test_explicit_required_role_still_wins_over_the_pricing_default(
    tmp_path, prompt_price, completion_price
):
    """An explicit ``required_role`` is never overridden by pricing."""
    yaml_text = (
        "models:\n"
        "  - id: sponsored\n"
        "    name: Sponsored\n"
        "    provider: openai_compat\n"
        "    required_role: free\n"
        "    pricing:\n"
        f'      prompt: "{prompt_price}"\n'
        f'      completion: "{completion_price}"\n'
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://sponsored.example.test/v1\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    assert exe.routes["sponsored"].admin_only is False
    assert exe.routes["sponsored"].required_role == "free"


def _admin_only_with_role_yaml(role: str) -> str:
    return (
        "models:\n"
        "  - id: legacy-admin\n"
        "    name: Legacy Admin\n"
        "    provider: openai_compat\n"
        "    admin_only: true\n"
        f"    required_role: {role}\n"
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://legacy.example.test/v1\n"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("role", "gate"),
    [
        # The legacy contradictory pair keeps the model admin-only:
        # ``register_route`` has always read ``admin_only: true`` beside
        # ``required_role: free`` as admin; the parser must not drop
        # ``admin_only`` and publish the model free-tier.
        pytest.param("free", "admin", id="explicit-free-role-stays-admin"),
        # Any other explicit role is the gate, as on dev: admin_only + pro is pro.
        pytest.param("pro", "pro", id="explicit-pro-role-is-pro"),
    ],
)
def test_admin_only_with_an_explicit_role(tmp_path, role, gate):
    p = tmp_path / "models.yaml"
    p.write_text(_admin_only_with_role_yaml(role))

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    route = exe.routes["legacy-admin"]
    assert route.admin_only is True
    assert route.required_role == gate
    assert baseline_required_role(route) == gate


def _unknown_cost_yaml() -> str:
    """The three cost states side by side, none naming ``required_role``."""
    return (
        "models:\n"
        "  - id: zero-priced-remote\n"
        "    name: Zero Priced Remote\n"
        "    provider: openai_compat\n"
        "    pricing:\n"
        '      prompt: "0"\n'
        '      completion: "0"\n'
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://sponsored.example.test/v1\n"
        "  - id: explicit-paid\n"
        "    name: Explicit Paid\n"
        "    provider: openai_compat\n"
        "    pricing:\n"
        '      prompt: "1.20"\n'
        '      completion: "4.80"\n'
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://compat.example.test/v1\n"
        "  - id: unknown-cost-external\n"
        "    name: Unknown Cost External\n"
        "    provider: openrouter\n"
        "    route:\n"
        "      - kind: openrouter\n"
        "        weight: 1.0\n"
        "        base_url: https://openrouter.ai/api/v1\n"
        "        api_keys:\n"
        '          - "${OPENROUTER_API_KEY}"\n'
        "        provider_model_id: meta-llama/llama-3.3-70b-instruct\n"
        "  - id: unknown-cost-local\n"
        "    name: Unknown Cost Local\n"
        "    provider: openai_compat\n"
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: http://localhost:11434/v1\n"
        "  - id: provably-local-engine\n"
        "    name: Provably Local Engine\n"
        "    provider: sglang\n"
        "    route:\n"
        "      - kind: sglang\n"
        "        weight: 1.0\n"
        "        base_url: http://localhost:12003/v1\n"
    )


@pytest.mark.unit
def test_unknown_cost_external_routes_default_to_pro_not_free(tmp_path, monkeypatch):
    """The #1605 conditional gap: an externally billed upstream configured
    with no pricing metadata and no role must not default to free.

    The free default without a pricing block needs more than a local host:
    a localhost compatibility proxy can relay to a paid remote provider,
    so local network placement is not proof of free (audit, 2026-10-20).
    Only a local host serving a self-hosted engine API kind (sglang, vllm)
    keeps the historical ``free`` default; every other unpriced route —
    remote or localhost-forwarding — defaults closed.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    p = tmp_path / "models.yaml"
    p.write_text(_unknown_cost_yaml())

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    # Zero user-facing prices do not prove the upstream is free.
    assert exe.routes["zero-priced-remote"].required_role == "pro"
    assert exe.routes["explicit-paid"].required_role == "pro"
    assert exe.routes["unknown-cost-external"].required_role == "pro"
    # A localhost openai_compat is a forwarding dialect: it defaults closed
    # even though the host is local.
    assert exe.routes["unknown-cost-local"].required_role == "pro"
    # A self-hosted engine API on a local host is the one free-by-construction
    # shape that remains.
    assert exe.routes["provably-local-engine"].required_role == "free"


@pytest.mark.unit
def test_a_scheduled_price_makes_the_model_paid(tmp_path):
    """``pricing_schedule`` windows resolve to non-zero prices at runtime; the
    loader sees only the base ``pricing`` dict, so the schedule itself must
    count as a paid signal."""
    yaml_text = (
        "models:\n"
        "  - id: scheduled\n"
        "    name: Scheduled\n"
        "    provider: openai_compat\n"
        "    pricing:\n"
        '      prompt: "0"\n'
        '      completion: "0"\n'
        "    pricing_schedule:\n"
        '      effective_at: "2026-01-01T00:00:00Z"\n'
        "      default:\n"
        '        prompt: "0"\n'
        '        completion: "0"\n'
        "      windows:\n"
        "        - start: '09:00'\n"
        "          end: '17:00'\n"
        "          pricing:\n"
        '            prompt: "0.10"\n'
        "    route:\n"
        "      - kind: openai_compat\n"
        "        weight: 1.0\n"
        "        base_url: https://sched.example.test/v1\n"
    )
    p = tmp_path / "models.yaml"
    p.write_text(yaml_text)

    exe = FixedRouter()
    register_models_file(exe, Path(p))

    assert exe.routes["scheduled"].required_role == "pro"


def _chat_model(model_id: str, *, weight: float = 1.0, **fields) -> dict:
    route = {"kind": "vllm", "base_url": f"http://{model_id}.example/v1", "weight": weight}
    return {"id": model_id, "provider": "vllm", "route": [route], **fields}


@pytest.mark.parametrize(
    ("models", "name"),
    [
        ([_chat_model("a"), _chat_model("b", aliases=["a"])], "a"),
        ([_chat_model("b", aliases=["a"]), _chat_model("a")], "a"),
        ([_chat_model("a"), _chat_model("a")], "a"),
        ([_chat_model("a", aliases=["x"]), _chat_model("b", aliases=["x"])], "x"),
    ],
    ids=["alias-of-an-id", "id-of-an-alias", "repeated-id", "shared-alias"],
)
def test_a_name_two_entries_claim_is_warned_about(caplog, models, name):
    """The entry that loads last serves it, so the log must say another wanted it."""
    router = FixedRouter()
    with caplog.at_level("WARNING"):
        registry.register_from_models_document(router, {"models": models})

    warnings = [r.getMessage() for r in caplog.records if "is claimed by both" in r.getMessage()]
    assert len(warnings) == 1
    assert f"model name {name!r}" in warnings[0]
    assert router.routes[name].canonical_model_id == models[1]["id"]


def test_a_model_repeating_its_own_names_is_not_warned_about(caplog):
    with caplog.at_level("WARNING"):
        registry.register_from_models_document(
            FixedRouter(), {"models": [_chat_model("a", aliases=["a", "x", "x"])]}
        )
    assert "is claimed by both" not in caplog.text


@pytest.mark.parametrize("type_field", ["type", "model_type"])
def test_a_completion_model_is_a_chat_route_whose_adapters_are_typed_completion(type_field):
    """A base model serves /v1/completions from the chat route table, and every
    chat surface reads its type from its adapters to refuse it."""
    router = FixedRouter()
    embedding_adapters: dict = {}

    registry.register_from_models_document(
        router, {"models": [_chat_model("base", **{type_field: "completion"})]}, embedding_adapters
    )

    assert {adapter.config.model_type for adapter, _ in router.routes["base"].adapters} == {
        "completion"
    }
    assert embedding_adapters == {}


@pytest.mark.parametrize("type_field", ["type", "model_type"])
def test_an_embedding_models_adapter_is_typed_embedding_whichever_field_names_it(type_field):
    embedding_adapters: dict = {}

    registry.register_from_models_document(
        FixedRouter(),
        {"models": [_chat_model("emb", **{type_field: "embedding"})]},
        embedding_adapters,
    )

    assert embedding_adapters["emb"].config.model_type == "embedding"


def test_a_chat_model_without_a_usable_route_is_reported(monkeypatch, caplog):
    """Its requests are answered 404, so the log and the administrator are told why."""
    monkeypatch.delenv("REPRO_BASE_URL", raising=False)
    skipped = _chat_model("only-optional")
    skipped["route"][0] |= {"optional": True, "base_url": "${REPRO_BASE_URL}"}
    models = [_chat_model("served"), _chat_model("parked", weight=0, aliases=["p"]), skipped]
    router = FixedRouter()
    report = registry.ModelLoadReport()

    with caplog.at_level("WARNING"):
        count, infos = registry.register_from_models_document(
            router, {"models": models}, report=report
        )

    assert (count, set(router.routes)) == (1, {"served"})
    assert report.skipped_models == {"parked": ["p"], "only-optional": []}
    for model_id in ("parked", "only-optional"):
        assert f"Model {model_id!r} is not served" in caplog.text
    # A route added in Admin can still serve them, under their own router settings.
    assert [info.model_id for info in infos] == ["served", "parked", "only-optional"]
