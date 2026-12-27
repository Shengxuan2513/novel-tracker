"""Use supported catalog selectors in the real URL-to-download path."""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from core.heuristic_catalog import HeuristicCatalogExtractor
from core.rule_extractor import RuleBasedExtractor
from core.universal_engine import UniversalNovelExtractor
from core.url_classifier import InputType, URLClassifier


URL = "https://www.bige3.cc/book/7/"
CLIENT = httpx.AsyncClient
BOOK = '<meta property="og:novel:author" content="许乙"><h1>山路</h1>'
RECOMMENDED = '<div class="recommend"><a href="/book/88/3.html">第3章 夜灯</a></div>'


def links(labels, prefix="/book/7/", start=1):
    return "".join(f'<dd><a href="{prefix}{i}.html">{t}</a></dd>' for i, t in enumerate(labels, start))


@pytest.mark.parametrize("labels", [("初春", "归乡"), ("第1章 初春", "第2章 归乡")])
def test_rule_page_excludes_recommended_book_in_full_extraction(tmp_path, monkeypatch, labels):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    catalog = (BOOK + '<div id="content"><dl id="list">' + links(labels, "/catalog/")
               + '<dd><a href="/catalog/1.html#top">重复</a></dd>'
               + '<dd><a href="javascript:void(0)">无效</a></dd>'
               + '<dd><a href="/return">返回目录</a></dd>'
               + '<dd><a href="https://foreign.test/">广告</a></dd>'
               + '</dl></div>' + RECOMMENDED)
    visited = []

    def serve(request):
        path = request.url.path
        visited.append(path)
        if path == "/book/7/":
            return httpx.Response(200, text=catalog)
        if path not in ("/catalog/1.html", "/catalog/2.html"):
            pytest.fail(f"Followed unrelated link {request.url}")
        title = labels[int(path[-6]) - 1]
        html = f'<h1>{title}</h1><div id="content"><p>{(title + "，青石桥上的路人越来越少。") * 50}</p></div>'
        return httpx.Response(200, text=html)

    def local(**kw):
        return CLIENT(transport=httpx.MockTransport(serve), **kw)

    rows = RuleBasedExtractor().extract_catalog(catalog, URL)
    assert [row[1] for row in rows] == list(labels)
    assert [row[3] for row in rows] == ([0, 0] if labels[0] == "初春" else [1, 2])
    with patch("httpx.AsyncClient", side_effect=local):
        kind, _ = asyncio.run(URLClassifier().classify(URL))
        assert kind == InputType.CATALOG_PAGE
        paths = asyncio.run(UniversalNovelExtractor().extract(URL, ["json"]))
    data = json.loads(Path(paths["json"]).read_text(encoding="utf8"))
    assert [row["title"] for row in data["chapters"]] == list(labels)
    assert sorted(visited) == ["/book/7/", "/book/7/", "/catalog/1.html", "/catalog/2.html"]


def test_rule_outdated_for_second_volume_keeps_numbered_siblings():
    first = '<dl id="list">' + links(["第1章", "第2章"]) + "</dl>"
    second = "<section><h2>第二卷</h2><dl>" + links(["第3章", "第4章"], start=3) + "</dl></section>"
    _, rows = asyncio.run(HeuristicCatalogExtractor().discover_catalog(URL, BOOK + first + RECOMMENDED + second))
    assert [row[3] for row in rows] == [1, 2, 3, 4]
    assert all("/book/7/" in row[2] for row in rows)


def test_partial_one_link_rule_cannot_add_non_chapter_link():
    stale = '<dl id="list"><dd><a href="/more">书籍介绍</a></dd></dl>'
    actual = '<section>' + links(["第1章", "第2章"]) + "</section>"
    _, rows = asyncio.run(HeuristicCatalogExtractor().discover_catalog(URL, BOOK + stale + actual))
    assert [row[3] for row in rows] == [1, 2]


def test_no_rule_matches_falls_back_to_generic_pagination():
    first = BOOK + links(["第1章"]) + '<a href="/two">下一页</a>'
    second = BOOK + links(["第2章"], start=2)

    def serve(request):
        assert request.url.path == "/two"
        return httpx.Response(200, text=second)

    with patch("httpx.AsyncClient", side_effect=lambda **kw: CLIENT(transport=httpx.MockTransport(serve), **kw)):
        _, rows = asyncio.run(HeuristicCatalogExtractor().discover_catalog(URL, first))
    assert [row[3] for row in rows] == [1, 2]


def test_chapter_index_can_itself_be_a_navigation_element():
    index = "<nav>" + links(["第1章", "第2章"]) + "</nav>"
    _, rows = asyncio.run(HeuristicCatalogExtractor().discover_catalog(URL, BOOK + index))
    assert [row[3] for row in rows] == [1, 2]
