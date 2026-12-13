"""Tests for the conservative CI change classifier."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ops.ci.classify_changes import (
    Classification,
    classify,
    compute_changed_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CLASSIFIER = REPO_ROOT / "ops/ci/classify_changes.py"


def _true_categories(result: Classification) -> set[str]:
    return {name for name, value in result.as_outputs().items() if value == "true"}


def test_backend_sources_and_tests_map_to_backend() -> None:
    source = classify(["apps/backend/routing/routers.py"])
    tests = classify(["tests/unit/test_router.py"])

    assert _true_categories(source) == {"backend", "python_tests", "tutorial_e2e"}
    assert source.docker_matrix() == ["backend"]
    assert _true_categories(tests) == {"backend", "python_tests"}
    assert tests.docker_matrix() == []


@pytest.mark.parametrize(
    "path",
    [
        "distributions/example/README.md",
        "distributions/example/config/models.json",
        "distributions/example/smoke.py",
        "distributions/example/fixtures/fake-openai-provider/server.py",
        "distributions/example/fixtures/fake-openai-provider/Dockerfile",
    ],
)
def test_runnable_example_changes_run_both_smoke_layers(path: str) -> None:
    # The example also carries the module the Site UI container checks compile,
    # so any change to it runs those checks as well.
    result = classify([path])
    assert _true_categories(result) == {"backend", "python_tests", "site_ui", "tutorial_e2e"}
    assert result.docker_matrix() == ["backend"]


@pytest.mark.parametrize(
    "path",
    [
        "distributions/example/frontend/site-ui/client.tsx",
        "distributions/example/frontend/site-ui/styles.css",
        "distributions/example/frontend/site-ui/public/site-assets/example/mark.svg",
        "distributions/example/frontend/site-ui/README.md",
    ],
)
def test_example_site_ui_module_runs_the_frontend_and_container_checks(path: str) -> None:
    # The only job that compiles this module is Site UI Containers, and the
    # frontend's own tests stage and resolve it. Classified as backend-only, a
    # broken example module merged without either running.
    result = classify([path])
    assert _true_categories(result) == {
        "backend",
        "frontend",
        "python_tests",
        "site_ui",
        "tutorial_e2e",
    }
    assert result.docker_matrix() == ["frontend", "backend"]


@pytest.mark.parametrize(
    "path",
    [
        "deploy/docker/site-ui/.built-in-ui",
        "apps/frontend/scripts/site-ui/prepare-module.mjs",
        "apps/frontend/scripts/site-ui/prepare-module.test.ts",
    ],
)
def test_site_ui_build_inputs_run_the_container_checks(path: str) -> None:
    result = classify([path])
    assert _true_categories(result) == {"frontend", "site_ui", "tutorial_e2e"}
    assert result.docker_matrix() == ["frontend"]
    assert result.full is False


def test_shared_serving_change_triggers_backend() -> None:
    result = classify(["apps/backend/serving/config/settings.py"])
    assert _true_categories(result) == {
        "backend",
        "python_tests",
        "tutorial_e2e",
    }
    assert result.docker_matrix() == ["backend"]


@pytest.mark.parametrize(
    ("path", "site_ui"),
    [
        # `.dockerignore` decides what of the frontend tree reaches the Site UI
        # builds; Compose is not an input of them.
        (".dockerignore", True),
        ("deploy/docker/docker-compose.yml", False),
    ],
)
def test_docker_shared_change(path: str, site_ui: bool) -> None:
    result = classify([path])
    expected = {"docker_shared", "python_tests", "tutorial_e2e"}
    assert _true_categories(result) == (expected | {"site_ui"} if site_ui else expected)
    assert result.docker_matrix() == ["frontend", "backend"]


@pytest.mark.parametrize(
    ("path", "category", "matrix"),
    [
        ("deploy/docker/Dockerfile.frontend", "frontend", ["frontend"]),
        ("deploy/docker/Dockerfile.backend", "backend", ["backend"]),
    ],
)
def test_image_specific_dockerfile_change(path: str, category: str, matrix: list[str]) -> None:
    result = classify([path])
    expected = {category, "python_tests"}
    if category in {"frontend", "backend"}:
        expected.add("tutorial_e2e")
    if category == "frontend":
        expected.add("site_ui")
    assert _true_categories(result) == expected
    assert result.docker_matrix() == matrix


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        "Makefile",
        "README.md",  # repo-root README is a Dockerfile COPY input, not docs
        ".github/workflows/ci.yml",
        "config/models.yaml",
        "distributions/example-site/overlay.yaml",
    ],
)
def test_full_triggers(path: str) -> None:
    result = classify([path])
    assert result.full is True
    assert result.python_tests is True
    assert "full" in _true_categories(result)
    assert result.docker_matrix() == ["frontend", "backend"]


def test_makefile_full_trigger_also_selects_tutorial_e2e() -> None:
    result = classify(["Makefile"])

    assert result.full is True
    assert result.tutorial_e2e is True


@pytest.mark.parametrize(
    "path",
    [
        "apps/frontend/README.md",  # non-root markdown is documentation
        "LICENSE",
        "some/deep/NOTES.md",
        "docs/agents/specs/2026-01-01-example-design.md",  # excluded from the Sphinx build
        # Overlay doc-site source: exempt from the distributions/ full trigger,
        # markdown and non-markdown alike.
        "distributions/example-site/content/docs/docs/source/quickstart.md",
        "distributions/example-site/content/docs/docs/Makefile",
        "distributions/example-site/content/docs/docs/source/_static/custom.css",
    ],
)
def test_docs_only_changes_are_security_only(path: str) -> None:
    result = classify([path])
    assert _true_categories(result) == {"security_only"}
    assert result.full is False
    assert result.docker_matrix() == []


@pytest.mark.parametrize(
    "path",
    [
        "docs/developer/architecture.md",
        "docs/user/batches.md",
        "docs/operator/routing.md",
        "docs/index.rst",
        "docs/conf.py",
        "docs/_static/custom.css",
        "docs/locale/zh_CN/LC_MESSAGES/operator/routing.po",
    ],
)
def test_sphinx_source_changes_add_the_docs_build(path: str) -> None:
    # The doc site builds `docs` with `sphinx-build -W`, so its source tree
    # must gate the docs build -- and nothing else.
    result = classify([path])
    assert _true_categories(result) == {"docs", "security_only"}
    assert result.full is False
    assert result.docker_matrix() == []


def test_router_tutorial_reruns_the_contract_it_documents() -> None:
    # The page states the example's commands and pins its model id, sentinel and
    # published port. As plain docs it could contradict them on a docs-only
    # change and stay green, so it triggers the backend acceptance path -- while
    # still gating the Sphinx build like the rest of the doc site.
    result = classify(["docs/operator/router-tutorial.md"])

    assert _true_categories(result) == {
        "backend",
        "docs",
        "python_tests",
        "tutorial_e2e",
    }
    assert result.docker_matrix() == ["backend"]
    assert result.full is False


def test_routing_guide_reruns_the_demo_it_documents() -> None:
    # ROUTING.md states the RouteWise demo's commands, ports and replies, and
    # backend tests pin them. As plain docs a ROUTING.md-only change would skip
    # those tests, so it takes the backend path like the router tutorial.
    result = classify(["ROUTING.md"])

    assert _true_categories(result) == {"backend", "python_tests"}
    assert result.docker_matrix() == ["backend"]
    assert result.full is False


@pytest.mark.parametrize(
    "path",
    [
        "apps/frontend/src/app/signup/page.tsx",
        "apps/frontend/src/app/dashboard/playground/page.tsx",
        "apps/frontend/src/components/features/admin/AdminTabNav.tsx",
        "apps/frontend/src/components/ui/InputField.tsx",
        "apps/frontend/src/lib/api/auth.ts",
        "apps/frontend/src/lib/utils/errors.ts",
    ],
)
def test_tutorial_frontend_surfaces_select_e2e(path: str) -> None:
    result = classify([path])

    assert _true_categories(result) == {"frontend", "site_ui", "tutorial_e2e"}
    assert result.docker_matrix() == ["frontend"]


@pytest.mark.parametrize(
    "path",
    [
        "apps/backend/serving/storage/database.py",
        "apps/backend/serving/utils/email_blocklist.py",
        "apps/backend/serving/utils/token_utils.py",
        "apps/backend/serving/http.py",
        "apps/backend/serving/servers/routers/auth_routes.py",
        "apps/backend/serving/servers/routers/completions_cost.py",
        "apps/backend/serving/servers/routers/routing_info.py",
        "apps/backend/serving/servers/routers/admin/stats.py",
        "apps/backend/serving/servers/routers/playground.py",
        "apps/backend/serving/servers/routers/site_config.py",
        "apps/backend/serving/observability/tracked_tasks.py",
        "apps/backend/serving/admin/provider_key_probe.py",
        "apps/backend/serving/analytics/geo_demand.py",
    ],
)
def test_tutorial_backend_surfaces_select_e2e(path: str) -> None:
    result = classify([path])

    assert result.backend is True
    assert result.python_tests is True
    assert result.tutorial_e2e is True
    assert result.docker_matrix()[0] == "backend"


def test_whole_application_trees_select_tutorial_e2e() -> None:
    frontend = classify(["apps/frontend/src/app/page.tsx"])
    backend = classify(["apps/backend/serving/servers/routers/health.py"])

    assert frontend.tutorial_e2e is True
    assert backend.tutorial_e2e is True


def test_docs_build_does_not_suppress_application_categories() -> None:
    result = classify(["docs/operator/routing.md", "apps/frontend/src/app/page.tsx"])
    assert _true_categories(result) == {"docs", "frontend", "site_ui", "tutorial_e2e"}
    assert result.docker_matrix() == ["frontend"]


def test_unknown_path_forces_full() -> None:
    result = classify(["ops/ci/partition_pytest_files.py"])
    assert result.full is True
    assert "unknown paths force full" in result.reason


def test_unknown_path_still_reports_recognized_narrow_categories() -> None:
    result = classify(["apps/frontend/src/app/page.tsx", ".gitignore"])
    assert result.full is True  # .gitignore is unrecognized
    assert result.frontend is True  # but the frontend signal is still surfaced
    assert result.security_only is False


def test_none_diff_forces_full() -> None:
    result = classify(None)
    assert result.full is True
    assert result.python_tests is True
    assert "diff unavailable" in result.reason


def test_empty_diff_forces_full() -> None:
    result = classify([])
    assert result.full is True
    assert result.python_tests is True
    assert "empty diff" in result.reason


def test_rename_considers_both_old_and_new_paths() -> None:
    # A rename surfaces (via --no-renames) as old + new; classification must
    # reflect both endpoints.
    result = classify(["apps/frontend/old.tsx", "apps/backend/new.py"])
    assert result.frontend is True
    assert result.backend is True


def test_mixed_images_use_stable_matrix_order() -> None:
    result = classify(["apps/backend/serving/config/settings.py", "apps/frontend/src/app/page.tsx"])
    assert result.docker_matrix() == ["frontend", "backend"]


def test_path_normalization_strips_leading_dot_slash() -> None:
    assert _true_categories(classify(["./apps/frontend/src/x.ts"])) == {
        "frontend",
        "site_ui",
        "tutorial_e2e",
    }


def test_cli_writes_outputs_and_json(tmp_path: Path) -> None:
    changed = tmp_path / "changed.txt"
    changed.write_text("apps/frontend/src/x.tsx\n", encoding="utf-8")
    output = tmp_path / "github_output.txt"

    result = subprocess.run(
        [
            sys.executable,
            str(CLASSIFIER),
            "--changed-files-file",
            str(changed),
            "--github-output",
            str(output),
            "--print-json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["frontend"] == "true"
    assert payload["full"] == "false"
    assert json.loads(payload["docker_matrix"]) == ["frontend"]

    written = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines() if line
    )
    assert written["frontend"] == "true"
    assert written["site_ui"] == "true"
    assert written["docs"] == "false"
    assert written["security_only"] == "false"
    assert written["docker_matrix"] == '["frontend"]'


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")


def _rev(repo: Path, ref: str = "HEAD") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", ref],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_compute_changed_files_push_range(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "apps/backend").mkdir(parents=True)
    (tmp_path / "apps/backend/base.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")
    before = _rev(tmp_path)

    (tmp_path / "apps/frontend").mkdir(parents=True)
    (tmp_path / "apps/frontend/page.tsx").write_text("export {}\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "change")
    head = _rev(tmp_path)

    files = compute_changed_files(tmp_path, "push", None, None, before, head)
    assert files == ["apps/frontend/page.tsx"]
    assert _true_categories(classify(files)) == {"frontend", "site_ui", "tutorial_e2e"}


def test_compute_changed_files_zero_base_returns_none(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "file.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "base")

    files = compute_changed_files(tmp_path, "push", None, None, "0" * 40, _rev(tmp_path))
    assert files is None  # first push / unknown base -> caller forces full


def test_push_endpoint_diff_sees_files_dropped_by_force_push(tmp_path: Path) -> None:
    # Regression: a force / non-fast-forward push must be diffed endpoint-to-
    # endpoint (before..sha), not three-dot (merge-base..sha). A diverged new
    # tip that drops the old tip's backend file would otherwise look
    # frontend-only.
    _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("base\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "common ancestor")
    ancestor = _rev(tmp_path)

    # Old tip: adds a backend file.
    (tmp_path / "apps/backend").mkdir(parents=True)
    (tmp_path / "apps/backend/service.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "old tip backend")
    before = _rev(tmp_path)

    # New tip diverges from the common ancestor and adds only a frontend file.
    _git(tmp_path, "checkout", "-q", "-b", "newtip", ancestor)
    (tmp_path / "apps/frontend").mkdir(parents=True)
    (tmp_path / "apps/frontend/page.tsx").write_text("export {}\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "new tip frontend")
    sha = _rev(tmp_path)

    files = compute_changed_files(tmp_path, "push", None, None, before, sha)
    assert files is not None
    result = classify(files)
    # Endpoint diff reveals both the removed backend file and the added frontend
    # file; three-dot would have missed the backend deletion.
    assert result.backend is True
    assert result.frontend is True
