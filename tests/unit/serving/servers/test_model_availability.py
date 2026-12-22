"""A model skipped for missing configuration says so in its 404, to an administrator."""

from __future__ import annotations

import textwrap

import pytest

from routing.routers import FixedRouter
from serving.servers.model_availability import (
    reset,
)
from serving.servers.registry import ModelLoadReport
from tests.fixtures.model_catalog import register_models_file


@pytest.fixture(autouse=True)
def _forget_skipped_models():
    yield
    reset()


def test_the_registry_reports_what_it_skipped(tmp_path, monkeypatch) -> None:
    for key in ("SKIP_TEST_KEY", "SKIP_TEST_BASE", "SKIP_TEST_POOL_A", "SKIP_TEST_POOL_B"):
        monkeypatch.delenv(key, raising=False)
    models = tmp_path / "models.yaml"
    models.write_text(
        textwrap.dedent(
            """
            models:
              - id: needs-key
                name: needs-key
                aliases: [needs-key-latest]
                route:
                  - kind: openai_compat
                    base_url: https://api.example/v1
                    api_key: ${SKIP_TEST_KEY}
              - id: needs-base
                name: needs-base
                route:
                  - kind: openai_compat
                    base_url: ${SKIP_TEST_BASE}
              - id: needs-pool
                name: needs-pool
                route:
                  - kind: openai_compat
                    base_url: https://api.example/v1
                    api_keys:
                      - ${SKIP_TEST_POOL_A}
                      - ${SKIP_TEST_POOL_B}
              - id: fine
                name: fine
                route:
                  - kind: openai_compat
                    base_url: https://api.example/v1
            """
        )
    )
    report = ModelLoadReport()

    _count, infos = register_models_file(
        FixedRouter(), models, continue_on_missing_env=True, report=report
    )

    assert [info.model_id for info in infos] == ["fine"]
    assert report.skipped_models == {
        "needs-key": ["needs-key-latest"],
        "needs-base": [],
        "needs-pool": [],
    }
    assert report.unset_env_vars == {
        "SKIP_TEST_KEY",
        "SKIP_TEST_BASE",
        "SKIP_TEST_POOL_A",
        "SKIP_TEST_POOL_B",
    }
