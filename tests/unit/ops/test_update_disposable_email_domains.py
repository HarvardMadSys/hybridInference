"""The refresher of the disposable email domain list writes a checked copy, or nothing."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from ops.dev import update_disposable_email_domains as update

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

COMMIT = "c" * 40
COMMITTED_AT = "2026-12-15T05:59:16Z"
DOMAINS = [f"box{index}.disposable.example" for index in range(update.MIN_DOMAINS)]


def _fake_get(listing: str) -> Callable[[str], bytes]:
    """Answer the commit API with :data:`COMMIT` and the raw file at it with *listing*."""

    def get(url: str) -> bytes:
        if url.startswith(f"https://api.github.com/repos/{update.SOURCE_REPOSITORY}/commits"):
            commit = {"sha": COMMIT, "commit": {"committer": {"date": COMMITTED_AT}}}
            return json.dumps([commit] if "?path=" in url else commit).encode()
        raw = "https://raw.githubusercontent.com"
        assert url == f"{raw}/{update.SOURCE_REPOSITORY}/{COMMIT}/{update.SOURCE_FILE}"
        return listing.encode()

    return get


def test_the_domains_come_back_sorted_without_blank_lines():
    assert update.check_domains([*reversed(DOMAINS), "", "  "]) == sorted(DOMAINS)


@pytest.mark.parametrize(
    ("line", "refusal"),
    [
        ("Mailinator.com", "not one lowercase domain"),
        ("# a comment", "not one lowercase domain"),
        ("a b.example", "not one lowercase domain"),
        ("localhost", "not one lowercase domain"),
        ("mail.example.", "not one lowercase domain"),
        (DOMAINS[0], "a second time"),
        ("gmail.com", "many real users"),
    ],
)
def test_a_list_with_a_bad_line_is_refused(line, refusal):
    with pytest.raises(ValueError, match=refusal):
        update.check_domains([*DOMAINS, line])


def test_a_short_list_is_taken_for_a_broken_download():
    with pytest.raises(ValueError, match="fewer than"):
        update.check_domains(DOMAINS[:10])


def test_the_header_records_the_source_commit_and_its_date():
    text = update.render(DOMAINS, commit=COMMIT, committed_at=COMMITTED_AT)
    assert f"{update.SOURCE_FILE} at commit {COMMIT} (2026-12-15)" in text
    assert text.endswith(f"\n{DOMAINS[-1]}\n")
    with pytest.raises(ValueError, match="full commit id"):
        update.render(DOMAINS, commit="c08bf2d2", committed_at=COMMITTED_AT)


@pytest.mark.parametrize("argv", [[], ["--commit", "c08bf2d2"]])
def test_the_list_is_written_at_the_newest_or_the_named_commit(argv, tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"
    target.write_text("# an older copy\nold.disposable.example\n")
    listing = "\n".join(reversed(DOMAINS)) + "\n"

    assert update.main(argv, get=_fake_get(listing), target=target) == 0

    assert target.read_text() == update.render(
        sorted(DOMAINS), commit=COMMIT, committed_at=COMMITTED_AT
    )
    assert f"(+{len(DOMAINS)}, -1)" in capsys.readouterr().out


def test_nothing_is_written_for_a_refused_list(tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"
    target.write_text("# the current copy\n")
    listing = "\n".join([*DOMAINS, "outlook.com"]) + "\n"

    assert update.main([], get=_fake_get(listing), target=target) == 1

    assert target.read_text() == "# the current copy\n"
    assert "Nothing was written" in capsys.readouterr().err


def test_nothing_is_written_when_the_list_cannot_be_fetched(tmp_path: Path, capsys):
    def unreachable(url: str) -> bytes:
        raise OSError("network is unreachable")

    target = tmp_path / "disposable_email_domains.txt"

    assert update.main([], get=unreachable, target=target) == 1

    assert not target.exists()
    assert "Could not fetch the list" in capsys.readouterr().err
