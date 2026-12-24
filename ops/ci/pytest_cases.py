"""Optional, controller-only CI test evidence. Never change the original pytest result."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPORT = "CI_PYTEST_REPORT"
REPLAY = "CI_PYTEST_DIAGNOSE"


def pytest_configure(config: Any) -> None:
    """Consume the opt-in once; workers and tests spawning pytest must not overwrite it."""
    output = os.environ.pop(REPORT, None)
    if os.environ.get("PYTEST_PLUGINS") == __name__:
        del os.environ["PYTEST_PLUGINS"]
    if output and not hasattr(config, "workerinput"):
        replay = os.environ.pop(REPLAY, "") == "1" and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
        config.pluginmanager.register(CaseReport(Path(output).absolute(), replay))


def case_id(node: str) -> str:
    """Parameter IDs can contain literal input data. Keep only a stable suffix."""
    name, separator, parameter = node.partition("[")
    if not separator:
        return name
    return f"{name}[{hashlib.sha256(parameter.encode()).hexdigest()[:16]}]"


def _diagnose(nodes: list[str], root: Path) -> dict[str, Any]:
    """Run only these exact unit cases once, in a new process with the same interpreter."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "probe.json"
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    __name__,
                    "-q",
                    "-n",
                    "0",
                    "-m",
                    "not external and not dbtest",
                    "--",
                    *nodes,
                ],
                cwd=root,
                env={
                    **os.environ,
                    REPORT: str(out),
                    REPLAY: "0",
                    "PYTEST_FILE_DURATIONS_OUTPUT": "",
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                timeout=45,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"status": "timed_out"}
        if not out.is_file() or proc.returncode not in (0, 1):
            return {"status": "inconclusive"}
        results = json.loads(out.read_text(encoding="utf-8"))["cases"]
        if set(results) != {case_id(node) for node in nodes}:
            return {"status": "selection_changed"}
        return {
            "status": "completed",
            "passed_on_replay": sorted(k for k, v in results.items() if v["outcome"] == "passed"),
        }


class CaseReport:
    """Aggregate setup/call/teardown, including xdist reports received by the controller."""

    def __init__(self, path: Path, replay: bool) -> None:
        self.path = path
        self.replay = replay
        self.cases: dict[str, dict[str, Any]] = {}

    def pytest_runtest_logreport(self, report: Any) -> None:
        case = self.cases.setdefault(report.nodeid, {"seconds": 0.0, "outcome": "incomplete"})
        case["seconds"] += report.duration
        if report.failed:
            case.update(outcome="failed", phase=report.when)
        elif case["outcome"] != "failed" and (report.skipped or report.when == "call"):
            case["outcome"] = report.outcome

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        # In particular, a passing replay is not a successful first attempt.
        try:
            data: dict[str, Any] = {
                "version": 1,
                "suite": "pytest",
                "python": sys.version.split()[0],
                "workers": os.getenv("PYTEST_WORKERS"),
                "exitstatus": int(exitstatus),
                "cases": {case_id(node): case for node, case in self.cases.items()},
            }
            self.path.write_text(json.dumps(data), encoding="utf-8")
            failed = [n for n, c in self.cases.items() if c.get("phase") == "call"]
            if (
                self.replay
                and exitstatus == 1
                and 0 < len(failed) == session.testsfailed <= 5
                and all(n.startswith(("tests/", "distributions/")) and ".py::" in n for n in failed)
            ):
                probe = _diagnose(failed, session.config.rootpath)
                data["diagnostic"] = probe
                self.path.write_text(json.dumps(data), encoding="utf-8")
                print(
                    f"CI diagnostic: {probe['status']}; "
                    f"{len(probe.get('passed_on_replay', []))}/{len(failed)} passed on replay. "
                    "Original failure retained.",
                    file=sys.stderr,
                )
        except Exception as exc:
            print(f"CI test evidence unavailable ({type(exc).__name__})", file=sys.stderr)
