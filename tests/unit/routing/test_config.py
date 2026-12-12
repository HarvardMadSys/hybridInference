"""Unit tests for RoutingConfig."""

from __future__ import annotations

import logging

import pytest

from routing import config as routing_config
from routing.config import RoutingConfig, load_routing_config, routing_config_from_data


@pytest.fixture(autouse=True)
def _fresh_orphan_warnings(monkeypatch):
    """Each test sees its orphaned entries for the first time, as a new process would."""
    monkeypatch.setattr(routing_config, "_WARNED_ORPHANS", set())


@pytest.mark.unit
def test_default_router_default_is_fixed():
    cfg = RoutingConfig()
    assert cfg.default_router == "fixed"


@pytest.mark.unit
def test_no_warning_when_only_default_router_used(caplog):
    with caplog.at_level(logging.WARNING, logger="routing.config"):
        RoutingConfig.model_validate({"default_router": "fixed"})
    msgs = [r.getMessage() for r in caplog.records]
    assert not any("deprecated" in m.lower() for m in msgs)


@pytest.mark.unit
def test_routing_parameter_is_the_policy_local_share_without_a_warning(caplog):
    """``routing_parameter`` is where the local share lives, not a legacy block.

    The warning that called it deprecated sent admins to a model's
    ``router_params``, which ``FixedRouter`` ignores, so following it moved the
    split back to the default.
    """
    with caplog.at_level(logging.WARNING, logger="routing.config"):
        cfg = RoutingConfig.model_validate({"routing_parameter": {"local_fraction": 0.3}})
    assert cfg.routing_parameter is not None
    assert cfg.routing_parameter.local_fraction == 0.3
    msgs = [r.getMessage() for r in caplog.records]
    assert not any("deprecated" in m.lower() for m in msgs)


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
def test_whitespace_endpoint_is_dropped(tmp_path, caplog):
    """A whitespace-only endpoint is treated as unset and pruned."""
    yaml_path = tmp_path / "routing.yaml"
    yaml_path.write_text('local_deployment:\n  - endpoint: "   "\n    models:\n      - m1\n')
    with caplog.at_level(logging.WARNING, logger="routing.config"):
        cfg = load_routing_config(yaml_path)
    assert cfg.local_deployment == []


@pytest.mark.unit
def test_a_registered_setting_falls_back_to_its_registered_default(monkeypatch):
    """Row, environment, inline ``:-default``, registered default, then ``""``."""
    from routing.config import _expand_env_value
    from serving.config import app_config
    from tests.fixtures.app_config_store import row

    monkeypatch.delenv("CHUTES_BASE_URL", raising=False)
    monkeypatch.delenv("NOT_A_REGISTERED_NAME", raising=False)
    assert _expand_env_value("${CHUTES_BASE_URL}") == "https://llm.chutes.ai/v1"
    # An inline default, even an empty one, still wins over the registered one.
    assert _expand_env_value("${CHUTES_BASE_URL:-https://inline.example/v1}") == (
        "https://inline.example/v1"
    )
    assert _expand_env_value("${CHUTES_BASE_URL:-}") == ""
    assert _expand_env_value("${NOT_A_REGISTERED_NAME}") == ""

    monkeypatch.setenv("CHUTES_BASE_URL", "https://env.example/v1")
    assert _expand_env_value("${CHUTES_BASE_URL:-https://inline.example/v1}") == (
        "https://env.example/v1"
    )
    app_config._apply(
        {"CHUTES_BASE_URL": row("CHUTES_BASE_URL", "https://db.example/v1")}, boot=True
    )
    assert _expand_env_value("${CHUTES_BASE_URL}") == "https://db.example/v1"


@pytest.mark.unit
def test_a_deployment_on_a_registered_default_is_kept(tmp_path, monkeypatch):
    """It used to expand to "" and be dropped as unset, though the console shows it set."""
    monkeypatch.delenv("CHUTES_BASE_URL", raising=False)
    yaml_path = tmp_path / "routing.yaml"
    yaml_path.write_text(
        "remote_deployment:\n  - endpoint: ${CHUTES_BASE_URL}\n    models:\n      - glm-4.7\n"
    )

    cfg = load_routing_config(yaml_path)

    assert [d.endpoint for d in cfg.remote_deployment] == ["https://llm.chutes.ai/v1"]
