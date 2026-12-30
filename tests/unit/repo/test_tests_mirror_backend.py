"""The test tree mirrors ``apps/backend``, so where a test lives says what it covers.

``tests/unit/`` and ``tests/integration/`` hold the same tree. ``serving/``,
``routing/`` and ``migrations/`` follow the packages under ``apps/backend``, and
``benchmark/``, ``deploy/``, ``ops/`` and ``repo/`` cover the rest of the repository
(docs/developer/contributing.md, "Tests"). It replaced ``tests/servers/``,
``tests/api/``, ``tests/observability/`` and the loose modules at the top of
both tiers. A new test placed the old way still runs and passes, so nothing but
this would notice the layout drifting back.

The directory is the convention; the marker is still what decides the tier.

Most test directories have no ``__init__.py``, and pytest's default ``prepend``
import mode imports a module there under its file name alone. Two such
``test_x.py`` anywhere it collects stop the whole run with ``import file
mismatch``; a test here names them first. The same mode is why no test module
imports another: imported by its dotted path, it loads a second time beside the
copy pytest collected, so what several modules share lives in ``tests/fixtures/``.
"""

from __future__ import annotations

import ast
import functools
import re
import subprocess
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[3]
TIERS = ("unit", "integration")
#: The only directories directly under a tier.
TOP_LEVEL = frozenset({"serving", "routing", "migrations", "benchmark", "deploy", "ops", "repo"})
#: The ones that follow a package under apps/backend.
MIRRORED = frozenset({"serving", "routing", "migrations"})


@functools.cache
def _tracked(*roots: str) -> frozenset[PurePosixPath]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", *roots], cwd=REPO, capture_output=True, check=True
    ).stdout
    return frozenset(PurePosixPath(n) for n in out.decode().split("\0") if n)


def _is_test_module(path: PurePosixPath) -> bool:
    """pytest's default ``python_files``: ``test_*.py`` and ``*_test.py``."""
    return path.suffix == ".py" and (path.name.startswith("test_") or path.stem.endswith("_test"))


def _test_modules() -> list[PurePosixPath]:
    return sorted(p for p in _tracked("tests") if _is_test_module(p))


def _import_name(path: PurePosixPath, tracked: frozenset[PurePosixPath]) -> str:
    """The name the ``prepend`` import mode gives a test module.

    It climbs the directories that hold an ``__init__.py``; in one without, the
    name is the file's stem alone.
    """
    parts = [path.stem]
    directory = path.parent
    while directory / "__init__.py" in tracked:
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts)


def _backend_packages() -> set[PurePosixPath]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "apps/backend"], cwd=REPO, capture_output=True, check=True
    ).stdout
    files = [PurePosixPath(n).relative_to("apps/backend") for n in out.decode().split("\0") if n]
    return {parent for f in files for parent in f.parents if parent != PurePosixPath(".")}


def test_every_test_module_is_in_a_tier() -> None:
    outside = [str(p) for p in _test_modules() if p.parts[1] not in (*TIERS, "external")]
    assert not outside, f"put these under tests/unit/ or tests/integration/: {outside}"


def test_no_test_module_sits_at_the_top_of_a_tier() -> None:
    loose = [str(p) for p in _test_modules() if len(p.parts) == 3 and p.parts[1] in TIERS]
    assert not loose, f"move these into the directory of the package they test: {loose}"


def test_a_tier_holds_only_the_mirrored_directories() -> None:
    strays = sorted(
        {
            str(p.parent)
            for p in _test_modules()
            if len(p.parts) > 3 and p.parts[1] in TIERS and p.parts[2] not in TOP_LEVEL
        }
    )
    assert not strays, f"not one of {sorted(TOP_LEVEL)}: {strays}"


def test_mirrored_directories_name_real_packages() -> None:
    packages = _backend_packages()
    missing = sorted(
        {
            str(p.parent)
            for p in _test_modules()
            if len(p.parts) > 3
            and p.parts[1] in TIERS
            and p.parts[2] in MIRRORED
            and PurePosixPath(*p.parts[2:-1]) not in packages
        }
    )
    assert not missing, f"no package under apps/backend matches: {missing}"


def test_test_modules_import_under_distinct_names() -> None:
    # testpaths in pyproject.toml: an overlay's tests share the namespace.
    tracked = _tracked("tests", "distributions")
    names: dict[str, list[str]] = {}
    for path in sorted(p for p in tracked if _is_test_module(p)):
        names.setdefault(_import_name(path, tracked), []).append(str(path))
    clashes = {name: paths for name, paths in names.items() if len(paths) > 1}
    assert not clashes, f"pytest would import these under one name; rename one: {clashes}"


def _imported(path: PurePosixPath, node: ast.AST) -> list[str]:
    """The modules an import statement in *path* may load, by dotted name."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom):
        return []
    package = path.parent.parts[: len(path.parent.parts) - node.level + 1] if node.level else ()
    base = ".".join((*package, *(node.module.split(".") if node.module else ())))
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


_IMPORT_STMT_START = re.compile(r"(?:^|[;:])\s*(?:from|import)\b")
_RELATIVE_IMPORT_RE = re.compile(r"(?:^|[;:])\s*from\s+\.")


def _may_import_test_module(source: str) -> bool:
    """Return True if *source* contains any import statement that could name a test module.

    Anchors on ``from`` / ``import`` statements (including backslash-continued
    lines and parenthesized multiline ``from ... import (...)`` blocks) so files
    without a test-module import skip full ``ast.parse``. Relative imports
    (``from . ...``) are always parsed conservatively.
    """
    if "import" not in source:
        return False
    if "test_" not in source and "_test" not in source and not _RELATIVE_IMPORT_RE.search(source):
        return False

    joined = source.replace("\\\r\n", " ").replace("\\\n", " ")
    lines = joined.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if not _IMPORT_STMT_START.search(line):
            index += 1
            continue
        if _RELATIVE_IMPORT_RE.search(line):
            return True
        code = line.split("#", 1)[0]
        depth = code.count("(") - code.count(")")
        block = [code]
        while depth > 0 and index + 1 < len(lines):
            index += 1
            nxt = lines[index].split("#", 1)[0]
            depth += nxt.count("(") - nxt.count(")")
            block.append(nxt)
        statement = " ".join(block)
        if "test_" in statement or "_test" in statement:
            return True
        index += 1
    return False


def test_import_prefilter_catches_multiline_and_relative_imports() -> None:
    assert _may_import_test_module("import tests.unit.test_alpha\n")
    assert _may_import_test_module(
        "from tests.unit.ops import (\n    # comment)\n    test_alpha,\n)\n"
    )
    assert _may_import_test_module("from tests.unit.ops \\\n import foo_test\n")
    assert _may_import_test_module("from . import helper\n")
    assert not _may_import_test_module(
        "import pytest\nfrom tests.fixtures.postgres import FENCE_SECRET\ndef test_something(): pass\n"
    )


def test_no_test_module_imports_another() -> None:
    tracked = _tracked("tests", "distributions")
    test_modules = {".".join(p.with_suffix("").parts) for p in tracked if _is_test_module(p)}
    found = []
    for path in sorted(p for p in tracked if p.suffix == ".py"):
        source = (REPO / path).read_text(encoding="utf-8")
        if not _may_import_test_module(source):
            continue
        try:
            tree = ast.parse(source, str(path))
        except SyntaxError:
            continue  # sample data a test reads, not a module anything imports
        for node in ast.walk(tree):
            found += [
                f"{path}:{node.lineno} imports {name}"
                for name in _imported(path, node)
                if name in test_modules
            ]
    assert not found, "move what they share to tests/fixtures/:\n" + "\n".join(found)
