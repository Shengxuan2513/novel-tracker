"""Synthetic HTML exercises the shipped selectors, never the public hosts."""
import asyncio

import httpx
import pytest

from core.chapter_fetcher import fetch_complete_chapter
from core.rule_extractor import DualTrackExtractor, RuleBasedExtractor


PROSE = "他们从山道上走来，雨水漫过鞋面。身后的云雾中，几盏灯光依稀可见。" * 18
SITES = [
    ("51read.org", ("#content", ".article-content", ".read-content"), "51小说无弹窗", ".banner"),
    ("69shu.me", ("#txtcontent", ".txtnav", ".content"), "69书吧最新网址", ".ad_content"),
    ("89wx.cc", ("#content", ".content"), "89文学最新章节", ".read_btn"),
    ("bige3.cc", ("#content", "#chaptercontent", ".showtxt"), "笔趣阁最新章节", ".readinline"),
    ("piaotian.com", ("#content",), "飘天文学最快更新", ".footlink"),
    ("shuhaige.net", ("#content",), "书海阁最新章节", ".bottem"),
    ("xbiquwx.la", ("#content",), "新笔趣阁最快更新", ".bottem2"),
]


def block(selector, body):
    attr = "id" if selector.startswith("#") else "class"
    return f'<div {attr}="{selector[1:]}">{body}</div>'


@pytest.mark.parametrize("host, selectors, message, noise", SITES)
def test_rule_order_beats_page_order_and_keeps_real_paragraphs(host, selectors, message, noise):
    reader = RuleBasedExtractor()
    url = f"https://www.{host}/book/1"
    quote = f"她在备忘录里看见“{message}：https://www.{host}/”，默默合上笔记。"
    content = (
        f"<div>{PROSE}</div><div>{quote}</div><div>雨<em>停</em>了。<br>又起风了。</div>"
        '<p style="color:red">别碰那扇门。</p><div>最后一句。</div>'
        + block(noise, "无关导航") + f'<p style="color:red">{message}：https://www.{host}/</p>'
        + f"<div>{message}</div><script>脚本</script>"
    )
    expected = [PROSE, quote, "雨停了。", "又起风了。", "别碰那扇门。", "最后一句。"]
    # Each fallback must work on its own, even with a less specific and
    # equally long sibling earlier in the document.
    for index, selector in enumerate(selectors):
        sidebar = "".join(block(other, "这是侧栏。" + PROSE) for other in selectors[index + 1:])
        html = sidebar + block(selector, content)
        assert reader.extract_content(html, url).split("\n\n") == expected


@pytest.mark.parametrize("host, footer", [
    ("51read.org", "51read.org"), ("89wx.cc", "89wx.cc"),
    ("bige3.cc", "请记住本书首发域名：www.bige3.cc"),
    ("piaotian.com", "piaotian"), ("shuhaige.net", "shuhaige.net"),
    ("xbiquwx.la", "请收藏本站：http://www.xbiquwx.la"),
])
def test_promotion_text_in_dialogue_survives_the_complete_reader(host, footer):
    quote = f"纸上写着“{footer}”，旁边还有一张地图。"
    html = "<h1>第1章</h1>" + block("#content", f"<p>{PROSE}</p><p>{quote}</p><p>{footer}</p>")

    async def read():
        transport = httpx.MockTransport(lambda req: httpx.Response(200, content=html.encode("gbk")))
        async with httpx.AsyncClient(transport=transport) as client:
            return await fetch_complete_chapter(client, f"https://{host}/book/1",
                                                "第1章", DualTrackExtractor(), min_chars=400)

    assert [line.strip() for line in asyncio.run(read()).splitlines() if line.strip()] == [PROSE, quote]


def test_custom_css_with_commas_and_existing_substitution_rules_remain_usable():
    reader = RuleBasedExtractor()
    reader.domain_map["local.test"] = {"content": {
        "body_selector": 'article:is(.novel,.entry) [data-id="a,b"]',
        "clean_regexes": ["自定义水印"],
    }}
    html = f'<article class="entry"><div data-id="a,b">自定义水印{PROSE}</div></article>'
    assert reader.extract_content(html, "https://local.test/1") == PROSE
