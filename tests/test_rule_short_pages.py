"""A matched chapter body must not be replaced by a longer recommendation."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from core.chain_crawler import ChainedChapterCrawler
from core.chapter_fetcher import fetch_complete_chapter
from core.downloader import NovelDownloader
from core.exceptions import DataIncompleteError
from core.fallback_router import FallbackRouter
from core.rule_extractor import DualTrackExtractor
from core.universal_engine import UniversalNovelExtractor


CATALOG = "https://www.bige3.cc/book/7/"
TITLE = "第1章 归程"
FIRST = "雨声落在青灰瓦片上，林中雾气徐徐散开，远处的鸟群惊起。" * 18
ENDING = "他推开了那扇门，故乡原来一直都在。全章结束。"
PROMO = "相关推荐：《海岛》，故事开始于一场突如其来的风暴，读者将随主人公踏上海岛。" * 17


def page(body, *, subtitle="", next_page=False):
    link = '<a href="1_2.html">下一页</a>' if next_page else ""
    return (f'<h1>{TITLE}{subtitle}</h1><div id="content"><p>{body}</p></div>'
            f'{link}<aside><p>{PROMO}</p></aside>')


@pytest.mark.parametrize("size", [0, 1, 49, 50, 124, 199, 200])
def test_page_length_and_standalone_rule_threshold_are_independent(size):
    reader = DualTrackExtractor()
    text = "雨" * size
    html = page(text)
    assert reader.rule_extractor.extract_content(html, CATALOG) == (text if size >= 50 else None)
    with patch.object(reader.heuristic_extractor, "extract_article_text", return_value=PROMO) as fallback:
        assert reader.extract_article_text(html, CATALOG) == text
        fallback.assert_not_called()


@pytest.mark.parametrize("url", [CATALOG, "https://books.test/1", None])
def test_missing_rule_or_unmatched_body_still_uses_the_heuristic_reader(url):
    reader = DualTrackExtractor()
    html = f"<article>{FIRST}</article>"
    with patch.object(reader.heuristic_extractor, "extract_article_text", return_value=FIRST) as fallback:
        assert reader.extract_article_text(html, url) == FIRST
        fallback.assert_called_once_with(html, url=url)


@pytest.mark.parametrize("first, last", [
    (ENDING, None), ("请购买后阅读", None), ("", None),
    (FIRST, ""), (FIRST, "【暂缺】"), (FIRST, "请购买后阅读"),
    (FIRST, '<span class="readinline">导航</span>'),
])
def test_sidebar_cannot_complete_a_short_or_unavailable_chapter(first, last):
    def serve(request):
        if request.url.path.endswith("/1.html"):
            return httpx.Response(200, text=page(first, next_page=last is not None))
        return httpx.Response(200, text=page(last))

    async def read():
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            return await fetch_complete_chapter(client, CATALOG + "1.html", TITLE,
                                                DualTrackExtractor(), min_chars=400)

    with pytest.raises(DataIncompleteError):
        asyncio.run(read())


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    pages = {
        "/book/7/": (f'<h1>山路</h1><p>作者：小雨</p><dl id="list">'
                     f'<dd><a href="1.html">{TITLE}</a></dd></dl>'),
        "/book/7/1.html": page(FIRST, subtitle="（1/2）", next_page=True),
        "/book/7/1_2.html": page(ENDING, subtitle="（2/2）"),
    }
    requests = []

    def serve(request):
        requests.append(request.url.path)
        return httpx.Response(200, text=pages[request.url.path])

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    return pages, requests


def test_short_last_page_survives_export_and_cached_reexport(book):
    pages, requests = book
    engine = UniversalNovelExtractor()
    engine.router.fallback_route = AsyncMock(return_value=(None, None))
    for _ in range(2):
        result = asyncio.run(engine.extract(CATALOG, formats=["txt"]))
        path = Path(result["txt"])
        assert path.name == "《山路》.txt"
        text = path.read_text(encoding="utf-8")
        assert text.count(TITLE) == 1
        assert text.count(FIRST) == 1 and text.rstrip().endswith(ENDING)
        assert "海岛" not in text
        row = engine.storage.get_chapter("山路", 1, "小雨")
        assert row["complete"]
        assert row["content"].split() == [FIRST, ENDING]
    assert requests == [*pages, "/book/7/"]
    engine.router.fallback_route.assert_not_awaited()


@pytest.mark.parametrize("entry", ["chain", "download", "mirror"])
def test_all_readers_remove_rule_specific_promotions_on_short_last_page(book, entry):
    pages, _ = book
    start = CATALOG + "1.html"
    pages["/book/7/1.html"] = '<meta property="og:novel:book_name" content="山路">' + pages["/book/7/1.html"]
    pages["/book/7/1_2.html"] = page(f'{ENDING}<span class="readinline">{PROMO}</span>', subtitle="（2/2）")
    if entry == "chain":
        _, chapters = asyncio.run(ChainedChapterCrawler().crawl_chain(start))
        text = chapters[0][2]
    elif entry == "download":
        downloader = NovelDownloader(min_char_length=400)
        downloader.router.search_candidates = AsyncMock(return_value=[])
        text = Path(asyncio.run(downloader.download_novel("山路", CATALOG))).read_text(encoding="utf-8")
        downloader.router.search_candidates.assert_not_awaited()
    else:
        router = FallbackRouter()
        router.search_candidates = AsyncMock(return_value=[start])
        text, _ = asyncio.run(router.fallback_route("山路", TITLE))
    assert "海岛" not in text
    assert text.count(FIRST) == 1 and text.rstrip().endswith(ENDING)
