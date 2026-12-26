"""Unit tests for RoutingConfig."""

from __future__ import annotations

import logging

import pytest

from routing import config as routing_config
from routing.config import load_routing_config, routing_config_from_data


@pytest.fixture(autouse=True)
def _fresh_orphan_warnings(monkeypatch):
    """Each test sees its orphaned entries for the first time, as a new process would."""
    monkeypatch.setattr(routing_config, "_WARNED_ORPHANS", set())


@pytest.mark.unit
def test_unset_endpoint_is_dropped_not_fatal(tmp_path, monkeypatch, caplog):
    """An unset ${VAR} endpoint is pruned, leaving healthy endpoints loadable."""
    monkeypatch.delenv("RC_DEPLOYMENT_URL", raising=False)
    monkeypatch.setenv("ZAI_BASE_URL", "https://zai.example")
    yaml_path = tmp_path / "routing.yaml"
    yaml_path.write_text(
        "local_deployment:\n"
        "  - endpoint: ${RC_DEPLOYMENT_URL}\n"
        "    models:\n"
        "      - orphan-model\n"
        "remote_deployment:\n"
        "  - endpoint: ${ZAI_BASE_URL}\n"
        "    models:\n"
        "      - glm-4.7\n"
    )
    with caplog.at_level(logging.WARNING, logger="routing.config"):
        cfg = load_routing_config(yaml_path)
    # The blank local endpoint is dropped; the healthy remote one survives.
    assert cfg.local_deployment == []
    assert [d.endpoint for d in cfg.remote_deployment] == ["https://zai.example"]
    msgs = [r.getMessage() for r in caplog.records]
    assert any("orphan-model" in m for m in msgs)


@pytest.mark.unit
def test_an_orphaned_entry_is_warned_about_once(caplog):
    """The policy is parsed on every read of it; Admin's live view reads it every few seconds."""
    orphaned = {"local_deployment": [{"endpoint": "", "models": ["orphan-model"]}]}
    another = {"local_deployment": [{"endpoint": " ", "models": ["other-model"]}]}
    with caplog.at_level(logging.DEBUG, logger="routing.config"):
        for document in (orphaned, orphaned, orphaned, another):
            assert routing_config_from_data(document).local_deployment == []

    lines = [
        (r.levelname, "other-model" in r.getMessage())
        for r in caplog.records
        if "unset/blank endpoint" in r.getMessage()
    ]
    assert lines == [("WARNING", False), ("DEBUG", False), ("DEBUG", False), ("WARNING", True)]


@pytest.mark.unit
def test_a_deployment_on_a_fallback_default_is_kept(tmp_path, monkeypatch):
    """A variable resolved through ``resolve_default`` keeps its deployment."""
    monkeypatch.delenv("CHUTES_BASE_URL", raising=False)
    yaml_path = tmp_path / "routing.yaml"
    yaml_path.write_text(
        "remote_deployment:\n  - endpoint: ${CHUTES_BASE_URL}\n    models:\n      - glm-4.7\n"
    )

    cfg = load_routing_config(
        yaml_path,
        resolve_default=lambda key: (
            "https://llm.chutes.ai/v1" if key == "CHUTES_BASE_URL" else None
        ),
    )

    assert [d.endpoint for d in cfg.remote_deployment] == ["https://llm.chutes.ai/v1"]


@pytest.mark.unit
def test_custom_resolve_var_overrides_environment(monkeypatch):
    """An injected ``resolve_var`` takes precedence over ``os.environ``."""
    monkeypatch.setenv("ZAI_BASE_URL", "https://env.example")
    cfg = routing_config_from_data(
        {"remote_deployment": [{"endpoint": "${ZAI_BASE_URL}", "models": ["glm-4.7"]}]},
        resolve_var=lambda key: "https://db.example" if key == "ZAI_BASE_URL" else None,
    )

    assert [d.endpoint for d in cfg.remote_deployment] == ["https://db.example"]
