"""Inventory private deployment metadata in this public repository.

A direct-tree guard, not a publication filter: ``make test`` runs it through
``tests/unit/ops/test_private_surface_sweep.py``. It fails on any finding.

    uv run python ops/admin/private_surface_sweep.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PATTERNS: dict[str, re.Pattern[str]] = {
    "personal mailbox": re.compile(
        r"\b[A-Za-z0-9._%+-]+@(?:gmail|googlemail|outlook|hotmail|live|icloud|"
        r"me|yahoo|qq|163|126|foxmail)\.(?:com|me)\b",
        re.IGNORECASE,
    ),
    "personal home path": re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/[A-Za-z0-9._-]+"),
    "internal hostname": re.compile(
        r"\b(?:internal|internaldoc|staging-internal)\.[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
        r"|\b(?:spark[12]|freeinference-direct|h200|holygpu\d*[a-z0-9]*|rtx6000[a-z0-9-]*|gpu\d+|cxl)\b"
    ),
    "cluster path": re.compile(r"(?:/n)?/(?:net)?scratch/[A-Za-z0-9_./-]+"),
    "documented admin password": re.compile(
        r"`?admin@admin\.com`?\s*(?:/|:)\s*`?admin\b", re.IGNORECASE
    ),
    "cloudflare identifier": re.compile(r'(?:account_id|database_id)\s*=\s*"[0-9a-f-]{32,}"'),
}

GUARDS = {
    "ops/admin/private_surface_sweep.py",
    "tests/unit/ops/test_private_surface_sweep.py",
}

IGNORED_VALUES = {
    "/home/agent",
    "/home/somebody",
    # Placeholder in docs/developer/staging.md ("/home/to/dir"), not a person.
    "/home/to",
    # Synthetic user in tests and sanitized historical worktree examples.
    "/home/dev",
}

_SNIFF_BYTES = 8192


def tracked_files(repo_root: Path) -> list[str]:
    """Return the paths tracked by the repository index."""
    output = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
        capture_output=True,
        check=True,
    ).stdout
    return [
        name.decode()
        for name in output.split(b"\0")
        if name
        and ((repo_root / name.decode()).exists() or (repo_root / name.decode()).is_symlink())
    ]


def read_text(path: Path) -> str | None:
    """Read text regardless of suffix; return None only for NUL-bearing binary."""
    # Git stores the link target text; tracked target files are scanned separately.
    if path.is_symlink():
        return str(path.readlink())
    with path.open("rb") as stream:
        head = stream.read(_SNIFF_BYTES)
        if b"\0" in head:
            return None
        rest = stream.read()
    return (head + rest).decode("utf-8", errors="replace")


def sweep(repo_root: Path) -> list[str]:
    """Return every finding in the tracked files, as ``label:path:line``."""
    violations: list[str] = []

    for relative in tracked_files(repo_root):
        if relative in GUARDS:
            continue
        try:
            text = read_text(repo_root / relative)
        except OSError as exc:
            violations.append(f"unreadable:{relative} ({exc.strerror or exc})")
            continue
        if text is None:
            continue

        for label, pattern in PATTERNS.items():
            for match in pattern.finditer(text):
                if match.group() in IGNORED_VALUES:
                    continue
                line = text.count("\n", 0, match.start()) + 1
                violations.append(f"{label}:{relative}:{line}")

    return sorted(violations)


def main() -> int:
    """Print the direct-tree private-surface findings."""
    violations = sweep(Path(__file__).resolve().parents[2])
    for finding in violations:
        print(finding)
    print(f"{len(violations)} private-surface finding(s)")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
