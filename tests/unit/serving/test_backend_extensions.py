"""Trusted backend extensions load before consumers and use the shared factory."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from serving import agent_access, extensions
from serving.adapters import ModelConfig, OpenAICompatAdapter, dynamic_keys
from serving.servers import bootstrap, registry


@pytest.fixture(autouse=True)
def isolated_registries(monkeypatch):
    """Extension registrations are process-global, but tests must not leak them."""
    monkeypatch.delenv("BACKEND_EXTENSIONS", raising=False)
    monkeypatch.setattr(extensions, "_loaded_modules", set())
    monkeypatch.setattr(registry, "ADAPTER_FACTORIES", {})
    monkeypatch.setattr(
        registry, "RESERVED_PROVIDER_LABELS", set(registry.RESERVED_PROVIDER_LABELS)
    )
    dynamic_keys.reset()
    agent_access.reset_agent_access_policy()
    yield
    dynamic_keys.reset()
    agent_access.reset_agent_access_policy()


def _config(provider="example_extension", **extra):
    return {
        "id": "example-model",
        "name": "Example model",
        "provider": provider,
        "base_url": "https://api.example.test/v1",
        "endpoint_id": "example-model:example-api",
        **extra,
    }


def _factory(cfg):
    return OpenAICompatAdapter(ModelConfig(**cfg))


def test_extensions_import_and_register_once_in_configured_order(monkeypatch):
    first, second = Mock(), Mock()
    importer = Mock(side_effect=[SimpleNamespace(register=first), SimpleNamespace(register=second)])
    monkeypatch.setattr(extensions.importlib, "import_module", importer)
    monkeypatch.setenv("BACKEND_EXTENSIONS", " deployments.first , deployments.second ")

    extensions.load_backend_extensions()
    extensions.load_backend_extensions()

    assert [call.args[0] for call in importer.call_args_list] == [
        "deployments.first",
        "deployments.second",
    ]
    first.assert_called_once_with()
    second.assert_called_once_with()


@pytest.mark.parametrize("configured", ["../module.py", "module:register", "a,a"])
def test_invalid_extension_configuration_fails(monkeypatch, configured):
    monkeypatch.setenv("BACKEND_EXTENSIONS", configured)
    with pytest.raises(RuntimeError):
        extensions.load_backend_extensions()


@pytest.mark.parametrize("register", [None, 7, AsyncMock(), Mock(side_effect=ValueError("bad"))])
def test_bad_registration_fails_closed(monkeypatch, register):
    monkeypatch.setenv("BACKEND_EXTENSIONS", "deployment.extension")
    monkeypatch.setattr(
        extensions.importlib, "import_module", Mock(return_value=SimpleNamespace(register=register))
    )
    with pytest.raises(RuntimeError, match="Failed to load backend extension"):
        extensions.load_backend_extensions()
    assert extensions._loaded_modules == set()


@pytest.mark.asyncio
async def test_bootstrap_loads_extensions_after_env_and_before_consumers(monkeypatch):
    events = []

    def load_env():
        events.append("env")
        monkeypatch.setenv("BACKEND_EXTENSIONS", "deployment.extension")

    def register():
        events.append("extension")
        registry.register_adapter_factory("example_extension", _factory)
        agent_access.register_agent_access_policy(lambda _: ["agent.use"])

    def first_consumer():
        events.append("consumer")
        assert "example_extension" in registry.ADAPTER_FACTORIES
        assert agent_access.resolve_agent_access_permissions(user_id="user_1", role="pro") == [
            "agent.use"
        ]
        raise RuntimeError("stop before services start")

    monkeypatch.setattr(bootstrap, "load_dotenv", load_env)
    monkeypatch.setattr(bootstrap, "setup_logging", lambda: None)
    monkeypatch.setattr(bootstrap, "get_settings", first_consumer)
    monkeypatch.setattr(
        extensions.importlib, "import_module", Mock(return_value=SimpleNamespace(register=register))
    )

    with pytest.raises(RuntimeError, match="stop before services start"):
        await bootstrap.initialize()

    assert events == ["env", "extension", "consumer"]


def test_extension_registers_agent_access_only_once(monkeypatch):
    def register():
        agent_access.register_agent_access_policy(lambda _: ["agent.use"])

    monkeypatch.setenv("BACKEND_EXTENSIONS", "deployment.extension")
    monkeypatch.setattr(
        extensions.importlib, "import_module", Mock(return_value=SimpleNamespace(register=register))
    )

    extensions.load_backend_extensions()
    extensions.load_backend_extensions()

    assert agent_access.resolve_agent_access_permissions(user_id="user_1", role="pro") == [
        "agent.use"
    ]


@pytest.mark.asyncio
async def test_bootstrap_does_not_continue_after_extension_failure(monkeypatch):
    consumer = Mock()
    monkeypatch.setattr(bootstrap, "load_dotenv", lambda: None)
    monkeypatch.setattr(bootstrap, "setup_logging", lambda: None)
    monkeypatch.setattr(bootstrap, "get_settings", consumer)
    monkeypatch.setenv("BACKEND_EXTENSIONS", "deployment.missing")
    monkeypatch.setattr(extensions.importlib, "import_module", Mock(side_effect=ImportError))

    with pytest.raises(RuntimeError, match="Failed to load backend extension"):
        await bootstrap.initialize()

    consumer.assert_not_called()


def test_builtin_override_is_explicit_and_logged(caplog):
    factory = Mock(side_effect=_factory)
    with pytest.raises(ValueError, match="requires override=True"):
        registry.register_adapter_factory("zai", factory)
    with caplog.at_level(logging.INFO):
        registry.register_adapter_factory("zai", factory, override=True)
    config = _config("zai")

    adapter = registry._make_adapter("zai", config)

    factory.assert_called_once_with(config)
    assert factory.call_args.args[0] is not config
    assert adapter.config.provider_profile is None
    assert "built-in override: True" in caplog.text


def test_wrapped_async_registration_is_rejected(monkeypatch):
    async def async_register():
        pass

    monkeypatch.setenv("BACKEND_EXTENSIONS", "deployment.extension")
    monkeypatch.setattr(
        extensions.importlib,
        "import_module",
        Mock(return_value=SimpleNamespace(register=lambda: async_register())),
    )
    with pytest.raises(RuntimeError, match="Failed to load backend extension"):
        extensions.load_backend_extensions()
    assert extensions._loaded_modules == set()


@pytest.mark.parametrize("override", [False, True])
def test_registered_factory_cannot_be_replaced(override):
    registry.register_adapter_factory("example_extension", _factory)
    with pytest.raises(ValueError, match="already registered"):
        registry.register_adapter_factory("example_extension", _factory, override=override)


@pytest.mark.parametrize("kind", ["", "router", "openai", "not.a.kind", "UPPERCASE", "a" * 65])
def test_invalid_or_synthetic_kinds_cannot_be_registered(kind):
    with pytest.raises(ValueError):
        registry.register_adapter_factory(kind, _factory, override=True)


def test_non_callable_factory_is_rejected():
    with pytest.raises(TypeError, match="must be callable"):
        registry.register_adapter_factory("example_extension", None)
