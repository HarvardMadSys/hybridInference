"""Tests for the direct-tree private-surface guard."""

from __future__ import annotations

from pathlib import Path

import pytest

from ops.admin import private_surface_sweep as sweep_module

REPO = Path(__file__).resolve().parents[3]

_SAMPLES = {
    "personal mailbox": "alice@" + "gmail.com",
    "personal home path": "/Us" + "ers/alice/work/repo",
    "internal hostname": "spar" + "k2",
    "cluster path": "/n/net" + "scratch/alice/models/x",
    "documented admin password": "`admin@" + "admin.com` / `admin`",
    "cloudflare identifier": 'account_id = "' + "a" * 32 + '"',
}


@pytest.mark.parametrize("label", sorted(_SAMPLES))
def test_each_private_surface_shape_is_detected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, label: str
) -> None:
    """Every retained detector has a negative test through both PATTERNS and sweep()."""
    assert sweep_module.PATTERNS[label].search(_SAMPLES[label])
    sample = tmp_path / "sample.txt"
    sample.write_text(_SAMPLES[label], encoding="utf-8")
    monkeypatch.setattr(sweep_module, "tracked_files", lambda _root: ["sample.txt"])
    assert sweep_module.sweep(tmp_path) == [f"{label}:sample.txt:1"]


@pytest.mark.parametrize(
    "value",
    [
        "rtx" + "6000b-docker-1",
        "gp" + "u1",
        "cx" + "l",
        "internaldoc.example.org",
        "staging-internal.example.org",
        "spar" + "k1",
        "freeinference-" + "direct",
    ],
)
def test_gpu_fleet_hostnames_are_detected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    """The fleet's GPU node names count as internal hostnames too."""
    assert sweep_module.PATTERNS["internal hostname"].search(value)
    sample = tmp_path / "host.txt"
    sample.write_text(value, encoding="utf-8")
    monkeypatch.setattr(sweep_module, "tracked_files", lambda _root: ["host.txt"])
    assert sweep_module.sweep(tmp_path) == ["internal hostname:host.txt:1"]


@pytest.mark.parametrize("value", ["/home/agent", "/home/somebody"])
def test_stable_service_and_placeholder_homes_are_not_personal(value: str) -> None:
    """The guard stays focused on copied developer-machine paths."""
    assert value in sweep_module.IGNORED_VALUES


def test_text_files_are_read_regardless_of_suffix(tmp_path: Path) -> None:
    """An SVG comment is part of the publication surface."""
    path = tmp_path / "logo.svg"
    path.write_text(_SAMPLES["cluster path"])
    assert sweep_module.read_text(path) == path.read_text()


def test_binary_files_are_skipped_by_content(tmp_path: Path) -> None:
    """A NUL sniff distinguishes binaries without a bypassable suffix list."""
    path = tmp_path / "renamed-binary"
    path.write_bytes(b"prefix\0" + _SAMPLES["cluster path"].encode())
    assert sweep_module.read_text(path) is None


def test_an_unreadable_file_is_a_violation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A path the guard could not read was not cleared for publication."""
    monkeypatch.setattr(sweep_module, "tracked_files", lambda _root: ["missing.txt"])
    violations = sweep_module.sweep(tmp_path)
    assert violations and violations[0].startswith("unreadable:missing.txt")


def test_the_current_tree_has_no_private_surface() -> None:
    """Nothing tracked here names a private host, person or path."""
    assert not sweep_module.sweep(REPO)


@pytest.mark.parametrize("kind", ["file", "directory", "missing"])
def test_symlink_text_remains_in_the_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    """Directory and dangling aliases must not hide private link targets."""
    target = tmp_path / "target"
    if kind == "file":
        target.write_text("ordinary content")
    elif kind == "directory":
        target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target.name, target_is_directory=kind == "directory")
    assert sweep_module.read_text(alias) == target.name

    private_alias = tmp_path / "private-alias"
    private_alias.symlink_to(_SAMPLES["cluster path"])
    monkeypatch.setattr(sweep_module, "tracked_files", lambda _root: ["alias", "private-alias"])
    violations = sweep_module.sweep(tmp_path)
    assert len(violations) == 1
    assert "private-alias" in violations[0]
    assert "cluster path" in violations[0]
