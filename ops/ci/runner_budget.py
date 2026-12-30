"""Per-runner pytest and Vitest allocation, never inferred from host visibility."""

import os
import sys

DEFAULT_WORKERS = 2
MAX_WORKERS = 8


def cpu_budget() -> int:
    """Accept only a single canonical worker count from the runner service."""
    raw = os.environ.get("CI_RUNNER_CPU_BUDGET", "")
    if raw in map(str, range(1, MAX_WORKERS + 1)):
        return int(raw)
    if raw:
        print(
            f"Invalid CI_RUNNER_CPU_BUDGET (expected 1-{MAX_WORKERS}); using {DEFAULT_WORKERS}",
            file=sys.stderr,
        )
    return DEFAULT_WORKERS


if __name__ == "__main__":
    # GitHub-hosted jobs keep their native defaults and bypass this script.
    print(cpu_budget() if os.getenv("RUNNER_ENVIRONMENT") == "self-hosted" else DEFAULT_WORKERS)
