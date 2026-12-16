#!/usr/bin/env python3
"""Refresh the disposable email domains that signup refuses.

``apps/backend/serving/utils/disposable_email_domains.txt`` is a copy of
``disposable_email_blocklist.conf`` from the community list at
https://github.com/disposable-email-domains/disposable-email-domains (CC0 1.0),
taken at one commit, which its header records. This writes that copy again, at
the file's newest commit or at the one ``--commit`` names::

    uv run python ops/dev/update_disposable_email_domains.py
    uv run python ops/dev/update_disposable_email_domains.py --commit <sha>

Nothing is written unless the whole list passes :func:`check_domains`: one
lowercase domain per line, none twice, at least :data:`MIN_DOMAINS` of them,
and none of :data:`COMMON_MAIL_PROVIDERS`, whose users a mistaken upstream edit
would otherwise lock out. Review the diff before committing it, as any change.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

SOURCE_REPOSITORY = "disposable-email-domains/disposable-email-domains"
SOURCE_FILE = "disposable_email_blocklist.conf"

#: The copy ``serving.utils.email_blocklist`` reads. Not imported from there:
#: importing that module reads this file, which the first run has yet to write.
TARGET = (
    Path(__file__).resolve().parents[2]
    / "apps"
    / "backend"
    / "serving"
    / "utils"
    / "disposable_email_domains.txt"
)

#: Mail providers with many real users. A list that names one is mistaken, and
#: writing it would refuse everyone who signs up with that provider.
COMMON_MAIL_PROVIDERS: frozenset[str] = frozenset(
    {
        "126.com",
        "163.com",
        "aol.com",
        "fastmail.com",
        "foxmail.com",
        "gmail.com",
        "gmx.com",
        "gmx.de",
        "googlemail.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
        "mac.com",
        "mail.com",
        "mail.ru",
        "me.com",
        "msn.com",
        "naver.com",
        "outlook.com",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "sina.com",
        "web.de",
        "yahoo.com",
        "yandex.com",
        "yandex.ru",
        "zoho.com",
    }
)

#: The fewest domains a real copy of the list holds: fewer is a broken download.
MIN_DOMAINS = 1000

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_TIMEOUT_S = 30


def check_domains(lines: Iterable[str]) -> list[str]:
    """Return the domains of the source file's *lines*, sorted, or refuse the list.

    Args:
        lines: The lines of the source file. Blank lines are skipped.

    Returns:
        The domains, sorted.

    Raises:
        ValueError: For a line that is not one lowercase domain, a domain listed
            twice, a common mail provider, or fewer than :data:`MIN_DOMAINS`
            domains.
    """
    domains: set[str] = set()
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line:
            continue
        if not _DOMAIN.fullmatch(line):
            raise ValueError(f"line {number} is not one lowercase domain: {line[:80]!r}")
        if line in domains:
            raise ValueError(f"line {number} lists {line} a second time")
        if line in COMMON_MAIL_PROVIDERS:
            raise ValueError(f"line {number} lists {line}, a mail provider with many real users")
        domains.add(line)
    if len(domains) < MIN_DOMAINS:
        raise ValueError(f"only {len(domains)} domains, fewer than {MIN_DOMAINS}")
    return sorted(domains)


def render(domains: Sequence[str], *, commit: str, committed_at: str) -> str:
    """Return the text of the copy: a header naming the source and *commit*, then *domains*.

    Args:
        domains: The checked domains, in the order to write them.
        commit: The full id of the source commit.
        committed_at: When it was committed, ISO 8601; its date is recorded.

    Returns:
        The file's text, one domain per line, ending in a newline.

    Raises:
        ValueError: When *commit* is not a full commit id.
    """
    if not _COMMIT.fullmatch(commit):
        raise ValueError(f"not a full commit id: {commit!r}")
    header = [
        "# Disposable email domains that signup, email binding and single sign-on refuse.",
        "# Written by ops/dev/update_disposable_email_domains.py: do not edit by hand.",
        f"# Source: https://github.com/{SOURCE_REPOSITORY}",
        f"#   {SOURCE_FILE} at commit {commit} ({committed_at[:10]})",
        "# Licence: CC0 1.0 Universal (public domain dedication).",
    ]
    return "\n".join([*header, *domains]) + "\n"


def read_domains(path: Path) -> frozenset[str]:
    """Return the domains of a copy this script wrote, skipping its ``#`` header.

    Args:
        path: The copy.

    Returns:
        Its domains.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    return frozenset(line for line in lines if line and not line.startswith("#"))


def _get(url: str) -> bytes:
    """Return the body of a GET of *url*, raising ``OSError`` for any failure."""
    request = urllib.request.Request(url, headers={"User-Agent": "update-disposable-email-domains"})
    with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
        return response.read()


def resolve_commit(ref: str | None, get: Callable[[str], bytes] = _get) -> tuple[str, str]:
    """Return the full id and commit time of *ref*, or of the source file's newest commit.

    Args:
        ref: A commit of the source repository, or None for the newest that
            changed the source file.
        get: Fetches a URL's body.

    Returns:
        The commit's full id and its committer time, ISO 8601.
    """
    api = f"https://api.github.com/repos/{SOURCE_REPOSITORY}/commits"
    if ref is None:
        data = json.loads(get(f"{api}?path={SOURCE_FILE}&per_page=1"))[0]
    else:
        data = json.loads(get(f"{api}/{ref}"))
    return data["sha"], data["commit"]["committer"]["date"]


def fetch_list(commit: str, get: Callable[[str], bytes] = _get) -> str:
    """Return the source file's text at *commit*.

    Args:
        commit: The full id of a commit of the source repository.
        get: Fetches a URL's body.

    Returns:
        The file's text.
    """
    url = f"https://raw.githubusercontent.com/{SOURCE_REPOSITORY}/{commit}/{SOURCE_FILE}"
    return get(url).decode("utf-8")


def main(
    argv: Sequence[str] | None = None,
    *,
    get: Callable[[str], bytes] = _get,
    target: Path = TARGET,
) -> int:
    """Write the copy of the list at the newest or the named commit.

    Args:
        argv: The command-line arguments, without the program name.
        get: Fetches a URL's body.
        target: The file to write.

    Returns:
        0 once the file is written, 1 when nothing was written.
    """
    parser = argparse.ArgumentParser(
        description="Refresh the disposable email domains that signup refuses."
    )
    parser.add_argument(
        "--commit", help="a commit of the source repository (default: the file's newest)"
    )
    args = parser.parse_args(argv)
    try:
        commit, committed_at = resolve_commit(args.commit, get)
        domains = check_domains(fetch_list(commit, get).splitlines())
    except OSError as exc:
        print(f"Could not fetch the list: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Refused the list: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    before = read_domains(target) if target.exists() else frozenset()
    target.write_text(render(domains, commit=commit, committed_at=committed_at), encoding="utf-8")
    added, removed = len(set(domains) - before), len(before - set(domains))
    print(f"Wrote {len(domains)} domains at {commit[:12]} to {target} (+{added}, -{removed}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
