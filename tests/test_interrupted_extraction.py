"""Incomplete walks must not publish a full book, even after valid chapters."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from cli import cmd_download
from core.exceptions import NetworkProbeError
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.universal_engine import UniversalNovelExtractor
from core.url_classifier import InputType


FIRST = "https://novel.test/1"
BODY = "风停了，屋檐下的雨滴纷纷落到了石阶上。" * 36
REAL_CLIENT = httpx.AsyncClient


def transport(handler):
    return patch("httpx.AsyncClient", side_effect=lambda **kw: REAL_CLIENT(
        transport=httpx.MockTransport(handler), **kw))


@pytest.mark.parametrize("ending", ["timeout", "cycle", "natural", "limit"])
def test_chapter_chain_is_separate_from_whole_book(tmp_path, monkeypatch, ending):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    original = tmp_path / "《雨声》.txt"
    original.write_bytes(b"previous complete book")
    requests = []

    def handler(request):
        requests.append(request.url.path)
        if request.url.path != "/1":
            raise httpx.ReadTimeout("test interruption")
        target = "/1" if ending == "cycle" else "/2"
        link = "" if ending == "natural" else f'<a href="{target}">下一章</a>'
        return httpx.Response(200, text=(
            f"<html><head><title>《雨声》</title></head><body><h1>第8章</h1>"
            f'<div id="content">{BODY}</div>{link}</body></html>'))

    engine = UniversalNovelExtractor(output_dir=str(tmp_path))
    engine.classifier.classify = AsyncMock(return_value=(InputType.CHAPTER_PAGE, {}))
    with transport(handler):
        paths = asyncio.run(engine.extract(
            FIRST, formats=["all"], limit_chapters=1 if ending == "limit" else None))

    partial = ending in ("timeout", "cycle")
    assert requests == (["/1", "/2"] if ending == "timeout" else ["/1"])
    assert original.read_bytes() == b"previous complete book"
    assert not Path(str(original) + ".bak").exists()
    assert set(paths) == {"txt", "epub", "json"}
    for path in paths.values():
        assert ("（未完整）" in path) == partial
        assert "单章接续" in path
    data = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert data["complete"] is not partial
    assert bool(data["stop_reason"]) == partial
    assert data["total_chapters"] == 1


@pytest.mark.parametrize("ending", ["timeout", "503", "empty", "cycle", "redirect", "repeated"])
def test_broken_pagination_rejects_partial_catalog(ending):
    def handler(request):
        if request.url.path == "/1":
            return httpx.Response(200, text='<a href="/a">第1章</a><a href="/2">下一页</a>')
        if ending == "timeout":
            raise httpx.ReadTimeout("test interruption")
        if ending == "503":
            return httpx.Response(503)
        if ending == "redirect":
            return httpx.Response(302, headers={"location": FIRST})
        if ending == "repeated":
            return httpx.Response(200, text='<a href="/a">第1章</a>')
        if ending == "cycle":
            return httpx.Response(200, text='<a href="/b">第2章</a><a href="/1">下一页</a>')
        return httpx.Response(200, text="<html>稍后再试</html>")

    with transport(handler), pytest.raises(NetworkProbeError):
        asyncio.run(HeuristicCatalogExtractor().discover_catalog(FIRST))


def test_real_next_page_link_is_followed():
    def handler(request):
        if request.url.path == "/1":
            return httpx.Response(200, text='<a href="/a">第1章</a><a href="/catalog/2">下一页</a>')
        return httpx.Response(200, text='<a href="/b">第2章</a>')

    with transport(handler):
        _, chapters = asyncio.run(HeuristicCatalogExtractor().discover_catalog(FIRST))
    assert [row[3] for row in chapters] == [1, 2]


@pytest.mark.parametrize("url,result", [
    (FIRST, None), (FIRST, "《雨声》（未完整）.txt"),
    (None, {}), (None, {"txt": "《雨声》（未完整）.txt"}),
])
def test_cli_signals_partial_or_missing_download(tmp_path, url, result):
    method = "cli.NovelDownloader.download_novel" if url else "cli.UniversalNovelExtractor.extract"
    with patch(method, new=AsyncMock(return_value=result)), pytest.raises(SystemExit) as error:
        asyncio.run(cmd_download("雨声", url, 1, None, str(tmp_path), 1))
    assert error.value.code == 2


def test_numeric_catalog_and_redirected_pagination(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor(output_dir=str(tmp_path))
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/123.html":
            return httpx.Response(302, headers={"location": "/books/123.html"})
        if request.url.path == "/books/123.html":
            return httpx.Response(200, text=(
                '<h1>雨声</h1><a href="a">第1章</a><a href="b">第2章</a>'
                '<a href="next">下一页</a>'))
        if request.url.path == "/books/next":
            return httpx.Response(200, text='<a href="c">第3章</a>')
        return httpx.Response(404)

    async def fetch(name, index, title, url, *args, **kwargs):
        assert url.startswith("https://novel.test/books/")
        return index, title, BODY + title

    engine.fetch_single_chapter = fetch
    with transport(handler):
        paths = asyncio.run(engine.extract("https://novel.test/123.html", formats=["json"]))
    assert seen == ["/123.html", "/books/123.html", "/books/next"]
    data = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert data["total_chapters"] == 3


def test_chapter_classification_reuses_html(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor(output_dir=str(tmp_path))
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, text=(
            f"<html><head><title>《雨声》</title></head><body><h1>第1章</h1>"
            f'<div id="content">{BODY}</div></body></html>'))

    with transport(handler):
        paths = asyncio.run(engine.extract(FIRST, formats=["txt"]))
    assert paths
    assert seen == ["/1"]


def test_download_probe_rejects_unavailable_next_page():
    from core.probe import MasterProbe

    def handler(request):
        if request.url.path == "/1":
            return httpx.Response(200, text='<a href="/a">第1章</a><a href="/2">下一页</a>')
        return httpx.Response(500)

    with transport(handler), pytest.raises(NetworkProbeError):
        asyncio.run(MasterProbe().probe_catalog(FIRST))


def test_cli_refresh_flag_and_status_for_title_containing_partial_marker(tmp_path):
    import cli
    paths = {"txt": str(tmp_path / "《（未完整）的旅程》.txt")}
    with patch("cli.UniversalNovelExtractor.extract", return_value=paths) as fetch:
        asyncio.run(cli.cmd_extract("旅程", "txt", 1, None, str(tmp_path), 2, refresh_chapters=True))
        assert fetch.await_args.kwargs["refresh_chapters"] is True
        asyncio.run(cli.cmd_download("旅程", None, 1, None, str(tmp_path), 2))
