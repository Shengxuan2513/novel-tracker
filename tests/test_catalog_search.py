"""Catalog search uses only simulated HTTP responses in these tests."""

import asyncio
from collections import Counter
from unittest.mock import patch

import httpx
import pytest

from core.catalog_search import find_catalog_candidates
from core.direct_site_search import DirectSiteSearchHub
from core.redirect_resolver import RedirectResolver
from sources.baidu_source import BaiduSearchSource


CLIENT = httpx.AsyncClient
BOOK = "雨声"
URL = "https://books.test/book/123"


def clients(handler):
    def create(**kwargs):
        assert kwargs.get("verify", True) is not False
        return CLIENT(transport=httpx.MockTransport(handler), **kwargs)
    return patch("httpx.AsyncClient", side_effect=create)


async def search(**kwargs):
    return await find_catalog_candidates(
        BOOK, resolver=RedirectResolver(), timeout=1, headers={}, **kwargs)


def results(*urls):
    return httpx.Response(200, text=''.join(
        f'<div class="result"><h3><a href="{url}">{BOOK}</a></h3></div>' for url in urls))


def test_bounded_parallelism_with_one_client_and_no_duplicate_query():
    requests = []
    active = Counter()
    peak = host_peak = 0

    async def handler(request):
        nonlocal peak, host_peak
        host = request.url.host
        requests.append((host, request.url.params.get("q", request.url.params.get("wd"))))
        active[host] += 1
        peak = max(peak, sum(active.values()))
        host_peak = max(host_peak, active[host])
        try:
            await asyncio.sleep(0.002)
            return results(URL)
        finally:
            active[host] -= 1

    with clients(handler) as factory:
        found = asyncio.run(search(concurrency=32))
    assert found == [URL]
    assert factory.call_count == 1
    assert len(set(requests)) == len(requests) == len(DirectSiteSearchHub.SEARCH_ENDPOINTS) + 17
    assert 1 < peak <= 6
    assert host_peak == 1
    assert not sum(active.values())


def test_early_results_survive_deadline_and_slow_requests_are_cancelled(caplog):
    waiting = []
    closed = []

    async def handler(request):
        if request.url.host == "m.51read.org":
            return httpx.Response(200, text=f'<a href="{URL}/xiaoshuo/">{BOOK}</a>')
        waiting.append(request.url.host)
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(request.url.host)

    async def bounded():
        return await asyncio.wait_for(search(budget=0.15), timeout=2)

    with clients(handler):
        assert asyncio.run(bounded()) == [URL + "/xiaoshuo/"]
    assert waiting and sorted(waiting) == sorted(closed)
    assert "超出搜索时间预算" in caplog.text


def test_cancellation_propagates_without_background_jobs():
    async def scenario():
        started = asyncio.Event()
        running = set()

        async def handler(request):
            running.add(request.url)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                running.remove(request.url)

        with clients(handler):
            task = asyncio.create_task(search(concurrency=2))
            await asyncio.wait_for(started.wait(), timeout=1)
            assert 1 <= len(running) <= 2
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not running
            assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_disabled_providers_are_not_retried_or_logged_with_book_name(caplog):
    counts = Counter()

    def handler(request):
        counts[request.url.host] += 1
        return httpx.Response(503)

    with clients(handler):
        assert asyncio.run(search()) == []
    assert max(counts.values()) == 1
    assert "HTTP 503" in caplog.text and BOOK not in caplog.text


def test_canonical_urls_preserve_query_and_escaped_path():
    def handler(request):
        return results(
            URL + "#1", "https://BOOKS.test:443/book/123#2", URL + "?id=1", URL + "?id=2",
            URL + "/a%2Fb", URL + "/a/b", "mailto:a@b", "https://u:p@books.test/",
            "https://bad.test:99000/book", "https://[invalid")

    with clients(handler):
        assert asyncio.run(search()) == [
            URL, URL + "?id=1", URL + "?id=2", URL + "/a%2Fb", URL + "/a/b"
        ]


def test_redirects_resolved_once_then_deduplicated():
    jumps = []

    def handler(request):
        if request.url.path == "/link":
            jumps.append(request.method)
            return httpx.Response(302, headers={"Location": URL + "#from-search"})
        return results("https://www.baidu.com/link?url=abc", URL)

    with clients(handler):
        assert asyncio.run(search()) == [URL]
    assert jumps == ["HEAD"]


def test_unresolved_redirect_is_not_a_candidate_or_permanent_cache_hit():
    resolver = RedirectResolver()
    jump = "https://www.baidu.com/link?url=abc"
    available = False

    def handler(request):
        if request.url.path == "/link":
            if available:
                return httpx.Response(302, headers={"Location": URL})
            return httpx.Response(503)
        return results(jump)

    with clients(handler):
        kwargs = dict(resolver=resolver, timeout=1, headers={})
        assert not asyncio.run(find_catalog_candidates(BOOK, **kwargs))
        available = True
        assert asyncio.run(find_catalog_candidates(BOOK, **kwargs)) == [URL]
    assert not resolver.is_redirect_url("https://notbaidu.com/link?a=2")


def test_direct_search_ignores_image_anchors_and_decodes_unlabelled_gbk():
    def handler(request):
        if request.url.host == "www.bige3.cc":
            return httpx.Response(200, content=(
                f'<a href="{URL}"><img></a><a href="{URL}">《雨声》</a>'
                '<a href="/book/empty"><img></a>').encode("gbk"))
        return httpx.Response(200, text="")

    with clients(handler):
        assert asyncio.run(search()) == [URL]


def test_standalone_baidu_uses_matched_result_body():
    html = f'<div class="result"><h3><a href="{URL}">雨声</a></h3><p>作者：甲 第12章 新雨</p></div>'
    with clients(lambda request: httpx.Response(200, text=html)):
        entries = asyncio.run(BaiduSearchSource().search(BOOK))
    assert len(entries) == 1
    assert entries[0].book_url == URL
    assert entries[0].author == "甲"
    assert entries[0].latest_chapter_num == 12


def test_empty_title_does_not_make_a_request():
    with clients(lambda request: pytest.fail("unexpected request")) as factory:
        assert not asyncio.run(find_catalog_candidates(
            "  ", resolver=RedirectResolver(), timeout=1, headers={}))
    factory.assert_not_called()


def test_redirect_volume_is_bounded_even_for_long_search_result_pages():
    redirects = []
    batches = []

    def handler(request):
        if request.url.path == "/link":
            redirects.append(request.url)
            return httpx.Response(302, headers={"Location": URL})
        batches.append(request.url)
        return results(*(f"https://www.baidu.com/link?url={len(batches)}-{i}" for i in range(100)))

    with clients(handler):
        assert asyncio.run(search(budget=5)) == [URL]
    assert len(redirects) == 40


def test_duckduckgo_display_label_is_not_mistaken_for_the_url():
    def handler(request):
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(200, text=(
                '<div class="results"><a class="result__url" '
                'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fbooks.test%2Fbook%2F123">'
                'books.test › book</a></div>'))
        return httpx.Response(200)

    with clients(handler):
        assert asyncio.run(search()) == [URL]


def test_invalid_budget_and_concurrency_do_not_start_work():
    with clients(lambda request: pytest.fail("unexpected request")) as factory:
        for invalid in ({"budget": 0}, {"budget": float("nan")}, {"concurrency": True}):
            with pytest.raises(ValueError):
                asyncio.run(search(**invalid))
    factory.assert_not_called()
