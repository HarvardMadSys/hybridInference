#!/usr/bin/env python3
"""Fail when a translated docs page has silently reverted to English.

A translation does not break loudly. Sphinx falls back to the English source
for any string it cannot translate, so a stale catalog, a missing catalog or a
translation Sphinx refuses to apply all produce a page that builds clean under
``-W`` and reads as English. Nothing else in CI notices.

Six checks, each aimed at one way that happens:

``fuzzy``
    Editing an English sentence changes its ``msgid``, which is the lookup key,
    so gettext marks the old translation ``fuzzy`` and Sphinx stops using it.
    That paragraph reverts to English. Any fuzzy entry is a defect: either
    update the translation or delete it.

``missing catalog``
    A page added without running ``make docs-translate`` has no catalog at all,
    so the whole page is English in every language.

``stale``
    The commonest one, and the quietest: editing an English sentence without
    running ``make docs-translate``. The ``msgid`` is the lookup key, so the
    edited sentence no longer matches any entry and renders in English -- with
    no ``fuzzy`` marker anywhere, because nothing re-merged the catalog. Caught
    by comparing the freshly extracted ``.pot`` templates against the catalogs.

``block start``
    Sphinx re-parses each ``msgstr``. One that opens with an unescaped block
    marker -- ``1. ``, ``- ``, ``# ``, ``> `` -- parses as a list or a heading
    instead of the inline text the source had, the structures no longer match,
    and Sphinx drops the translation without a warning. A numbered heading is
    the common case; escape the marker (``1\\. ``) to keep it.

``number``
    A short cell that is a quantity (``5 in 15 minutes``) whose translation
    lost its digits, as when a table's translations slip by one row.

``structure``
    Markup that survives in English but not in the translation -- an emphasis
    run that stopped being recognised next to CJK punctuation, a heading Sphinx
    dropped because the translation re-parsed as a list, a link target someone
    translated along with its label. The rendered structure diverges while the
    build stays green, so compare the built trees directly.

Run it against the tree ``make docs`` produces::

    python ops/ci/check_docs_translations.py docs/build/html docs/locale \\
        --gettext-dir docs/gettext

Stdlib only: the docs CI job installs Sphinx and nothing else.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from pathlib import Path

# A .po string literal, tolerating escaped quotes. Naive `"[^"]*"` splits an
# entry that contains \" and silently mis-reads the rest of the file.
_PO_STRING = r'"(?:[^"\\]|\\.)*"'
_PO_ENTRY = re.compile(rf"((?:#[^\n]*\n)*)msgid ((?:{_PO_STRING}\n)+)msgstr ((?:{_PO_STRING}\n)+)")

# The rendered body, excluding the theme's chrome: the sidebar and footer carry
# their own translated strings, and comparing them would report every page.
#
# Sliced by index rather than matched as a balanced element. A non-greedy
# `<div itemprop="articleBody".*?</div>` stops at the first nested close, which
# on these pages is a few hundred lines in — it silently compared about a
# twelfth of each page and passed everything.
_ARTICLE_START_MARKERS = (
    '<article class="yue',
    '<article role="main" id="furo-main-content">',
)
_ARTICLE_TAG = re.compile(r"<(/?)article(?:\s|>)", re.I)
_RTD_BODY_START = 'itemprop="articleBody"'
_RTD_BODY_END = "<footer"


def _slice_balanced_article(text: str, start: int) -> str:
    """Slice from an opening ``<article>`` tag to its matching ``</article>``."""
    depth = 0
    for match in _ARTICLE_TAG.finditer(text, start):
        depth += -1 if match.group(1) else 1
        if depth == 0:
            return text[start : match.start()]
    return text[start:]


def _body(text: str) -> str:
    """Return the article body, or the whole document when the theme changes."""
    for start_marker in _ARTICLE_START_MARKERS:
        start = text.find(start_marker)
        if start >= 0:
            return _slice_balanced_article(text, start)
    start = text.find(_RTD_BODY_START)
    if start >= 0:
        end = text.find(_RTD_BODY_END, start)
        return text[start:end] if end > start else text[start:]
    return text


_TAGS = re.compile(r"<(code|strong|em|a|li|table|h1|h2|h3)[ >]")
_CODE_TEXT = re.compile(r"<code[^>]*>(.*?)</code>", re.S)
_HREF = re.compile(r'href="([^"]+)"')


def _po_entries(text: str) -> list[tuple[str, str, str]]:
    """Return ``(comments, msgid, msgstr)`` for every entry in a catalog."""
    out = []
    for match in _PO_ENTRY.finditer(text):
        parts = []
        for chunk in match.group(2), match.group(3):
            joined = "".join(re.findall(r'"((?:[^"\\]|\\.)*)"', chunk))
            parts.append(joined.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\"))
        out.append((match.group(1), parts[0], parts[1]))
    return out


# Built HTML that is not a translatable page, so it has no catalog and no
# translated twin to compare against. Sphinx generates the first three; `404`
# is the static Cloudflare Pages fallback copied verbatim from
# `docs/_extra/` by `html_extra_path`, which is why it carries its
# own bilingual text instead of a `.po`.
NON_PAGE_STEMS = {"genindex", "search", "py-modindex", "404"}

# Build output directories that hold no pages of their own.
_NON_PAGE_DIRS = {"_static", "_sources", "_downloads", "_images", ".doctrees"}


def _source_pages(build_dir: Path, languages: list[str]) -> list[Path]:
    """Every built page of the root language, as paths relative to ``build_dir``.

    Pages sit in subdirectories (``operator/routing.html``), and each other
    language is a tree of its own beneath the root, so those trees are skipped.
    """
    skip = _NON_PAGE_DIRS | set(languages)
    pages = []
    for page in sorted(build_dir.rglob("*.html")):
        rel = page.relative_to(build_dir)
        if rel.parts[0] in skip or rel.stem in NON_PAGE_STEMS:
            continue
        pages.append(rel)
    return pages


def check_catalogs(locale_dir: Path) -> list[str]:
    """Report fuzzy entries, which Sphinx silently renders as English."""
    problems = []
    for po in sorted(locale_dir.rglob("*.po")):
        for comments, msgid, _ in _po_entries(po.read_text(encoding="utf-8")):
            if not msgid or "fuzzy" not in comments:
                continue
            excerpt = " ".join(msgid.split())[:70]
            problems.append(
                f"{po}: fuzzy entry renders as English -- {excerpt!r}\n"
                f"    Update or delete the translation, then drop the `#, fuzzy` line."
            )
    return problems


def check_coverage(build_dir: Path, locale_dir: Path, languages: list[str]) -> list[str]:
    """Report pages a language has no catalog for, which render fully in English."""
    problems = []
    pages = {p.with_suffix("").as_posix() for p in _source_pages(build_dir, languages)}
    for lang in languages:
        messages = locale_dir / lang / "LC_MESSAGES"
        if not messages.is_dir():
            problems.append(f"{messages}: no catalogs for a language the site publishes")
            continue
        have = {p.relative_to(messages).with_suffix("").as_posix() for p in messages.rglob("*.po")}
        for page in sorted(pages - have):
            problems.append(
                f"{messages}/{page}.po: missing, so the whole page renders in English\n"
                f"    Run `make docs-translate DOCS_LANG={lang}`."
            )
    return problems


# A msgstr that starts with one of these re-parses as a block construct.
_BLOCK_START = re.compile(r"^(?:\d+[.)] |[-*+] |#{1,6} |> )")


def check_block_starts(locale_dir: Path) -> list[str]:
    """Report translations Sphinx will drop because they re-parse as a block."""
    problems = []
    for po in sorted(locale_dir.rglob("*.po")):
        for _, msgid, msgstr in _po_entries(po.read_text(encoding="utf-8")):
            if not msgid or not msgstr:
                continue
            # No msgid exemption. A numbered heading's own msgid starts with
            # `1. ` too -- gettext extracts the heading text verbatim -- and
            # exempting it is exactly what lets the broken translation through.
            # A genuine list contributes no marker to its msgid: gettext
            # extracts the item's text, not the `- ` in front of it.
            if _BLOCK_START.match(msgstr):
                excerpt = " ".join(msgstr.split())[:60]
                problems.append(
                    f"{po}: translation starts with a block marker, so Sphinx "
                    f"drops it and renders the English -- {excerpt!r}\n"
                    f"    Escape it, e.g. `1\\. ` for a numbered heading."
                )
    return problems


# A cell that is a quantity: it starts with a digit and has a few words at most.
_QUANTITY = re.compile(r"\d\S*(?:\s+\S+){0,5}")


def check_numbers(locale_dir: Path) -> list[str]:
    """Report short quantities whose translation lacks one of their numbers."""
    problems = []
    for po in sorted(locale_dir.rglob("*.po")):
        for _, msgid, msgstr in _po_entries(po.read_text(encoding="utf-8")):
            if not msgstr or not _QUANTITY.fullmatch(msgid):
                continue
            # Only lost digits count: "an hour" may well become "1 小时".
            if Counter(re.findall(r"\d+", msgid)) - Counter(re.findall(r"\d+", msgstr)):
                problems.append(f"{po}: numbers differ -- {msgid!r} is translated {msgstr!r}")
    return problems


def check_staleness(gettext_dir: Path, locale_dir: Path, languages: list[str]) -> list[str]:
    """Report source strings no catalog entry matches, which render in English."""
    problems = []
    for pot in sorted(gettext_dir.rglob("*.pot")):
        wanted = {msgid for _, msgid, _ in _po_entries(pot.read_text(encoding="utf-8")) if msgid}
        for lang in languages:
            po = locale_dir / lang / "LC_MESSAGES" / pot.relative_to(gettext_dir).with_suffix(".po")
            if not po.exists():
                continue  # reported by check_coverage
            have = {msgid for _, msgid, _ in _po_entries(po.read_text(encoding="utf-8")) if msgid}
            for msgid in sorted(wanted - have):
                excerpt = " ".join(msgid.split())[:70]
                problems.append(
                    f"{po}: no entry for a string this page now contains, so it "
                    f"renders in English -- {excerpt!r}\n"
                    f"    Run `make docs-translate DOCS_LANG={lang}` and translate the new entry."
                )
    return problems


def _profile(path: Path) -> tuple[Counter, Counter, Counter]:
    """Return the markup fingerprint of a built page's body."""
    source = _body(path.read_text(encoding="utf-8", errors="ignore"))
    return (
        Counter(_TAGS.findall(source)),
        Counter(_CODE_TEXT.findall(source)),
        Counter(_HREF.findall(source)),
    )


def check_structure(build_dir: Path, languages: list[str]) -> list[str]:
    """Report pages whose translation renders different markup than the source."""
    problems = []
    for lang in languages:
        lang_dir = build_dir / lang
        if not lang_dir.is_dir():
            problems.append(f"{lang_dir}: the build produced no such language directory")
            continue
        for rel in _source_pages(build_dir, languages):
            source_page = build_dir / rel
            translated = lang_dir / rel
            if not translated.exists():
                problems.append(f"{translated}: missing from the {lang} build")
                continue
            want, want_code, want_href = _profile(source_page)
            got, got_code, got_href = _profile(translated)
            for label, a, b in (
                ("markup tags", want, got),
                ("inline-code literals", want_code, got_code),
                ("link targets", want_href, got_href),
            ):
                if a == b:
                    continue
                lost = a - b
                gained = b - a
                detail = []
                if lost:
                    detail.append(f"only in en: {dict(list(lost.items())[:4])}")
                if gained:
                    detail.append(f"only in {lang}: {dict(list(gained.items())[:4])}")
                problems.append(
                    f"{translated}: {label} differ from the English page -- " + "; ".join(detail)
                )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_dir", type=Path, help="root of the built site (English at its top)")
    parser.add_argument("locale_dir", type=Path, help="docs/locale")
    parser.add_argument(
        "--gettext-dir",
        type=Path,
        help="docs/gettext, as produced by `make docs-gettext`. Without it the "
        "staleness check is skipped, and an English edit that was never merged "
        "into the catalogs goes unreported.",
    )
    args = parser.parse_args()

    if not args.build_dir.is_dir():
        print(f"error: {args.build_dir} does not exist -- run `make docs` first", file=sys.stderr)
        return 2
    if not args.locale_dir.is_dir():
        print(f"error: {args.locale_dir} does not exist", file=sys.stderr)
        return 2

    # The languages the build actually published, which is what conf.py's
    # DOCS_LANGUAGES produced. Taking them from the tree rather than from the
    # environment keeps this honest about what was built.
    languages = sorted(
        d.name
        for d in args.build_dir.iterdir()
        if d.is_dir() and (args.locale_dir / d.name).is_dir()
    )
    if not languages:
        print("No translated language directories in the build; nothing to check.")
        return 0

    problems = (
        check_catalogs(args.locale_dir)
        + check_block_starts(args.locale_dir)
        + check_numbers(args.locale_dir)
        + check_coverage(args.build_dir, args.locale_dir, languages)
        + check_structure(args.build_dir, languages)
    )
    if args.gettext_dir and args.gettext_dir.is_dir():
        problems += check_staleness(args.gettext_dir, args.locale_dir, languages)
    elif args.gettext_dir:
        print(
            f"error: {args.gettext_dir} does not exist -- run `make docs-gettext`",
            file=sys.stderr,
        )
        return 2

    if problems:
        print(f"{len(problems)} translation problem(s):\n", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        print(
            "\nSee the Translations section of docs/developer/contributing.md.",
            file=sys.stderr,
        )
        return 1

    scope = "" if args.gettext_dir else " (staleness unchecked)"
    print(f"Translations OK: {', '.join(languages)} match the English build{scope}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
