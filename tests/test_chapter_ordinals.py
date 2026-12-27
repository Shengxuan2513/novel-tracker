"""Offline checks for chapter identity across catalog, cache and page boundaries."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from bs4 import BeautifulSoup

from core.book_document import parse_document
from core.chapter_fetcher import fetch_complete_chapter
from core.chapter_storage import ChapterStorage, chapter_identity
from core.exceptions import DataIncompleteError
from core.parser import extract_chapter_number


@pytest.mark.parametrize("title, number", [
    ("第〇章 序", 0), ("第一〇〇章", 100), ("第一〇一章", 101),
    ("第一零二章", 102), ("第二零二五回", 2025), ("第２章", 2),
    ("第兩百節", 200), ("第兩萬零三章", 20003), ("第１万２千零五章", 12005),
    ("第三卷 第二章", 2), ("第2章 第九章的秘密", 2), ("Chapter １２", 12),
    ("終章", 999998), ("大結局", 999999), ("後記", 999990),
])
def test_ordinal_preserves_heading(title, number):
    assert extract_chapter_number(f"  {title}  ") == (number, title)


def test_digit_sequences_survive_txt_read_and_cache_index_shift(tmp_path):
    text = "第一〇一章\n\n雨落。\n\n第一〇二章\n\n天晴。"
    _, chapters = parse_document(text)
    assert [chapter.number for chapter in chapters] == [101, 102]
    storage = ChapterStorage(tmp_path)
    storage.save_chapter("雨声", 1, "第一〇一章", "从前听到了雨声。" * 20)
    assert storage.get_cached_indices("雨声", expected_chapters=[(1, "第101章", "", 101)]) == {1}
    assert storage.get_cached_indices("雨声", expected_chapters=[(1, "第一〇二章", "", 102)]) == set()
    assert chapter_identity("第兩百節 起程") == chapter_identity("第２００节 起程")


def read_pages(title, first, second, paths=("/1.html", "/1_2.html")):
    def respond(request):
        start = request.url.path == paths[0]
        heading = first if start else second
        link = f'<a href="{paths[1]}">下一页</a>' if start else ""
        tag = f"<h1>{heading}</h1>" if heading else ""
        body = "河边起风。" if start else "大雨将至。"
        return httpx.Response(200, text=f"{tag}<article>{body}</article>{link}")

    article = SimpleNamespace(extract_article_text=lambda html, url:
                              BeautifulSoup(html, "html.parser").article.get_text())

    async def read():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await fetch_complete_chapter(client, "https://book.test" + paths[0],
                                                title, article, min_chars=1)
    return asyncio.run(read())


@pytest.mark.parametrize("title, first, second", [
    ("序章", "序章", "第1章"),
    ("第0章", "第〇章", "第一章"),
    ("第一〇一章", "第101章", "第一〇二章"),
    ("第２００节", "第兩百節", "第兩百零一節"),
    ("第一章", "第一章", "第二卷 第二章 后篇"),
    ("第1章", "第一卷 第一章", "第二卷 第一章"),
    ("第一卷 第一章", "第二卷 第一章", "第二卷 第一章"),
    ("第一章", "第一章", "終章"),
    ("第2章", "第2章", "3、回家"),
])
def test_next_page_must_not_cross_chapter_or_volume(title, first, second):
    with pytest.raises(DataIncompleteError, match="其他章节|其他卷"):
        read_pages(title, first, second)


def test_same_volume_accepts_equivalent_digit_styles():
    text = read_pages("第一卷 第200章", "第１卷 第兩百章", "第一卷 第二〇〇章")
    assert "河边起风。" in text and "大雨将至。" in text


def test_unheaded_chapter_slug_must_not_lose_its_number():
    with pytest.raises(DataIncompleteError, match="无法确认"):
        read_pages("第1章", "第一章", "", ("/chapter-1.html", "/chapter-2.html"))
    assert "大雨将至。" in read_pages("第1章", "第一章", "", ("/chapter-1.html", "/chapter-1_2.html"))
