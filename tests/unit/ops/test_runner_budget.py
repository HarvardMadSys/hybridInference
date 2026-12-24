"""Exercise the CI budget steps and the benchmark without launching nested test runs."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ops.ci import benchmark_workers as bench

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def steps():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    return {
        step["name"]: step["run"]
        for job in ("test", "frontend-quality")
        for step in jobs[job]["steps"]
        if "run" in step
    }


@pytest.mark.parametrize("name", ["backend-quality", "test"])
def test_backend_environment_selects_the_requested_python(name):
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"][name]
    install = next(s for s in job["steps"] if s.get("name") == "Install dependencies")
    assert 'uv venv --python "${PYTHON_VERSION}"' in install["run"]


@pytest.mark.parametrize(
    ("runner", "budget", "workers"),
    [
        ("github-hosted", "4", None),
        ("self-hosted", None, 2),
        ("self-hosted", "1", 1),
        ("self-hosted", "4", 4),
        ("self-hosted", "8", 8),
        ("self-hosted", "0", 2),
        ("self-hosted", "9", 2),
        ("self-hosted", "4\nINJECTED=1", 2),
        ("", "8", 2),
    ],
)
def test_workflow_worker_selection(steps, runner, budget, workers, tmp_path):
    output = tmp_path / "env"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_WORKSPACE": str(ROOT),
        "GITHUB_ENV": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "CI_RUNNER_NAME": "fixture",
        "CI_RUNNER_ARCH": "X64",
        "RUNNER_ENVIRONMENT": runner,
    }
    if budget is not None:
        env["CI_RUNNER_CPU_BUDGET"] = budget
    stubs = 'nproc() { echo 32; }\nnpm() { echo "npm $*"; }\n'
    subprocess.run(
        ["bash", "-c", stubs + steps["Select pytest worker budget"]], env=env, check=True
    )
    assert output.read_text() == f"PYTEST_WORKERS={workers or 32}\n"
    frontend = subprocess.check_output(
        ["bash", "-c", stubs + steps["Run frontend tests"]],
        cwd=ROOT / "apps/frontend",
        env=env,
        text=True,
    )
    assert frontend.splitlines()[-1] == "npm run test" + (
        f" -- --maxWorkers={workers}" if workers else ""
    )


def test_benchmark_rotates_fixed_suite_and_counts_passes(monkeypatch, capsys):
    calls = []

    def pytest_run(command, *, cwd, env, stdout, check):
        assert check and cwd == ROOT
        assert env["PYTEST_ADDOPTS"] == "" and env["TEST_DB_PORT"] == "1"
        assert "--dist=loadfile" in command and "not external and not dbtest" in command
        assert "tests/unit/routing" in command
        calls.append(int(command[command.index("-n") + 1]))
        Path(command[-1].removeprefix("--junitxml=")).write_text(
            '<testsuite><testcase name="passes"/><testcase><skipped/></testcase></testsuite>'
        )

    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CI_RUNNER_CPU_BUDGET", "8")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    monkeypatch.setattr(bench, "checkout", lambda _: ("abc", None))
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=iter(range(12)).__next__))
    monkeypatch.setattr(subprocess, "run", pytest_run)
    bench.main(["--suite", "routing", "--repeats", "2"])
    report = json.loads(capsys.readouterr().out)
    assert calls == [2, 4, 8, 4, 8, 2]
    assert report["revision"] == "abc" and report["runner"]["cpu_budget"] == 8
    assert report["passed"] == 1
    assert [r["workers"] for r in report["results"]] == [2, 4, 8]
    for result in report["results"]:
        assert result["wall_seconds"] == [1, 1]
        assert result["median_wall_seconds"] == result["tests_per_second"] == 1


def test_failed_db_trial_stops_without_results(monkeypatch, capsys):
    def fail(command, *, env, check, **kwargs):
        assert check and command[:2] == ["ops/dev/test-db-local.sh", "run"]
        assert env["TEST_DB_WORKERS"] == "2" and "TEST_DB_LOCAL_NAME" not in env
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setenv("TEST_DB_LOCAL_NAME", "shared_test_db")
    monkeypatch.setenv("CI_RUNNER_CPU_BUDGET", "8")
    monkeypatch.setattr(bench, "checkout", lambda _: ("abc", None))
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(SystemExit, match="2"):
        bench.main(["--suite", "db"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "options", [["--workers", "0"], ["--workers", "9"], ["--repeats", "0"], []]
)
def test_benchmark_rejects_invalid_or_over_budget_runs(monkeypatch, options):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setenv("CI_RUNNER_CPU_BUDGET", "4")
    monkeypatch.setattr(bench, "checkout", lambda _: pytest.fail("must refuse before testing"))
    with pytest.raises(SystemExit, match="2"):
        bench.main(["--suite", "routing", *options])


def test_dirty_trial_detects_edits_even_with_unchanged_git_status(monkeypatch, tmp_path):
    monkeypatch.setattr(bench, "ROOT", tmp_path)
    monkeypatch.setattr(
        subprocess, "check_output", lambda cmd, **kw: "abc" if kw.get("text") else b"?? a\0"
    )
    (tmp_path / "a").write_text("first")
    with pytest.raises(ValueError, match="clean checkout"):
        bench.checkout(False)
    before = bench.checkout(True)
    (tmp_path / "a").write_text("second")
    assert bench.checkout(True) != before
