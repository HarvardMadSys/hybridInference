"""Sphinx configuration for the HybridInference documentation site.

One site, three guides: ``user/`` for people who call a gateway, ``operator/``
for people who run one and ``developer/`` for people who change its code.

The site is plain MyST Markdown -- no page uses autodoc, so nothing here
imports the application. That keeps the build hermetic: `sphinx-build` needs
only Sphinx, myst-parser, sphinx-llm and the theme, and makes no network
requests, so an offline contributor gets the same result as CI.
"""

# Configuration file for the Sphinx documentation builder.
#
# For the full list of built-in configuration values, see the documentation:
# https://www.sphinx-doc.org/en/master/usage/configuration.html

import os
import shutil
import subprocess
import sys
import tempfile

# -- Project information -----------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#project-information

project = "HybridInference"
copyright = "2026, The HybridInference contributors"
author = "The HybridInference contributors"
release = "0.1.0"

# -- General configuration ---------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#general-configuration

extensions = [
    "myst_parser",  # Support for Markdown files
    "sphinx_copybutton",  # One-click copy buttons on code blocks
    "sphinx_llm.txt",  # llms.txt, llms-full.txt and per-page Markdown
]

# Strip common shell and Python REPL prompts when readers copy code blocks.
copybutton_prompt_text = r"\$ |>>> |\.\.\. "
copybutton_prompt_is_regexp = True

# MyST parser configuration
myst_enable_extensions = [
    "deflist",  # Definition lists
]

# Generate implicit anchors for h1-h3 headings so GitHub-style in-page links
# (`[text](#some-heading)`) resolve. Without this the Markdown renders fine on
# GitHub but Sphinx reports `myst.xref_missing`, which fails the build (CI and
# the published site both run `sphinx-build -W`).
myst_heading_anchors = 3

# -- Translations ------------------------------------------------------------
# The docs are written in English and translated with Sphinx's gettext
# workflow: `make docs-gettext` extracts one catalog per page, a translator
# fills in the `msgstr` entries, and `make docs-lang DOCS_LANG=<code>` builds
# that language. Every string without a translation falls back to the English
# source, so a partly-translated language still builds a complete site -- and
# when an English paragraph changes, its `msgid` changes with it, gettext marks
# the old translation `fuzzy`, and the page falls back to English rather than
# serving a translation that no longer matches. See translations.md.
language = os.environ.get("DOCS_LANGUAGE", "en").strip() or "en"
locale_dirs = ["locale"]

# One catalog per source file rather than one per directory: a pull request
# then shows which page a translation touches, and a renamed page renames its
# catalog with it.
gettext_compact = False

# Languages the *published* site offers, as `code:endonym` pairs, in the order
# they appear in the switcher. The **first** entry is the root language: it is
# published at the site root (`/operator/routing.html`) and every other
# language goes in a subdirectory named for its code
# (`/zh_CN/operator/routing.html`), so a page's path is the same in every
# language. Pages that moved keep their old URLs only through the 301 rules in
# `_extra/_redirects`.
#
# The default is deliberately not empty. The published site is built by a
# single `sphinx-build` whose command line lives in the hosting project's
# settings rather than in this repository, so there is no env var to set at
# publish time. Carrying the list here is what makes a translation ship: the
# root-language build emits every other language beneath its own output
# directory (`_build_nested_languages` below), so one invocation produces the
# whole site.
#
# Set `DOCS_LANGUAGES="en:English"` to build the root language alone.
_languages = []
for _entry in os.environ.get("DOCS_LANGUAGES", "en:English,zh_CN:简体中文").split(","):
    _code, _, _label = _entry.strip().partition(":")
    # A code reaches an href, so accept only the shape a locale code has.
    if _code.replace("_", "").isalnum() and _label.strip():
        _languages.append({"code": _code, "label": _label.strip()})
if len(_languages) < 2:
    # One language needs no switcher, and a malformed value must not render a
    # half-built one.
    _languages = []

templates_path = ["_templates"]
# `docs/` also holds design records (agents/) and build output, which are not
# pages of the site.
exclude_patterns = ["agents", "build", "gettext", "collaboration"]

# Source file suffixes
source_suffix = {
    ".rst": "restructuredtext",
    ".md": "markdown",
}

# -- Options for HTML output -------------------------------------------------
# https://www.sphinx-doc.org/en/master/usage/configuration.html#options-for-html-output

_SITE_URL = "https://doc.hybridinference.org"

html_theme = "shibuya"
html_title = "HybridInference"
html_baseurl = f"{_SITE_URL}/"
html_static_path = ["_static"]

# Keep the right sidebar focused on page navigation and source editing (no ads
# or runtime GitHub star counters).
html_sidebars = {
    "**": [
        "sidebars/localtoc.html",
        "sidebars/edit-this-page.html",
    ],
}

# Copied verbatim to the site root: the Cloudflare Pages `_redirects` table and
# the `404.html` it falls back to. Both belong to the published site rather than
# to any page, and Pages reads them from the output root.
#
# Without a 404.html, Pages answers an unmatched path with the site index and
# HTTP 200 -- a dead link then looks alive to a reader and gets indexed as a
# duplicate of the home page. The file is deliberately self-contained (no
# relative asset paths): it is served at whatever depth was requested.
#
# `_build_nested_languages` re-runs this build for each translation, so both
# files also land under `/<code>/`. Harmless -- Pages only reads the root copy.
html_extra_path = ["_extra"]

_NAV_LINKS = {
    "en": [
        {"title": "User Guide", "url": "user/index"},
        {"title": "Operator Guide", "url": "operator/index"},
        {"title": "Developer Guide", "url": "developer/index"},
        {"title": "Glossary", "url": "glossary"},
    ],
    "zh_CN": [
        {"title": "用户指南", "url": "user/index"},
        {"title": "运维指南", "url": "operator/index"},
        {"title": "开发者指南", "url": "developer/index"},
        {"title": "术语表", "url": "glossary"},
    ],
}

# Shibuya theme options
html_theme_options = {
    "accent_color": "blue",
    "github_url": "https://github.com/HarvardMadSys/hybridInference",
    "nav_links": _NAV_LINKS["en"],
    "globaltoc_expand_depth": 1,
    "toctree_maxdepth": 3,
    "show_ai_links": True,
    "open_in_chatgpt": True,
    "open_in_claude": True,
}

# Custom CSS files
html_css_files = [
    "custom.css",
]

# The root language is the first declared one; the switcher needs it to know
# whether the page it is rendering sits at the site root or one level down.
_root_language = _languages[0]["code"] if _languages else language

# Set in the child processes below so a nested build does not nest again.
_NESTED_ENV = "DOCS_NESTED_BUILD"

# Translated trees would only repeat the English Markdown, so the nested
# language builds below publish no llms.txt.
llms_txt_enabled = os.environ.get(_NESTED_ENV) != "1"
llms_txt_full_build = True
llms_txt_suffix_mode = "replace"
# One index at the site root, as contributing.md documents; sphinx-llm would
# otherwise add a scoped llms.txt to every page subdirectory.
llms_txt_nested_enabled = False
# The Markdown build copies {download} targets into its output too, and
# sphinx-llm reads every .md it finds as a page. Each one is written back over
# its identical _downloads/ copy, but kept out of llms.txt and llms-full.txt.
llms_txt_exclude = ["_downloads/**"]
llms_txt_description = (
    "HybridInference is an open-source LLM inference gateway: one OpenAI-compatible "
    "HTTP API in front of self-hosted inference servers (vLLM, SGLang, Ollama) and "
    "hosted provider APIs, routing each request to the endpoint that serves it."
)

html_context = {
    "doc_languages": _languages,
    "doc_root_language": _root_language,
    "doc_site_url": _SITE_URL,
    "doc_nested_language": os.environ.get(_NESTED_ENV) == "1",
    "source_type": "github",
    "source_user": "HarvardMadSys",
    "source_repo": "hybridInference",
    "source_version": "dev",
    "source_docs_path": "/docs/",
}


def _build_nested_languages(app, exception):
    """Build every non-root language into ``<outdir>/<code>/``.

    Sphinx builds one language per invocation, and the published site gets
    exactly one invocation that this repository does not control. Running the
    other languages from ``build-finished`` is what lets that single command
    publish all of them.

    Deliberately strict: the child build inherits ``-W``, so a translation that
    breaks the build fails the parent too rather than silently publishing a
    stale or half-rendered page. Doctrees go to a temporary directory so the
    published tree contains only HTML.
    """
    if exception is not None:
        return
    if os.environ.get(_NESTED_ENV) == "1":
        return
    # sphinx-llm reruns this configuration with its Markdown builder; only the
    # HTML build publishes the translated trees.
    if app.builder.name != "html":
        return
    # Only the root-language build nests. A `-D language=zh_CN` build is either
    # a translator iterating on one language or the child process below.
    if app.config.language != _root_language:
        return

    nested = [entry["code"] for entry in _languages if entry["code"] != _root_language]
    if not nested:
        return

    env = {**os.environ, _NESTED_ENV: "1"}
    scratch = tempfile.mkdtemp(prefix="sphinx-i18n-")
    try:
        for code in nested:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "sphinx",
                    "-b",
                    "html",
                    str(app.srcdir),
                    os.path.join(str(app.outdir), code),
                    "-d",
                    os.path.join(scratch, code),
                    "-D",
                    f"language={code}",
                    "-W",
                    "--keep-going",
                    "-q",
                ],
                env=env,
                check=True,
            )
            print(f"  translated site: {os.path.join(str(app.outdir), code)}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _localize_theme_options(app, config):
    """Select localized top-bar links and canonical base URL for this language."""
    lang = (config.language or "en").replace("-", "_")
    config.html_theme_options["nav_links"] = list(_NAV_LINKS.get(lang, _NAV_LINKS["en"]))
    if lang.lower() == _root_language.lower():
        config.html_baseurl = f"{_SITE_URL}/"
    else:
        config.html_baseurl = f"{_SITE_URL}/{lang}/"


def setup(app):
    """Register localized nav links and the nested-language build."""
    app.connect("config-inited", _localize_theme_options)
    app.connect("build-finished", _build_nested_languages)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
