"""Tests for merging pytest shard duration manifests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ops.ci.merge_pytest_durations import MergeError, main, merge_duration_files

REPO_ROOT = Path(__file__).resolve().parents[3]
MERGER = REPO_ROOT / "ops/ci/merge_pytest_durations.py"


def _write_manifest(path: Path, durations: dict[str, object], version: object = 1) -> None:
    path.write_text(
        json.dumps({"version": version, "durations": durations}),
        encoding="utf-8",
    )


def test_merges_disjoint_shards_in_deterministic_path_order(tmp_path: Path) -> None:
    second = tmp_path / "shard-2.json"
    first = tmp_path / "shard-1.json"
    _write_manifest(first, {"tests/test_b.py": 2.0})
    _write_manifest(second, {"distributions/example/tests/test_a.py": 1.0})

    merged = merge_duration_files((second, first))

    assert list(merged["durations"]) == [
        "distributions/example/tests/test_a.py",
        "tests/test_b.py",
    ]


def test_rejects_overlapping_shards(tmp_path: Path) -> None:
    first = tmp_path / "shard-1.json"
    second = tmp_path / "shard-2.json"
    _write_manifest(first, {"tests/test_a.py": 1.0})
    _write_manifest(second, {"tests/test_a.py": 2.0})

    with pytest.raises(MergeError, match="overlap"):
        merge_duration_files((first, second))


def test_sum_overlaps_combines_mixed_files_across_tiers(tmp_path: Path) -> None:
    unit = tmp_path / "unit.json"
    db = tmp_path / "db.json"
    output = tmp_path / "merged.json"
    _write_manifest(unit, {"tests/test_mixed.py": 0.5, "tests/test_unit.py": 1.0})
    _write_manifest(db, {"tests/test_mixed.py": 2.25, "tests/test_db.py": 3.0})

    assert main(["--sum-overlaps", str(unit), str(db), "--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "version": 1,
        "durations": {
            "tests/test_db.py": 3.0,
            "tests/test_mixed.py": 2.75,
            "tests/test_unit.py": 1.0,
        },
    }


@pytest.mark.parametrize(
    ("durations", "message"),
    [
        ({"../outside.py": 1.0}, "stay within"),
        ({r"C:\outside.py": 1.0}, "stay within"),
        ({"tests/test_a.py": 0}, "non-positive"),
        ({"tests/test_a.py": "1.0"}, "invalid entry"),
    ],
)
def test_rejects_invalid_duration_entries(
    tmp_path: Path,
    durations: dict[str, object],
    message: str,
) -> None:
    shard = tmp_path / "shard.json"
    _write_manifest(shard, durations)

    with pytest.raises(MergeError, match=message):
        merge_duration_files((shard,))


@pytest.mark.parametrize("version", [2, True])
def test_rejects_unknown_schema_version(tmp_path: Path, version: object) -> None:
    shard = tmp_path / "shard.json"
    _write_manifest(shard, {"tests/test_a.py": 1.0}, version=version)

    with pytest.raises(MergeError, match="version 1"):
        merge_duration_files((shard,))


def test_cli_writes_merged_candidate(tmp_path: Path) -> None:
    first = tmp_path / "shard-1.json"
    second = tmp_path / "shard-2.json"
    output = tmp_path / "candidate.json"
    _write_manifest(first, {"tests/test_a.py": 1.25})
    _write_manifest(second, {"tests/test_b.py": 2.5})

    result = subprocess.run(
        [
            sys.executable,
            str(MERGER),
            str(first),
            str(second),
            "--output",
            str(output),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "version": 1,
        "durations": {
            "tests/test_a.py": 1.25,
            "tests/test_b.py": 2.5,
        },
    }
    assert not list(output.parent.glob(f".{output.name}.*.tmp"))


def test_cli_failure_does_not_replace_existing_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    invalid = tmp_path / "invalid.json"
    output = tmp_path / "candidate.json"
    invalid.write_text("{not json", encoding="utf-8")
    output.write_text("keep me\n", encoding="utf-8")

    assert main([str(invalid), "--output", str(output)]) == 2
    assert "error: cannot read duration manifest" in capsys.readouterr().err
    assert output.read_text(encoding="utf-8") == "keep me\n"
