"""Compare serial pytest runs on one checkout; emit JSON only on complete success."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from statistics import median

from ops.ci.runner_budget import MAX_WORKERS, cpu_budget

ROOT = Path(__file__).resolve().parents[2]
DB_HELPER = "ops/dev/test-db-local.sh"
SUITES = ("routing", "shard-1", "shard-2", "shard-3", "shard-4", "non-db", "db")


def checkout(allow_dirty: bool) -> tuple[str, str | None]:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    changes = subprocess.check_output(
        ["git", "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"], cwd=ROOT
    )
    if not changes:
        return revision, None
    if not allow_dirty:
        raise ValueError("use a clean checkout or --allow-dirty for a local trial")

    # Status alone cannot catch another edit to an already modified file.
    digest = hashlib.sha256(changes)
    for entry in changes.split(b"\0")[:-1]:
        path = ROOT / os.fsdecode(entry[3:])
        if path.is_symlink():
            digest.update(os.fsencode(path.readlink()))
        elif path.is_file():
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return revision, digest.hexdigest()


def suite_files(suite: str) -> list[str]:
    if suite == "routing":
        return ["tests/unit/routing"]
    if not suite.startswith("shard-"):
        return []  # pytest's configured testpaths, filtered by marker
    partitioner = [sys.executable, "ops/ci/partition_pytest_files.py"]
    help_text = subprocess.check_output([*partitioner, "--help"], cwd=ROOT, text=True)
    if "--tier" in help_text.split():
        partitioner.extend(["--tier", "unit"])
    files = subprocess.check_output(
        [*partitioner, "--shard-count", "4", "--shard-index", suite[-1]],
        cwd=ROOT,
        text=True,
    ).splitlines()
    if not files:
        raise ValueError("empty pytest shard")
    return files


def trial_env(workers: int, db: bool) -> dict[str, str]:
    env = dict(os.environ, PYTEST_ADDOPTS="", TESTS_ALLOW_DOTENV="0")
    if db:
        env.pop("TEST_DB_LOCAL_NAME", None)
        env.update(TEST_DB_WORKERS=str(workers), TEST_DB_LOCAL_PYTHON=sys.executable)
    else:
        env.update(TEST_DB_HOST="localhost", TEST_DB_PORT="1", TEST_DB_REQUIRED="1")
    return env


def measure(workers: int, files: list[str], db: bool) -> tuple[float, list[tuple[str, str]]]:
    env = trial_env(workers, db)
    if db:
        # Keep the checkout-specific advisory lock through preparation AND pytest.
        command = [DB_HELPER, "run"]
    else:
        command = [sys.executable, "-m", "pytest", "-q", "-n", str(workers), "--dist=loadfile"]
        command.extend(["-m", "not external and not dbtest", *files])

    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "pytest.xml"
        start = time.perf_counter()
        subprocess.run(
            [*command, f"--junitxml={report}"], cwd=ROOT, env=env, stdout=sys.stderr, check=True
        )
        elapsed = time.perf_counter() - start
        xml = ET.parse(report)
        passed = sorted(
            (case.get("classname", ""), case.get("name", ""))
            for case in xml.iter("testcase")
            if case.find("skipped") is None
        )
        if not passed or xml.find(".//failure") is not None or xml.find(".//error") is not None:
            raise ValueError("pytest did not report a successful, nonempty suite")
        return elapsed, passed


def benchmark(args: argparse.Namespace) -> dict:
    environment = os.getenv("RUNNER_ENVIRONMENT", "local")
    managed = environment == "self-hosted" or "CI_RUNNER_CPU_BUDGET" in os.environ
    budget = cpu_budget() if managed else None
    max_workers = max(args.workers)
    if budget is not None and max_workers > budget:
        raise ValueError(f"requested workers exceed this runner's budget ({budget})")

    revision, dirty = checkout(args.allow_dirty)

    def verify_checkout() -> None:
        if checkout(args.allow_dirty) != (revision, dirty):
            raise ValueError("checkout changed during benchmark")

    files = suite_files(args.suite)
    if args.suite == "db":
        # `env` prepares all worker copies under the same lock. Discard its exports.
        subprocess.run(
            [DB_HELPER, "env"],
            cwd=ROOT,
            env=trial_env(max_workers, db=True),
            stdout=subprocess.DEVNULL,
            check=True,
        )
        verify_checkout()

    timings = {n: [] for n in args.workers}
    baseline = None
    for i in range(args.repeats):
        # Rotate the starting count so the same configuration isn't always cold.
        offset = i % len(args.workers)
        for n in args.workers[offset:] + args.workers[:offset]:
            print(f"{args.suite}: round {i + 1}, workers={n}", file=sys.stderr)
            elapsed, passed = measure(n, files, args.suite == "db")
            verify_checkout()
            if baseline is not None and passed != baseline:
                raise ValueError("passing test selection changed during benchmark")
            baseline = passed
            timings[n].append(elapsed)

    return {
        "revision": revision,
        "dirty_sha256": dirty,
        "suite": args.suite,
        "passed": len(baseline),
        "runner": {
            "environment": environment,
            "name": os.getenv("RUNNER_NAME"),
            "os": platform.system(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "logical_cpus": os.cpu_count(),
            "cpu_budget": budget,
        },
        "results": [
            {
                "workers": n,
                "wall_seconds": [round(t, 3) for t in times],
                "median_wall_seconds": round(median(times), 3),
                "tests_per_second": round(len(baseline) / median(times), 3),
            }
            for n, times in timings.items()
        ],
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=SUITES, required=True)
    parser.add_argument(
        "--workers", nargs="+", type=int, choices=range(1, MAX_WORKERS + 1), default=[2, 4, 8]
    )
    parser.add_argument("--repeats", type=int, choices=range(1, 11), default=3)
    parser.add_argument("--allow-dirty", action="store_true", help="fingerprint local changes")
    args = parser.parse_args(argv)
    if len(set(args.workers)) != len(args.workers):
        parser.error("worker counts must be distinct")
    try:
        print(json.dumps(benchmark(args), indent=2))
    except (OSError, ValueError, ET.ParseError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
