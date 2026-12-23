"""Check article-body slicing in ops/ci/check_docs_translations.py across themes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ops.ci import check_docs_translations as check

if TYPE_CHECKING:
    from pathlib import Path


def test_body_slices_shibuya_article_excluding_theme_chrome() -> None:
    html = (
        "<html><body>"
        "<aside><a href='sidebar.html'>Sidebar</a></aside>"
        '<article class="yue" role="main">'
        "<h1>Routing</h1><article>Nested note</article>"
        "<p><code>fixed</code> <a href='https://example.org/api'>API</a></p>"
        "</article>"
        "<footer><a href='footer.html'>Footer</a></footer>"
        "</body></html>"
    )
    body = check._body(html)
    assert "<h1>Routing</h1>" in body
    assert "<code>fixed</code>" in body
    assert "https://example.org/api" in body
    assert "Sidebar" not in body
    assert "Footer" not in body


def test_body_slices_furo_and_rtd_and_falls_back_when_unknown() -> None:
    furo_html = (
        "<aside>Nav</aside>"
        '<article role="main" id="furo-main-content"><p>Main</p></article>'
        "<footer>Foot</footer>"
    )
    assert "Main" in check._body(furo_html)
    assert "Nav" not in check._body(furo_html)
    assert "Foot" not in check._body(furo_html)

    rtd_html = '<nav>Nav</nav><div itemprop="articleBody"><p>Body</p></div><footer>Foot</footer>'
    assert "Body" in check._body(rtd_html)
    assert "Nav" not in check._body(rtd_html)
    assert "Foot" not in check._body(rtd_html)

    unknown_html = "<html><body><p>Raw</p></body></html>"
    assert check._body(unknown_html) == unknown_html


def test_a_quantity_translated_without_its_numbers_is_reported(tmp_path: Path) -> None:
    def problems(msgid: str, msgstr: str) -> list[str]:
        (tmp_path / "page.po").write_text(f'msgid "{msgid}"\nmsgstr "{msgstr}"\n', "utf-8")
        return check.check_numbers(tmp_path)

    assert len(problems("5 in 15 minutes", "所有地址、同一用户名")) == 1
    assert len(problems("50 in 15 minutes", "15 分钟 5 次")) == 1
    assert problems("50 in 15 minutes", "15 分钟 50 次") == []
    assert problems("20 in an hour", "1 小时 20 次") == []
    assert problems("50 in 15 minutes", "") == []
