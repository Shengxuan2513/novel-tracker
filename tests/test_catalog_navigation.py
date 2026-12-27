"""Offline fixtures for navigation, text decoding and book identity changes."""

import asyncio
from unittest.mock import patch

import httpx
import pytest
from bs4 import BeautifulSoup

from core.chain_crawler import ChainedChapterCrawler
from core.chapter_fetcher import fetch_complete_chapter
from core.exceptions import DataIncompleteError, NetworkProbeError
from core.heuristic_catalog import HeuristicCatalogExtractor, safe_decode_response
from core.url_classifier import InputType, URLClassifier


FIRST = "https://books.test/one"
REAL_CLIENT = httpx.AsyncClient
BODY = "一盏灯亮了起来，雨水顺着窗沿落在台阶上。" * 30


def run(coroutine, pages):
    calls = []

    def serve(request):
        calls.append(request.url.path)
        value = pages.get(request.url.path)
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, text=value) if value else httpx.Response(404)

    with patch("httpx.AsyncClient", side_effect=lambda **kw: REAL_CLIENT(
        transport=httpx.MockTransport(serve), **kw)):
        result = asyncio.run(coroutine)
    return result, calls


def catalog(first, second=None):
    return run(HeuristicCatalogExtractor().discover_catalog(FIRST),
               {"/one": first, "/two": second})


def chapter(index, *, book="雨声", author="甲", navigation="", body=BODY):
    return (
        f"<html><head><title>《{book}》第{index}章</title>"
        f'<meta property="og:novel:author" content="{author}"></head>'
        f'<body><h1>第{index}章</h1><div id="content">{body}</div>{navigation}</body></html>'
    )


@pytest.mark.parametrize("charset,header", [
    ("gbk", ""), ("gb18030", "text/html; charset=GB2312"),
    ("gbk", "text/html; charset=utf-8"), ("utf-8-sig", ""), ("utf-8", "text/html; charset=no-such-codec"),
])
def test_chinese_decoding_uses_strict_fallbacks(charset, header):
    page = "<h1>第二章 雨落窗前</h1>"
    response = httpx.Response(200, content=page.encode(charset), headers={"Content-Type": header})
    assert safe_decode_response(response) == page


@pytest.mark.parametrize("labels", [
    ("1、起", "2、承"), ("序章", "第一章"), ("第1章", "第2章 下一章会更好"),
    ("Chapter 1", "Chapter 2"), ("1 出发", "2 回家"),
])
def test_catalog_links_also_work_inside_content(labels):
    html = '<div id="content">' + ''.join(
        f'<a href="/catalog/{i}">{label}</a>' for i, label in enumerate(labels)) + '</div>'
    (kind, _), _ = run(URLClassifier().classify(FIRST), {"/one": html})
    assert kind == InputType.CATALOG_PAGE
    (_, rows), calls = catalog(html)
    assert calls == ["/one"]
    assert [row[1] for row in rows] == list(labels)


@pytest.mark.parametrize("navigation", [
    '<a href="/two">下页</a>', '<a href="/two">下 一 页 »</a>',
    '<a href="/two" rel="next">2</a>', '<link rel="next" href="/two">',
    '<a aria-label="下一页" href="/two">→</a>',
])
def test_catalog_page_markers(navigation):
    first = '<h1>雨声</h1><a href="/a">第1章</a>' + navigation
    second = '<h1>雨声目录（2/2）</h1><a href="/b">第2章</a><a class="disabled" href="#">下一页</a>'
    (meta, rows), calls = catalog(first, second)
    assert meta["title"] == "雨声"
    assert [row[3] for row in rows] == [1, 2]
    assert calls == ["/one", "/two"]


@pytest.mark.parametrize("target", [
    '<a href="#retry">下一页</a>', '<a>下一页</a>',
    '<a href="https://other.test/two">下一页</a>',
])
def test_invalid_catalog_navigation_cannot_end_silently(target):
    with pytest.raises(NetworkProbeError):
        catalog('<a href="/a">第1章</a>' + target)


@pytest.mark.parametrize("navigation", ["查看目录", "下一页"])
@pytest.mark.parametrize("second", [
    "<h1>风声</h1>", "<h1>雨声</h1><p>作者：乙</p>"
])
def test_book_identity_checked_for_detail_and_paginated_catalog(navigation, second):
    first = f'<h1>雨声</h1><p>作者：甲</p><a href="/a">第1章</a><a href="/two">{navigation}</a>'
    with pytest.raises(NetworkProbeError, match="不一致"):
        catalog(first, second + '<a href="/b">第2章</a>')


def test_cross_host_catalog_redirect_rejected():
    with pytest.raises(NetworkProbeError, match="其他站点"):
        catalog('<a href="/a">第1章</a><a href="/two">下一页</a>',
                httpx.Response(302, headers={"Location": "https://other.test/one"}))


@pytest.mark.parametrize("reverse", [False, True])
def test_prologue_and_special_chapters_keep_their_place(reverse):
    labels = ["序章"] + [f"第{i}章" for i in range(1, 16)] + ["终章", "番外", "后记"]
    ordered = reversed(labels) if reverse else labels
    html = ''.join(f'<a href="/chapter/{i}">{label}</a>' for i, label in enumerate(ordered))
    (_, rows), _ = catalog(html)
    assert [row[1] for row in rows] == labels
    assert [row[0] for row in rows] == list(range(1, len(labels) + 1))


@pytest.mark.parametrize("second", [
    chapter(2, book="风声"), chapter(2, author="乙"),
    httpx.Response(302, headers={"Location": "https://other.test/one"}),
])
def test_chain_stops_before_foreign_body(second):
    (meta, rows), _ = run(ChainedChapterCrawler().crawl_chain(FIRST), {
        "/one": chapter(1, navigation='<a href="/two">下一章</a>'),
        "/two": second,
    })
    assert meta["title"] == "雨声"
    assert meta["author"] == "甲"
    assert meta["stop_reason"]
    assert [row[1] for row in rows] == ["第1章"]


@pytest.mark.parametrize("limit", [None, 1])
def test_broken_next_chapter_only_matters_when_requested(limit):
    (meta, rows), _ = run(
        ChainedChapterCrawler().crawl_chain(FIRST, max_chapters=limit),
        {"/one": chapter(1, navigation='<a href="#retry">下一章</a>')})
    assert bool(meta.get("stop_reason")) == (limit is None)
    assert len(rows) == 1


class Article:
    def extract_article_text(self, html, url):
        return BeautifulSoup(html, "html.parser").select_one("#content").get_text()


@pytest.mark.parametrize("target,reason", [
    (chapter(1, book="风声"), "书名"), (chapter(1, author="乙"), "作者"),
])
def test_same_number_different_book_rejected_inside_chapter(target, reason):
    async def read():
        async with httpx.AsyncClient() as client:
            return await fetch_complete_chapter(client, FIRST, "第1章", Article())

    with pytest.raises(DataIncompleteError, match=reason):
        run(read(), {"/one": chapter(1, navigation='<a href="/two">下一页</a>'), "/two": target})


def test_wrong_book_on_first_page_is_rejected_before_extracting_body():
    async def read():
        async with httpx.AsyncClient() as client:
            return await fetch_complete_chapter(
                client, FIRST, "第1章", Article(), expected_book={"title": "风声"})

    with pytest.raises(DataIncompleteError, match="书名"):
        run(read(), {"/one": chapter(1)})


def test_empty_first_catalog_page_with_next_link_is_not_skipped():
    with pytest.raises(NetworkProbeError, match="未识别到新章节"):
        catalog('<a href="/two">下一页</a>', '<a href="/a">第4章</a>')


def test_same_titles_in_two_volumes_are_not_dropped():
    first = '<a href="/a">第1章 开始</a><a href="/two">下一页</a>'
    second = '<a href="/a#top">第1章 开始</a><a href="/b">第1章 开始</a>'
    (_, rows), _ = catalog(first, second)
    assert [row[2] for row in rows] == ["https://books.test/a", "https://books.test/b"]


@pytest.mark.parametrize("second", [
    chapter(3),
    '<h1>雨声</h1><a href="/a">第1章</a><a href="/b">第2章</a>',
])
def test_chain_stops_on_number_gap_or_catalog_return(second):
    (meta, rows), _ = run(ChainedChapterCrawler().crawl_chain(FIRST), {
        "/one": chapter(1, navigation='<a href="/two">下一章</a>'),
        "/two": second,
    })
    assert len(rows) == 1
    assert meta["stop_reason"]


def test_single_link_in_short_content_box_is_a_catalog():
    page = '<div id="content"><a href="/1">第1章</a></div>'
    (kind, _), _ = run(URLClassifier().classify(FIRST), {"/one": page})
    assert kind == InputType.CATALOG_PAGE

def test_failed_chapter_does_not_supply_book_identity():
    book = {"title": "未知小说", "author": "未知"}

    async def read():
        async with httpx.AsyncClient() as client:
            return await fetch_complete_chapter(client, FIRST, "第1章", Article(), expected_book=book)

    with pytest.raises(DataIncompleteError):
        run(read(), {"/one": chapter(1, body="过短")})
    assert book == {"title": "未知小说", "author": "未知"}


def test_sibling_volumes_keep_every_chapter_and_ignore_sidebar():
    def volume(title, numbers):
        links = "".join(f'<li><a href="/chapter/{n}">第{n}章</a></li>' for n in numbers)
        return f"<h2>{title}</h2><ul>{links}</ul>"

    html = (volume("第一卷", range(1, 6)) + volume("第二卷", range(6, 12))
            + '<aside><a href="/other">第100章 推荐</a></aside>')
    (_, rows), _ = catalog(html)
    assert [row[3] for row in rows] == list(range(1, 12))


def test_restarted_volume_numbers_are_not_interleaved():
    html = "".join(f'<ul><li><a href="/{volume}/{n}">第{n}章</a></li></ul>'
                   for volume in (1, 2) for n in (1, 2))
    (_, rows), _ = catalog(html)
    assert [row[3] for row in rows] == [1, 2, 1, 2]


@pytest.mark.parametrize("previous", [
    '<a href="/one">上一頁</a>', '<a href="/one">上一页</a>',
    '<a href="/one" aria-label="上页">←</a>', '<link rel="prev" href="/one">',
])
def test_starting_inside_catalog_rewinds_then_reuses_pages(previous):
    first = '<a href="/a">第1章</a><a href="/two">下一頁</a>'
    second = previous + '<a href="/b">第2章</a><a href="/three">下一頁</a>'
    third = '<a href="/c">第3章</a>'
    (_, rows), calls = run(HeuristicCatalogExtractor().discover_catalog("https://books.test/two"),
                           {"/one": first, "/two": second, "/three": third})
    assert [row[3] for row in rows] == [1, 2, 3]
    assert calls == ["/two", "/one", "/three"]


@pytest.mark.parametrize("previous_page", [
    None, '<a href="/one">上一页</a><a href="/x">第1章</a>',
    '<h1>风声</h1><a href="/x">第1章</a>',
    '<a href="/other">下一页</a><a href="/x">第1章</a>',
])
def test_bad_previous_catalog_page_cannot_produce_full_book(previous_page):
    with pytest.raises(NetworkProbeError):
        catalog('<h1>雨声</h1><a href="/two">上一页</a><a href="/b">第2章</a>', previous_page)


@pytest.mark.parametrize("label", ["点击下一页继续阅读", "下一頁", "請點擊下一頁繼續閱讀", "下一页继续阅读"])
def test_continuation_buttons_must_include_second_half(label):
    async def read():
        async with httpx.AsyncClient() as client:
            return await fetch_complete_chapter(client, FIRST, "第1章", Article())

    part = "灯光渐渐暗下去，只留窗外的雨声。" * 20
    text, calls = run(read(), {
        "/one": chapter(1, navigation=f'<a href="/two">{label}</a>'),
        "/two": chapter(1, body=part),
    })
    assert calls == ["/one", "/two"]
    assert BODY in text and part in text


@pytest.mark.parametrize("label", ["<title>《重读《春秋》》目录</title>", "<h1>重读《春秋》</h1>"])
def test_inner_title_brackets_are_part_of_the_name(label):
    (meta, _), _ = catalog(label + '<a href="/a">第1章</a>')
    assert meta["title"] == "重读《春秋》"


@pytest.mark.parametrize("encoding,header", [
    ("utf-8", "text/html; charset=UTF-8"), ("utf-8", "text/html; charset=utf8"),
    ("utf-8-sig", "text/html"), ("utf-8-sig", "text/html; charset=GBK"),
    ("gbk", "text/html; charset=utf-8"),
])
def test_stale_charset_tag_cannot_silently_corrupt_utf8(encoding, header):
    html = '<meta charset="gbk"><h1>青山</h1>'
    response = httpx.Response(200, content=html.encode(encoding), headers={"Content-Type": header})
    assert safe_decode_response(response) == html
