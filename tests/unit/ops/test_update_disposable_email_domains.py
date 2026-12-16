"""The refresher of the disposable email domain list writes a checked copy, or nothing."""

from __future__ import annotations

import http.client
import json
import re
from typing import TYPE_CHECKING

import pytest

from ops.dev import update_disposable_email_domains as update

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

COMMIT = "c" * 40
COMMITTED_AT = "2026-12-15T05:59:16Z"
DOMAINS = [f"box{index}.disposable.example" for index in range(update.MIN_DOMAINS)]
LISTING = ("\n".join(reversed(DOMAINS)) + "\n").encode()
COMMITS = f"https://api.github.com/repos/{update.SOURCE_REPOSITORY}/commits"
NEWEST = json.dumps([{"sha": COMMIT, "commit": {"committer": {"date": COMMITTED_AT}}}]).encode()
SUFFIX_LIST = "\n".join(
    [
        "// ===BEGIN ICANN DOMAINS===",
        "uk",
        "co.uk",
        "// Every name under ck is a public suffix but www.ck.",
        "*.ck",
        "!www.ck",
        "公司.cn",
        "// ===BEGIN PRIVATE DOMAINS===",
        "github.io",
        "s3.amazonaws.com    text after a rule is not part of it",
    ]
)
SUFFIXES = update.PublicSuffixes.parse(SUFFIX_LIST)


def _fake_get(
    *, newest: bytes = NEWEST, listing: bytes = LISTING, suffixes: bytes = SUFFIX_LIST.encode()
) -> Callable[[str], bytes]:
    """Answer GitHub and the Public Suffix List with these bodies, and nothing else."""
    named = json.dumps(json.loads(NEWEST)[0]).encode()
    raw = "https://raw.githubusercontent.com"
    answers = {
        f"{COMMITS}?path={update.SOURCE_FILE}&per_page=1": newest,
        f"{COMMITS}/{COMMIT[:8]}": named,
        f"{raw}/{update.SOURCE_REPOSITORY}/{COMMIT}/{update.SOURCE_FILE}": listing,
        update.PUBLIC_SUFFIX_LIST: suffixes,
    }

    def get(url: str) -> bytes:
        assert url in answers, url
        return answers[url]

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
        ("gmail.com", "lists gmail.com, a mail provider with many real users"),
        # A parent blocks every address under it, the provider's among them.
        ("co.uk", "lists co.uk, which would block hotmail.co.uk, a mail provider"),
        ("com.br", "lists com.br, which would block bol.com.br, a mail provider"),
    ],
)
def test_a_list_with_a_bad_line_is_refused(line, refusal):
    with pytest.raises(ValueError, match=refusal):
        update.check_domains([*DOMAINS, line])


def test_a_short_list_is_taken_for_a_broken_download():
    with pytest.raises(ValueError, match="fewer than"):
        update.check_domains(DOMAINS[:10])


@pytest.mark.parametrize(
    ("domain", "rule"),
    [
        ("co.uk", "co.uk"),
        ("github.io", "github.io"),
        # Under a wildcard rule, and not one of its exceptions.
        ("anything.ck", "*.ck"),
        # A parent of a public suffix blocks every domain under that suffix.
        ("amazonaws.com", "s3.amazonaws.com"),
        # Unicode rules are compared in the list's ASCII form.
        ("xn--55qx5d.cn", "公司.cn"),
    ],
)
def test_a_public_suffix_or_a_parent_of_one_is_refused(domain, rule):
    assert SUFFIXES.rule_at_or_under(domain) == rule
    refusal = f"lists {re.escape(domain)}, .* public suffix {re.escape(rule)}$"
    with pytest.raises(ValueError, match=refusal):
        update.check_public_suffixes([*DOMAINS, domain], SUFFIXES)


@pytest.mark.parametrize(
    "domain",
    ["www.ck", "mail.co.uk", "someone.github.io", "bucket.s3.amazonaws.com", "uk.example"],
)
def test_a_domain_registered_under_a_public_suffix_is_not_one(domain):
    assert SUFFIXES.rule_at_or_under(domain) is None
    update.check_public_suffixes([domain], SUFFIXES)


def test_the_header_records_the_source_commit_and_its_date():
    text = update.render(DOMAINS, commit=COMMIT, committed_at=COMMITTED_AT)
    assert f"{update.SOURCE_FILE} at commit {COMMIT} (2026-12-15)" in text
    assert text.endswith(f"\n{DOMAINS[-1]}\n")
    with pytest.raises(ValueError, match="full commit id"):
        update.render(DOMAINS, commit="c08bf2d2", committed_at=COMMITTED_AT)


@pytest.mark.parametrize("argv", [[], ["--commit", COMMIT[:8]]])
def test_the_list_is_written_at_the_newest_or_the_named_commit(argv, tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"
    target.write_text("# an older copy\nold.disposable.example\n")

    assert update.main(argv, get=_fake_get(), target=target) == 0

    assert target.read_text() == update.render(
        sorted(DOMAINS), commit=COMMIT, committed_at=COMMITTED_AT
    )
    assert f"(+{len(DOMAINS)}, -1)" in capsys.readouterr().out
    assert sorted(path.name for path in tmp_path.iterdir()) == [target.name]


def test_a_first_copy_counts_every_domain_as_added(tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"

    assert update.main([], get=_fake_get(), target=target) == 0

    assert target.exists()
    assert f"(+{len(DOMAINS)}, -0)" in capsys.readouterr().out


@pytest.mark.parametrize("entry", ["outlook.com", "co.uk", "github.io"])
def test_nothing_is_written_for_a_refused_list(entry, tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"
    target.write_text("# the current copy\n")
    listing = ("\n".join([*DOMAINS, entry]) + "\n").encode()

    assert update.main([], get=_fake_get(listing=listing), target=target) == 1

    assert target.read_text() == "# the current copy\n"
    err = capsys.readouterr().err
    assert err.startswith("Refused the list: ")
    assert f"lists {entry}" in err
    assert err.endswith("Nothing was written.\n")


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        # No commit changed the file, as when upstream renames it.
        ({"newest": b"[]"}, "answered with no commit"),
        ({"newest": b"<html>rate limited</html>"}, "answered with no commit"),
        ({"newest": b'{"message": "Not Found"}'}, "answered with no commit"),
        ({"newest": b'[{"sha": "c08bf2d2"}]'}, "answered with no commit"),
        (
            {"newest": b'[{"sha": "c08bf2d2", "commit": {"committer": {"date": "x"}}}]'},
            "no full commit id",
        ),
        ({"listing": b"\xff\xfe not UTF-8"}, "is not UTF-8 text"),
        ({"suffixes": b"<html>a captive portal</html>"}, "something else than the list"),
    ],
)
def test_nothing_is_written_when_a_source_answers_wrongly(answers, reason, tmp_path: Path, capsys):
    target = tmp_path / "disposable_email_domains.txt"

    assert update.main([], get=_fake_get(**answers), target=target) == 1

    assert not target.exists()
    err = capsys.readouterr().err
    assert err.startswith("Could not fetch: ")
    assert reason in err


@pytest.mark.parametrize(
    "failure", [OSError("network is unreachable"), http.client.IncompleteRead(b"0-mail.com\n")]
)
def test_nothing_is_written_when_a_source_cannot_be_fetched(failure, tmp_path: Path, capsys):
    def unreachable(url: str) -> bytes:
        raise failure

    target = tmp_path / "disposable_email_domains.txt"

    assert update.main([], get=unreachable, target=target) == 1

    assert not target.exists()
    assert capsys.readouterr().err.startswith("Could not fetch: GET https://")


def test_an_interrupted_write_keeps_the_current_copy(tmp_path: Path, capsys, monkeypatch):
    def interrupted(source, destination):
        raise OSError("No space left on device")

    target = tmp_path / "disposable_email_domains.txt"
    target.write_text("# the current copy\n")
    monkeypatch.setattr(update.os, "replace", interrupted)

    assert update.main([], get=_fake_get(), target=target) == 1

    assert target.read_text() == "# the current copy\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == [target.name]
    assert "Could not write" in capsys.readouterr().err
