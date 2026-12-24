"""Check real xdist reports, failed-node selection and the diagnostic safety limits."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from ops.ci import pytest_cases as cases

ROOT = Path(__file__).resolve().parents[3]


def test_first_failure_cannot_pass_on_a_successful_diagnostic(tmp_path: Path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    # Simulate a hook leaving the controller outside the root before replay.
    (tmp_path / "conftest.py").write_text(
        """import os, pytest

@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session):
    if not hasattr(session.config, "workerinput"):
        os.chdir(session.config.rootpath / "tests")
"""
    )
    (tests / "test_signal.py").write_text(
        """import pytest
from pathlib import Path

@pytest.mark.parametrize("key", ["private-input"])
def test_once(key):
    if not Path("fired").exists():
        Path("fired").touch()
        pytest.fail("private-trace")

def test_other():
    with Path("other").open("a") as f:
        f.write("called")
"""
    )
    path = tmp_path / "cases.json"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "PYTEST_PLUGINS": "ops.ci.pytest_cases",
        "GITHUB_RUN_ATTEMPT": "1",
        cases.REPORT: str(path),
        cases.REPLAY: "1",
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n", "2", "tests/test_signal.py"],
        env=env,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1, result.stderr + result.stdout
    raw = path.read_text()
    assert "private-input" not in raw and "private-trace" not in raw
    report = json.loads(raw)
    assert report["exitstatus"] == 1
    assert len(report["cases"]) == 2
    node = cases.case_id("tests/test_signal.py::test_once[private-input]")
    assert report["cases"][node]["outcome"] == "failed"
    assert report["cases"][node]["seconds"] > 0
    assert report["diagnostic"] == {"status": "completed", "passed_on_replay": [node]}
    assert (tmp_path / "other").read_text() == "called"


@pytest.mark.parametrize(
    ("enabled", "count", "phase", "code"),
    [
        (False, 1, "call", 1),
        (True, 6, "call", 1),
        (True, 1, "setup", 1),
        (True, 1, "teardown", 1),
        (True, 1, "call", 2),
        (True, 0, "call", 0),
    ],
)
def test_never_replay_ineligible_failures(tmp_path, monkeypatch, enabled, count, phase, code):
    monkeypatch.setattr(cases, "_diagnose", lambda *_: pytest.fail("unexpected diagnostic"))
    report = cases.CaseReport(tmp_path / "cases.json", enabled)
    for i in range(count):
        report.pytest_runtest_logreport(
            SimpleNamespace(
                nodeid=f"tests/test_sample.py::test_{i}", failed=True, when=phase, duration=0.1
            )
        )
    report.pytest_sessionfinish(
        SimpleNamespace(testsfailed=count, config=SimpleNamespace(rootpath=tmp_path)), code
    )
    assert "diagnostic" not in json.loads(report.path.read_text())


def test_workflow_keeps_db_and_frontend_evidence_out_of_the_replay():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    steps = {s.get("name"): s for s in jobs["test"]["steps"]}
    db = steps["Run isolated PostgreSQL integration tests"]["env"]
    units = steps["Run tests (sharded)"]["env"]
    assert cases.REPLAY not in db
    assert units[cases.REPLAY] == "1"
    assert db["PYTEST_PLUGINS"] == units["PYTEST_PLUGINS"] == cases.__name__
    for job, field in (("test", cases.REPORT), ("frontend-quality", "CI_VITEST_REPORT")):
        steps = jobs[job]["steps"]
        (upload,) = [s for s in steps if "case timings and outcomes" in s.get("name", "")]
        assert upload["continue-on-error"] and "!cancelled()" in upload["if"]
        assert {s["env"][field] for s in steps if field in s.get("env", {})} == {
            upload["with"]["path"]
        }
        assert upload["with"]["name"].startswith(
            "ci-cases-${{ github.run_id }}-${{ github.run_attempt }}-"
        )
