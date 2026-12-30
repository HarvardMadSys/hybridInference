"""Exercise the CI budget steps and the benchmark without launching nested test runs."""

import json
import os
import subprocess
import sys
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


@pytest.mark.parametrize("tier_args", [[], ["--tier", "unit"]])
def test_benchmark_shard_matches_checked_out_partitioner(monkeypatch, tier_args):
    def partition(command, *, cwd, text):
        assert cwd == ROOT and text
        assert command[:2] == [sys.executable, "ops/ci/partition_pytest_files.py"]
        if command[2:] == ["--help"]:
            return "--tier {all,unit,db}" if tier_args else "--shard-count N"
        assert command[2:] == [*tier_args, "--shard-count", "4", "--shard-index", "3"]
        return "tests/unit/test_a.py\ntests/unit/test_b.py\n"

    monkeypatch.setattr(subprocess, "check_output", partition)
    assert bench.suite_files("shard-3") == ["tests/unit/test_a.py", "tests/unit/test_b.py"]


def test_db_helper_uses_pinned_python_under_lock_for_both_modules(tmp_path):
    python = tmp_path / "pinned python"
    python.write_text('#!/bin/bash\n: >&7 || exit 1\nprintf "%s\\n" "$*"\n')
    python.chmod(0o755)
    # Simulate the running container and its advisory-lock session without Docker.
    stubs = """
docker() {
  case "$*" in
    *State.Status*) echo running ;;
    *Id*) echo container ;;
    *pg_isready*) return 0 ;;
    *psql*) read -r query; echo t; cat >/dev/null ;;
    *) return 1 ;;
  esac
}
"""
    commands = subprocess.check_output(
        ["bash", "-c", stubs + "source ops/dev/test-db-local.sh run"],
        cwd=ROOT,
        env={
            "PATH": os.defpath,
            "UV_RUN": "false",
            "TEST_DB_LOCAL_PYTHON": str(python),
            "TEST_DB_LOCAL_NAME": "fixture_test_db",
            "TEST_DB_WORKERS": "2",
        },
        text=True,
        timeout=10,
    )
    assert commands.splitlines() == [
        f"-m tests.fixtures.postgres prepare --workers 2 --owner {ROOT}",
        "-m pytest -n 2 --dist loadfile -q -rs -m dbtest and not external",
    ]


def test_db_preflight_is_untimed_and_uses_largest_allowed_count(monkeypatch, capsys):
    calls = []

    def db_run(command, *, cwd, env, stdout, check):
        assert check and cwd == ROOT and command[0] == "ops/dev/test-db-local.sh"
        assert env["TEST_DB_LOCAL_PYTHON"] == sys.executable and "TEST_DB_LOCAL_NAME" not in env
        calls.append((command[1], env["TEST_DB_WORKERS"]))
        if command[1] == "env":
            assert stdout == subprocess.DEVNULL
            return
        Path(command[-1].removeprefix("--junitxml=")).write_text(
            '<testsuite><testcase name="passes"/></testsuite>'
        )

    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.delenv("CI_RUNNER_CPU_BUDGET", raising=False)
    monkeypatch.setenv("TEST_DB_LOCAL_NAME", "shared_test_db")
    monkeypatch.setenv("TEST_DB_LOCAL_PYTHON", "wrong-python")
    monkeypatch.setattr(bench, "checkout", lambda _: ("abc", None))
    monkeypatch.setattr(bench, "time", SimpleNamespace(perf_counter=iter(range(4)).__next__))
    monkeypatch.setattr(subprocess, "run", db_run)
    bench.main(["--suite", "db", "--workers", "1", "2", "--repeats", "1"])
    report = json.loads(capsys.readouterr().out)
    assert calls == [("env", "2"), ("run", "1"), ("run", "2")]
    assert report["runner"]["cpu_budget"] == 2
    assert [r["wall_seconds"] for r in report["results"]] == [[1], [1]]


@pytest.mark.parametrize("failure", ["env", "drift", "run"])
def test_failed_db_benchmark_stops_without_results(monkeypatch, capsys, failure):
    calls = []

    def fail(command, *, check, **kwargs):
        assert check
        calls.append(command[1])
        if command[1] == failure:
            raise subprocess.CalledProcessError(1, command)

    def checkout(_):
        return ("changed" if failure == "drift" and calls else "abc", None)

    monkeypatch.setenv("CI_RUNNER_CPU_BUDGET", "8")
    monkeypatch.setattr(bench, "checkout", checkout)
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(SystemExit, match="2"):
        bench.main(["--suite", "db"])
    assert calls == (["env", "run"] if failure == "run" else ["env"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("budget", "options"),
    [
        ("4", ["--workers", "0"]),
        ("4", ["--workers", "9"]),
        ("4", ["--repeats", "0"]),
        ("4", []),
        (None, ["--workers", "1", "3"]),
    ],
)
def test_benchmark_rejects_invalid_or_over_budget_runs(monkeypatch, budget, options):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    if budget is None:
        monkeypatch.delenv("CI_RUNNER_CPU_BUDGET", raising=False)
    else:
        monkeypatch.setenv("CI_RUNNER_CPU_BUDGET", budget)
    monkeypatch.setattr(bench, "checkout", lambda _: pytest.fail("must refuse before testing"))
    with pytest.raises(SystemExit, match="2"):
        bench.main(["--suite", "db", *options])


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
