"""The old import paths of serving's moved modules, and what stays at the top.

``docs/agents/plans/2026-11-29-serving-module-layout.md`` moves the modules at
the top of ``serving`` into packages. Each old path stays an alias,
``sys.modules[__name__] = <new module>``, so an import, a patch or a pickle
through either path reaches the one module object. Because a missed reference
keeps working, only these tests notice an alias deleted before the plan allows
it, code growing back at an old path, the repository going back to an old
name, or a new module at the top of ``serving``.
"""

from __future__ import annotations

import ast
import importlib
import re
import subprocess
from pathlib import Path, PurePosixPath
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[3]
PLAN = "docs/agents/plans/2026-11-29-serving-module-layout.md"

#: Old path -> new path. A row goes only with its alias file, once the plan's
#: conditions for removing that alias hold.
MOVED = {
    # Phase 1: the formats of the inference protocols.
    "serving.openai_chat_serializer": "serving.protocols.openai_chat_serializer",
    "serving.request_limits": "serving.protocols.request_limits",
    "serving.responses_translator": "serving.protocols.responses_translator",
    "serving.structured_output": "serving.protocols.structured_output",
}

#: The modules still at the top of ``serving``: the ones later phases move and
#: the ones the plan keeps there. A new module goes into a package instead.
TOP_LEVEL = frozenset(
    {
        "accounting",
        "accounting_api",
        "agent_access",
        "audit",
        "auto_mode",
        "exceptions",
        "extensions",
        "grant_auth",
        "grants",
        "http",
        "mcp_client",
        "model_access",
        "model_catalog",
        "model_effort_capabilities",
        "organizations",
        "pricing",
        "quota",
        "reserved_models",
        "schemas",
        "schemas_admin",
        "schemas_auth",
        "schemas_config",
        "schemas_organization",
        "setup_state",
        "spend_ledger",
        "stream",
        "user_tags",
    }
)

PAIRS = sorted(MOVED.items())


def _alias_file(old: str) -> str:
    return "apps/backend/" + old.replace(".", "/") + ".py"


def _tracked(*roots: str) -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", *roots], cwd=REPO, capture_output=True, check=True
    ).stdout
    return [name for name in out.decode().split("\0") if name]


@pytest.mark.parametrize(("old", "new"), PAIRS)
def test_an_old_path_is_the_moved_module(old: str, new: str) -> None:
    module = importlib.import_module(new)
    assert module.__name__ == new
    assert importlib.import_module(old) is module
    # What ``from serving import <leaf>`` runs.
    parent, _, leaf = old.rpartition(".")
    assert getattr(__import__(parent, fromlist=[leaf]), leaf) is module


@pytest.mark.parametrize(("old", "new"), PAIRS)
def test_a_patch_through_an_old_path_reaches_the_moved_module(
    old: str, new: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module(new)
    monkeypatch.setattr(f"{old}._old_path_probe", "monkeypatched", raising=False)
    assert module._old_path_probe == "monkeypatched"
    with mock.patch(f"{old}._old_path_probe", "mocked"):
        assert module._old_path_probe == "mocked"


@pytest.mark.parametrize(("old", "new"), PAIRS)
def test_an_old_path_holds_only_its_alias(old: str, new: str) -> None:
    tree = ast.parse((REPO / _alias_file(old)).read_text(encoding="utf-8"))
    docstring = ast.get_docstring(tree) or ""
    assert new in docstring
    assert PLAN in docstring
    parent, _, leaf = new.rpartition(".")
    assert [ast.unparse(node) for node in tree.body[1:]] == [
        "import sys",
        f"from {parent} import {leaf}",
        f"sys.modules[__name__] = {leaf}",
    ]


def _old_names() -> re.Pattern[str]:
    """An old path as dotted text (imports, patch targets, loggers) or as a file."""
    dotted = "|".join(re.escape(old) for old in MOVED)
    files = "|".join(re.escape(_alias_file(old).removeprefix("apps/backend/")) for old in MOVED)
    return re.compile(rf"\b(?:{dotted})\b|{files}")


def _package_of(name: str) -> list[str] | None:
    """The package a module under ``apps/backend`` resolves relative imports in."""
    path = PurePosixPath(name)
    if path.parts[:2] != ("apps", "backend"):
        return None
    parts = list(path.relative_to("apps/backend").with_suffix("").parts)
    return parts[:-1]


def _old_imports(name: str, text: str) -> list[int]:
    """Lines of ``from serving import <old>`` and relative forms of an old path."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    leaves = {old.rpartition(".")[2] for old in MOVED}
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            package = _package_of(name)
            if package is None or node.level - 1 > len(package):
                continue
            base = package[: len(package) - (node.level - 1)]
            target = ".".join([*base, node.module] if node.module else base)
        else:
            target = node.module or ""
        names = {alias.name for alias in node.names}
        if target in MOVED or (target == "serving" and names & leaves):
            lines.append(node.lineno)
    return lines


def test_nothing_in_the_repository_names_an_old_path() -> None:
    allowed = {PLAN, Path(__file__).resolve().relative_to(REPO).as_posix()}
    allowed |= {_alias_file(old) for old in MOVED}
    pattern = _old_names()
    leaves = {old.rpartition(".")[2] for old in MOVED}
    findings = []
    for name in _tracked():
        if name in allowed:
            continue
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # Most files name no moved module at all: skip them before the line scan
        # and the parse, which dominate the run.
        if not any(leaf in text for leaf in leaves):
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                findings.append(f"{name}:{number}")
        if name.endswith(".py"):
            findings += [f"{name}:{number}" for number in _old_imports(name, text)]
    assert not findings, (
        "these name an old path; use the new one, as the table in this test says "
        f"(the old path is only for code outside this repository): {findings}"
    )


def test_no_module_is_added_at_the_top_of_serving() -> None:
    aliases = {old.rpartition(".")[2] for old in MOVED}
    assert not aliases & TOP_LEVEL, "a moved module is still listed as staying at the top"
    top = {
        PurePosixPath(name).stem
        for name in _tracked("apps/backend/serving/*.py")
        if PurePosixPath(name).parent == PurePosixPath("apps/backend/serving")
    }
    added = sorted(top - {"__init__"} - aliases - TOP_LEVEL)
    assert not added, f"put these in a package of serving (see {PLAN}): {added}"


def test_the_scan_sees_an_old_path_in_each_form() -> None:
    """A scan that matched nothing would pass forever."""
    old = next(iter(MOVED))
    leaf = old.rpartition(".")[2]
    assert _old_names().search(f'mock.patch("{old}.name")')
    assert _old_names().search(f"see apps/backend/serving/{leaf}.py")
    assert not _old_names().search(f"from {MOVED[old]} import name")
    assert _old_imports("tests/unit/x/test_x.py", f"from serving import {leaf}\n") == [1]
    assert _old_imports("apps/backend/serving/servers/x.py", f"from ..{leaf} import y\n") == [1]
    assert _old_imports("apps/backend/serving/x.py", f"from . import {leaf}\n") == [1]
    assert _old_imports("apps/backend/serving/x.py", "from . import protocols\n") == []
