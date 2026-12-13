"""Unit tests for RuntimeSettings (TTL cache, fallback, type coercion)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.config.runtime_settings import (
    RUNTIME_SETTINGS_REGISTRY,
    RuntimeSettings,
    get_runtime_settings_instance,
)


@pytest.fixture
def mock_store():
    store = MagicMock()
    store.get_setting = AsyncMock(return_value=None)
    store.set_setting = AsyncMock()
    store.list_settings = AsyncMock(return_value=[])
    return store


@pytest.fixture
def rt(mock_store):
    return RuntimeSettings(mock_store, ttl=30.0)


class TestCoerce:
    @pytest.mark.parametrize(
        ("raw", "value_type", "expected"),
        [
            pytest.param("true", "bool", True, id="bool-true"),
            pytest.param("True", "bool", True, id="bool-true-capitalized"),
            pytest.param("1", "bool", True, id="bool-one"),
            pytest.param("yes", "bool", True, id="bool-yes"),
            pytest.param("false", "bool", False, id="bool-false"),
            pytest.param("0", "bool", False, id="bool-zero"),
            pytest.param("no", "bool", False, id="bool-no"),
            pytest.param("42", "int", 42, id="int"),
            pytest.param("3.14", "float", 3.14, id="float"),
            pytest.param("hello", "str", "hello", id="str"),
            pytest.param(None, "bool", None, id="none"),
        ],
    )
    def test_coerce(self, rt, raw, value_type, expected):
        value = rt._coerce(raw, value_type)
        assert value == expected
        assert type(value) is type(expected)


class TestFallback:
    async def test_unknown_key_raises(self, rt):
        with pytest.raises(KeyError):
            await rt.get_bool("nonexistent_key")


class TestInvalidate:
    async def test_invalidate_cache_clears_all(self, rt, mock_store):
        mock_store.get_setting.return_value = {
            "key": "signup_enabled",
            "value": "false",
            "value_type": "bool",
        }
        await rt.get_bool("signup_enabled")
        rt.invalidate_cache()
        mock_store.get_setting.return_value = {
            "key": "signup_enabled",
            "value": "true",
            "value_type": "bool",
        }
        val = await rt.get_bool("signup_enabled")
        assert val is True


class TestSingleton:
    def test_get_raises_when_not_initialized(self):
        import serving.config.runtime_settings as mod

        old = mod._runtime_settings
        try:
            mod._runtime_settings = None
            with pytest.raises(RuntimeError):
                get_runtime_settings_instance()
        finally:
            mod._runtime_settings = old


class TestCacheWarmup:
    async def test_warmup_bad_key_does_not_prevent_others(self, mock_store):
        """A per-key exception during warmup leaves the other keys in cache."""
        import contextlib

        async def get_setting_side_effect(key):
            if key == "signup_enabled":
                raise RuntimeError("simulated DB error")
            return None

        mock_store.get_setting.side_effect = get_setting_side_effect

        rt = RuntimeSettings(mock_store, ttl=30.0)
        keys = list(RUNTIME_SETTINGS_REGISTRY)
        for key in keys:
            with contextlib.suppress(Exception):
                await rt.get_bool(key)

        for key in keys:
            if key == "signup_enabled":
                continue
            found, _ = rt.get_cached(key)
            assert found, f"Cache miss for {key!r} after partial warmup"
