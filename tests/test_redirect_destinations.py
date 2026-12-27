"""Keep unrelated links and error pages out of the catalog selection pool."""
import asyncio
from unittest.mock import patch

import httpx
import pytest

from core.redirect_resolver import RedirectResolver


URL = "https://books.test/book/7"
JUMP = "https://www.so.com/link?m=abc"


def resolve(handler, url=JUMP):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            return await RedirectResolver().resolve_single_url(url, client)

    return asyncio.run(run())


def test_external_destination_wins_over_third_party_widget_on_landing_page():
    def serve(req):
        if req.url.host == "www.so.com":
            return httpx.Response(302, headers={"Location": URL})
        return httpx.Response(200, text='<script>window.location.replace("https://other.test")</script>')

    assert resolve(serve) == URL


@pytest.mark.parametrize("body", [
    '<script>text.replace("https://books.test/unrelated")</script>',
    '<a href="/share?url=https://books.test/other">分享</a>',
    '<meta name="example" content="0;url=https://books.test/other">',
    '<meta http-equiv="refresh" content="0;url=javascript:void(0)">',
    '<meta http-equiv="refresh" content="0;url=https://not:a-secret@books.test/">',
    '<meta http-equiv="refresh" content="0;url=https://www.so.com/link?m=next">',
])
def test_unrelated_text_is_not_a_redirect(body):
    assert resolve(lambda req: httpx.Response(200, text=body)) == JUMP


@pytest.mark.parametrize("body", [
    '<meta http-equiv="Refresh" content="0; URL = //books.test/book/7">',
    '<script> window.location.replace( "https://books.test/book/7" ); </script>',
])
def test_literal_redirects(body):
    assert resolve(lambda req: httpx.Response(200, text=body)) == URL


def test_baidu_query_with_provider_domain_uses_baidu_head_and_reuses_success():
    url = "https://www.baidu.com/link?url=so.com"
    calls = []

    def serve(request):
        calls.append(request.method)
        return httpx.Response(302, headers={"Location": "//books.test/book/7"})

    async def run():
        reader = RedirectResolver()
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            assert await reader.resolve_single_url(url, client) == URL
            assert await reader.resolve_single_url(url, client) == URL

    asyncio.run(run())
    assert calls == ["HEAD"]


def test_sogou_redirect_to_error_is_not_a_permanent_cache_hit():
    url = "https://www.sogou.com/link?url=7"
    available = False

    def serve(request):
        if request.url.host == "www.sogou.com":
            return httpx.Response(302, headers={"Location": URL})
        return httpx.Response(200 if available else 503)

    async def run():
        nonlocal available
        reader = RedirectResolver()
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve), follow_redirects=True) as client:
            assert await reader.resolve_single_url(url, client) == url
            available = True
            assert await reader.resolve_single_url(url, client) == URL

    asyncio.run(run())


def test_batched_results_drop_unresolved_and_repeated_links():
    resolver = RedirectResolver()
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    with patch("httpx.AsyncClient", return_value=client):
        assert asyncio.run(resolver.resolve_all([URL, JUMP, URL])) == [URL]
    with pytest.raises(ValueError):
        asyncio.run(resolver.resolve_all([JUMP], concurrency=0))
