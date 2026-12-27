"""Keep short final pages separate from longer unrelated material."""
import asyncio
from html import escape

import httpx
import pytest

from core.chapter_fetcher import fetch_complete_chapter
from core.exceptions import DataIncompleteError
from core.heuristic_extractor import HeuristicExtractor

URL = "https://books.test/chapter/1.html"
TITLE = "第1章 山中"
BEGIN = "从山顶远远望去，河畔还有许多灯光，小船沿着江岸徐徐前行。" * 21
END = "他轻声说：“相关推荐里有 <aside> 和 &lt;。”"
PROMO = "相关推荐：《海岛》，故事开始于一场突如其来的风暴。" * 30


@pytest.mark.parametrize("tag", [
    "aside", "nav", "footer", 'div class="recommend"', 'div class="related-books"',
    'section id="sidebar"', 'div class="book-list"', 'div class="chapter-list"',
])
def test_long_recommendations_do_not_enter_unconfigured_sites(tag):
    noise = f"<{tag}><p>{PROMO}</p></{tag.split()[0]}>"
    reader = HeuristicExtractor()
    for story in (BEGIN, END, "完", ""):
        html = f'<h1>{TITLE}</h1><div id="content"><p>{escape(story)}</p></div>{noise}'
        assert reader.extract_article_text(html, URL).strip() == story


def test_list_wrapper_and_inline_formatting_are_preserved():
    html = ('<div class="chapter-list"><article>他<em>说</em>：<br>到家了。</article></div>'
            f'<aside><div class="recommend"><p>{PROMO}</p></div></aside>')
    assert HeuristicExtractor().extract_article_text(html, URL).splitlines() == ["他说：", "到家了。"]


@pytest.mark.parametrize("ending", ["曲终。", ""])
def test_generic_short_tail_is_required_before_a_chapter_is_complete(ending):
    def respond(request):
        first = request.url.path.endswith("/1.html")
        paging = '<a href="1_2.html">下一页</a>' if first else ""
        html = (f'<h1>{TITLE}（{1 if first else 2}/2）</h1>'
                f'<div id="content"><p>{BEGIN if first else ending}</p></div>'
                f'{paging}<aside><p>{PROMO}</p></aside>')
        return httpx.Response(200, text=html)

    async def read():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await fetch_complete_chapter(client, URL, TITLE, HeuristicExtractor(), min_chars=400)

    if ending:
        assert asyncio.run(read()).split() == [BEGIN, ending]
    else:
        with pytest.raises(DataIncompleteError):
            asyncio.run(read())
