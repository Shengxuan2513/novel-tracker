"""Cancellation, memory bounds, and catalog identity in download paths."""
import asyncio
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from core.chapter_workers import run_chapter_workers
from core.downloader import NovelDownloader
from core.formatters import TxtFormatter


def test_large_catalog_limits_live_tasks_and_visits_each_chapter_once():
    async def check():
        workers, seen = set(), []

        async def collect(item):
            workers.add(asyncio.current_task())
            await asyncio.sleep(0)
            seen.append(item)

        await run_chapter_workers(range(2000), 4, collect)
        assert len(workers) == 4
        assert sorted(seen) == list(range(2000))

    asyncio.run(check())


@pytest.mark.parametrize("cancel", [False, True])
def test_drains_started_chapters_on_failure_or_cancellation(cancel):
    async def check():
        entered, release = asyncio.Event(), asyncio.Event()
        started, exited = set(), set()

        async def collect(item):
            started.add(item)
            if len(started) == 3:
                entered.set()
            try:
                if not cancel and item == 2:
                    raise OSError("write error")
                await release.wait()
            finally:
                exited.add(item)

        task = asyncio.create_task(run_chapter_workers(range(400), 3, collect))
        await asyncio.wait_for(entered.wait(), 2)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else OSError):
            await task
        assert started == exited == {0, 1, 2}

    asyncio.run(check())


@pytest.mark.parametrize("value", [True, -1, 0, 1.2])
def test_invalid_download_parameters_fail_before_probe(tmp_path, value):
    with pytest.raises(ValueError):
        NovelDownloader(str(tmp_path), concurrency=value)
    app = NovelDownloader(str(tmp_path))
    app.probe.probe_catalog = AsyncMock()
    for option in ("start_chapter", "limit_chapters"):
        with pytest.raises(ValueError):
            asyncio.run(app.download_novel("雨声", "https://book.test/", **{option: value}))
    app.probe.probe_catalog.assert_not_called()


@pytest.mark.parametrize("fallback_author", ["甲", "乙"])
def test_legacy_download_rechecks_author_on_primary_and_fallback(tmp_path, fallback_author):
    book = tmp_path / "《雨声》.txt"
    TxtFormatter.export(str(book), {"title": "雨声", "author": "甲"}, [(1, "第1章 春", "原文。" * 250)])
    original = book.read_bytes()
    requests = []

    def respond(request):
        path = request.url.path
        requests.append(path)
        author = {"/book": "甲", "/primary": "乙", "/other": fallback_author}[path]
        if path == "/book":
            body = '<div><a href="/primary">第1章 春</a></div>'
        else:
            text = (author + "的正文，山道已有薄霜，纸伞下的主人慢慢走过石桥。") * 40
            body = f"<h1>第1章 春</h1><article><p>{text}</p></article>"
        html = (f'<meta property="og:novel:book_name" content="雨声">'
                f'<meta property="og:novel:author" content="{author}">')
        return httpx.Response(200, text=f"<html><head>{html}</head><body>{body}</body></html>")

    client = httpx.AsyncClient
    app = NovelDownloader(str(tmp_path))
    app.router.fallback_route = AsyncMock(return_value=("未经核验", "https://book.test/other"))
    with patch("httpx.AsyncClient", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
        result = asyncio.run(app.download_novel("雨声", "https://book.test/book"))
    assert requests == ["/book", "/primary", "/other"]
    if fallback_author == "乙":
        assert result is None
        assert book.read_bytes() == original
    else:
        assert result == str(book)
        assert "甲的正文" in book.read_text(encoding="utf8")
        assert "乙的正文" not in book.read_text(encoding="utf8")
