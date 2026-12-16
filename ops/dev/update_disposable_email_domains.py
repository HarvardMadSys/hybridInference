#!/usr/bin/env python3
"""Refresh the disposable email domains that signup refuses.

``apps/backend/serving/utils/disposable_email_domains.txt`` is a copy of
``disposable_email_blocklist.conf`` from the community list at
https://github.com/disposable-email-domains/disposable-email-domains (CC0 1.0),
taken at one commit, which its header records. This writes that copy again, at
the file's newest commit or at the one ``--commit`` names::

    uv run python ops/dev/update_disposable_email_domains.py
    uv run python ops/dev/update_disposable_email_domains.py --commit <sha>

Signup refuses an address at a listed domain and at every name under it, so one
mistaken entry can lock out many real users. Nothing is written unless the whole
list passes :func:`check_domains` (one lowercase domain per line, none twice, at
least :data:`MIN_DOMAINS` of them, none that would block one of
:data:`COMMON_MAIL_PROVIDERS`) and :func:`check_public_suffixes` (no public
suffix such as ``co.uk`` or ``github.io``, nor a parent of one, as the Public
Suffix List stands). Review the diff before committing it, as any change. A
domain the list names in error is unblocked, until a refresh drops it, in
``LOCAL_ALLOWED_DOMAINS`` of ``serving/utils/email_blocklist.py``.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

SOURCE_REPOSITORY = "disposable-email-domains/disposable-email-domains"
SOURCE_FILE = "disposable_email_blocklist.conf"
PUBLIC_SUFFIX_LIST = "https://publicsuffix.org/list/public_suffix_list.dat"

#: The copy ``serving.utils.email_blocklist`` reads. Not imported from there:
#: importing that module reads this file, so a missing or broken copy would stop
#: the script that rewrites it.
TARGET = (
    Path(__file__).resolve().parents[2]
    / "apps"
    / "backend"
    / "serving"
    / "utils"
    / "disposable_email_domains.txt"
)

#: Mail providers with many real users. A list that names one, or a parent of
#: one, is mistaken: writing it would refuse everyone who signs up with it.
COMMON_MAIL_PROVIDERS: frozenset[str] = frozenset(
    {
        "126.com",
        "139.com",
        "163.com",
        "abv.bg",
        "aliyun.com",
        "aol.com",
        "att.net",
        "bk.ru",
        "bol.com.br",
        "btinternet.com",
        "comcast.net",
        "daum.net",
        "fastmail.com",
        "foxmail.com",
        "free.fr",
        "gmail.com",
        "gmx.at",
        "gmx.com",
        "gmx.de",
        "gmx.net",
        "googlemail.com",
        "hanmail.net",
        "hotmail.co.uk",
        "hotmail.com",
        "hotmail.de",
        "hotmail.fr",
        "icloud.com",
        "inbox.ru",
        "interia.pl",
        "laposte.net",
        "libero.it",
        "list.ru",
        "live.co.uk",
        "live.com",
        "mac.com",
        "mail.com",
        "mail.ru",
        "me.com",
        "msn.com",
        "nate.com",
        "naver.com",
        "o2.pl",
        "orange.fr",
        "outlook.com",
        "outlook.de",
        "outlook.fr",
        "outlook.jp",
        "proton.me",
        "protonmail.com",
        "qq.com",
        "rambler.ru",
        "rediffmail.com",
        "rocketmail.com",
        "seznam.cz",
        "sina.cn",
        "sina.com",
        "sina.com.cn",
        "sky.com",
        "sohu.com",
        "t-online.de",
        "terra.com.br",
        "ukr.net",
        "uol.com.br",
        "verizon.net",
        "wanadoo.fr",
        "web.de",
        "wp.pl",
        "yahoo.co.jp",
        "yahoo.co.uk",
        "yahoo.com",
        "yahoo.com.br",
        "yahoo.de",
        "yahoo.fr",
        "yandex.com",
        "yandex.ru",
        "yeah.net",
        "ymail.com",
        "zoho.com",
    }
)

#: The fewest domains a real copy of the list holds: fewer is a broken download.
MIN_DOMAINS = 1000

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_TIMEOUT_S = 30


class FetchError(Exception):
    """A source could not be fetched, or answered with something unreadable."""


def _parents(domain: str) -> list[str]:
    """Return *domain* and each parent of it that keeps at least two labels.

    Listing any of them blocks an address at *domain*, as signup compares the
    domain and its parents with the list.
    """
    labels = domain.split(".")
    return [".".join(labels[index:]) for index in range(len(labels) - 1)]


#: Each domain whose listing would block a common provider, and that provider.
_BLOCKS_PROVIDER: dict[str, str] = {
    parent: provider
    for provider in sorted(COMMON_MAIL_PROVIDERS, reverse=True)
    for parent in _parents(provider)
}


def _ascii(name: str) -> str:
    """Return *name* with its Unicode labels in the ``xn--`` form the list uses."""
    if name.isascii():
        return name
    try:
        return name.encode("idna").decode("ascii")
    except UnicodeError:
        return name


@dataclass(frozen=True)
class PublicSuffixes:
    """The Public Suffix List: the names under which anyone may register a domain.

    Listing a public suffix, or a parent of one, would block every domain
    registered under it: ``co.uk`` every British company's, ``github.io`` every
    GitHub Pages site's.
    """

    #: Each rule's name (``co.uk``; ``ck`` for ``*.ck``) and each parent of it
    #: keeping at least two labels, with the rule it comes from.
    covered: dict[str, str]
    #: The base of each wildcard rule: every child of ``ck`` for ``*.ck``.
    wildcards: frozenset[str]
    #: The children a wildcard rule leaves out: ``www.ck`` for ``!www.ck``.
    exceptions: frozenset[str]

    @classmethod
    def parse(cls, text: str) -> PublicSuffixes:
        """Read the list's text: one rule per line, ``//`` comments, Unicode names.

        Args:
            text: The list, as publicsuffix.org serves it.

        Returns:
            Its rules.
        """
        covered: dict[str, str] = {}
        wildcards: set[str] = set()
        exceptions: set[str] = set()
        for raw in text.splitlines():
            words = raw.split()
            if not words or words[0].startswith("//"):
                continue
            rule = words[0].lower()
            if rule.startswith("!"):
                exceptions.add(_ascii(rule[1:]))
                continue
            name = _ascii(rule.removeprefix("*."))
            if rule.startswith("*."):
                wildcards.add(name)
            for parent in _parents(name):
                covered.setdefault(parent, rule)
        return cls(covered, frozenset(wildcards), frozenset(exceptions))

    def rule_at_or_under(self, domain: str) -> str | None:
        """Return the rule that makes *domain* a public suffix or a parent of one.

        Args:
            domain: A lowercase domain, in ASCII form.

        Returns:
            The rule, or None when *domain* is neither.
        """
        if domain in self.covered:
            return self.covered[domain]
        parent = domain.partition(".")[2]
        if parent in self.wildcards and domain not in self.exceptions:
            return f"*.{parent}"
        return None


def check_domains(lines: Iterable[str]) -> list[str]:
    """Return the domains of the source file's *lines*, sorted, or refuse the list.

    Args:
        lines: The lines of the source file. Blank lines are skipped.

    Returns:
        The domains, sorted.

    Raises:
        ValueError: For a line that is not one lowercase domain, a domain listed
            twice, one whose listing would block a common mail provider (the
            provider or a parent of it), or fewer than :data:`MIN_DOMAINS`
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
        provider = _BLOCKS_PROVIDER.get(line)
        if provider is not None:
            blocks = "" if provider == line else f", which would block {provider}"
            raise ValueError(
                f"line {number} lists {line}{blocks}, a mail provider with many real users"
            )
        domains.add(line)
    if len(domains) < MIN_DOMAINS:
        raise ValueError(f"only {len(domains)} domains, fewer than {MIN_DOMAINS}")
    return sorted(domains)


def check_public_suffixes(domains: Iterable[str], suffixes: PublicSuffixes) -> None:
    """Refuse a list that names a public suffix, or a parent of one.

    Args:
        domains: The list's domains.
        suffixes: The Public Suffix List.

    Raises:
        ValueError: Naming the first such domain and the rule that makes it one.
    """
    for domain in domains:
        rule = suffixes.rule_at_or_under(domain)
        if rule is not None:
            raise ValueError(
                f"it lists {domain}, which would block every domain registered under "
                f"the public suffix {rule}"
            )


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
    """Return the domains of a copy, as ``serving.utils.email_blocklist`` reads them.

    Args:
        path: The copy.

    Returns:
        Its domains: one per line, lowercased, ``#`` and blank lines skipped.
    """
    lines = (line.strip().lower() for line in path.read_text(encoding="utf-8").splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def _get(url: str) -> bytes:
    """Return the body of a GET of *url*."""
    request = urllib.request.Request(url, headers={"User-Agent": "update-disposable-email-domains"})
    with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
        return response.read()


def _fetch(get: Callable[[str], bytes], url: str) -> bytes:
    """Return ``get(url)``, raising :class:`FetchError` for a failure to fetch it."""
    try:
        return get(url)
    except (OSError, http.client.HTTPException) as exc:
        raise FetchError(f"GET {url} failed: {exc}") from exc


def _fetch_text(get: Callable[[str], bytes], url: str) -> str:
    """Return the body of *url* as text, raising :class:`FetchError` unless it is UTF-8."""
    body = _fetch(get, url)
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchError(f"{url} is not UTF-8 text: {exc}") from exc


def resolve_commit(ref: str | None, get: Callable[[str], bytes] = _get) -> tuple[str, str]:
    """Return the full id and commit time of *ref*, or of the source file's newest commit.

    Args:
        ref: A commit of the source repository, or None for the newest that
            changed the source file.
        get: Fetches a URL's body.

    Returns:
        The commit's full id and its committer time, ISO 8601.

    Raises:
        FetchError: When GitHub cannot be reached or answers with no such commit,
            as for a source file that was renamed.
    """
    api = f"https://api.github.com/repos/{SOURCE_REPOSITORY}/commits"
    url = f"{api}?path={SOURCE_FILE}&per_page=1" if ref is None else f"{api}/{ref}"
    body = _fetch(get, url)
    try:
        data = json.loads(body)
        if ref is None:
            data = data[0]
        commit, committed_at = data["sha"], data["commit"]["committer"]["date"]
    except (ValueError, LookupError, TypeError) as exc:
        raise FetchError(f"{url} answered with no commit ({exc!r})") from exc
    if not (isinstance(commit, str) and _COMMIT.fullmatch(commit)):
        raise FetchError(f"{url} answered with no full commit id: {commit!r}")
    if not isinstance(committed_at, str):
        raise FetchError(f"{url} answered with no commit time: {committed_at!r}")
    return commit, committed_at


def fetch_list(commit: str, get: Callable[[str], bytes] = _get) -> str:
    """Return the source file's text at *commit*.

    Args:
        commit: The full id of a commit of the source repository.
        get: Fetches a URL's body.

    Returns:
        The file's text.

    Raises:
        FetchError: When it cannot be fetched or is not UTF-8.
    """
    url = f"https://raw.githubusercontent.com/{SOURCE_REPOSITORY}/{commit}/{SOURCE_FILE}"
    return _fetch_text(get, url)


def fetch_public_suffixes(get: Callable[[str], bytes] = _get) -> PublicSuffixes:
    """Return the Public Suffix List as it stands.

    Args:
        get: Fetches a URL's body.

    Returns:
        Its rules.

    Raises:
        FetchError: When it cannot be fetched, or the answer is not the list.
    """
    text = _fetch_text(get, PUBLIC_SUFFIX_LIST)
    if "===BEGIN ICANN DOMAINS===" not in text:
        raise FetchError(f"{PUBLIC_SUFFIX_LIST} answered with something else than the list")
    return PublicSuffixes.parse(text)


def _write_whole(path: Path, text: str) -> None:
    """Write *text* to *path* whole or not at all: a failed write keeps the old copy."""
    staged = path.with_name(f".{path.name}.new")
    try:
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _nothing_written(reason: str) -> int:
    """Report why nothing was written, and return the exit status that says so."""
    print(f"{reason}. Nothing was written.", file=sys.stderr)
    return 1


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
        listing = fetch_list(commit, get)
        suffixes = fetch_public_suffixes(get)
    except FetchError as exc:
        return _nothing_written(f"Could not fetch: {exc}")
    try:
        domains = check_domains(listing.splitlines())
        check_public_suffixes(domains, suffixes)
    except ValueError as exc:
        return _nothing_written(f"Refused the list: {exc}")
    try:
        before = read_domains(target)
    except (OSError, UnicodeError):  # no copy yet, or a broken one: all are new
        before = frozenset()
    try:
        _write_whole(target, render(domains, commit=commit, committed_at=committed_at))
    except OSError as exc:
        return _nothing_written(f"Could not write {target}: {exc}")
    added, removed = len(set(domains) - before), len(before - set(domains))
    print(f"Wrote {len(domains)} domains at {commit[:12]} to {target} (+{added}, -{removed}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
