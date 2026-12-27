"""Legacy files omitted book_name and could represent two different titles."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from core.book_document import read_book
from core.chapter_storage import ChapterStorage
from core.universal_engine import UniversalNovelExtractor


TITLE = "雨后初晴"
AUTHOR = "秋山"
URL = "https://sample.test/1"
PROSE = "渡口的浮桥又添了两块木板，竹林里的小径一直伸向远处的山谷。" * 25
OLD = "旧版正文。" + PROSE


def legacy(storage, index=1, url=URL, **changes):
    # 6e0baeb flattened 雨后《初晴》 to 雨后初晴 before computing its cache path.
    folder = Path(storage.get_chapters_dir(TITLE, AUTHOR))
    file = folder / f"{index:05d}.json"
    data = dict(index=index, title=f"第{index}章", complete=True, author=AUTHOR, url=url, content=OLD)
    data.update(changes)
    file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")
    return file


@pytest.mark.parametrize("stored,current,hit", [
    (URL, URL, True),
    (URL, "https://sample.test/2", False),
    (URL, "https://another.test/1", False),
    (URL, URL + "?edition=2", False),
    ("", "", False),
    ("chapter/1", "chapter/1", False),
    ("file:///tmp/book", "file:///tmp/book", False),
    ("https://[", "https://[", False),
    (None, URL, False),
])
def test_legacy_reuse_requires_same_absolute_chapter_url(tmp_path, stored, current, hit):
    storage = ChapterStorage(tmp_path)
    file = legacy(storage, url=stored)
    before = file.read_bytes()
    assert storage.get_chapter(TITLE, 1, AUTHOR)["content"] == OLD
    expected = [(1, "第一章", current, 1)]
    assert storage.get_cached_indices(TITLE, AUTHOR, expected) == ({1} if hit else set())
    assert storage.get_cached_indices(TITLE, AUTHOR) == set()
    assert file.read_bytes() == before


def test_direct_fetch_rechecks_old_url_and_preserves_original(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor()
    file = legacy(engine.storage)
    original = file.read_bytes(), file.stat().st_mtime_ns

    async def fetch(url):
        return await engine.fetch_single_chapter(
            TITLE, 1, "第1章", url, asyncio.Semaphore(1), client=object(), book_author=AUTHOR)

    new = "另一部书的正文。" + PROSE
    with patch("core.universal_engine.fetch_complete_chapter", new_callable=AsyncMock) as read:
        read.return_value = new
        assert asyncio.run(fetch(URL))[2] == OLD
        read.assert_not_awaited()
        assert asyncio.run(fetch("https://other.test/1"))[2] == new
        read.assert_awaited_once()
        assert asyncio.run(fetch("https://mirror.test/1"))[2] == new
        read.assert_awaited_once()
    assert (file.read_bytes(), file.stat().st_mtime_ns) == original
    restarted = ChapterStorage()
    assert restarted.get_chapter(TITLE, 1, AUTHOR)["book_name"] == TITLE
    assert restarted.load_all_chapters(TITLE, AUTHOR) == [(1, "第1章", new)]
    assert restarted.get_cached_indices(TITLE, AUTHOR) == {1}


@pytest.mark.parametrize("key,value", [("index", 99), ("author", "别人"), ("book_name", "雨后《初晴》")])
def test_wrong_record_identity_cannot_be_reused_or_erased(tmp_path, key, value):
    storage = ChapterStorage(tmp_path)
    file = legacy(storage)
    record = json.loads(file.read_text("utf8"))
    record[key] = value
    file.write_text(json.dumps(record), encoding="utf8")
    before = file.read_bytes()
    assert storage.get_chapter(TITLE, 1, AUTHOR) is None
    storage.save_chapter(TITLE, 1, "第1章", PROSE, URL, author=AUTHOR)
    assert storage.get_chapter(TITLE, 1, AUTHOR)["content"] == PROSE
    assert file.read_bytes() == before


def test_upgrade_checks_each_legacy_row_then_reuses_the_verified_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor()
    engine.router.fallback_route = AsyncMock(return_value=(None, ""))
    files = [legacy(engine.storage), legacy(engine.storage, 2, "https://old.test/2"),
             legacy(engine.storage, 3, "")]
    originals = [file.read_bytes() for file in files]
    calls = []

    def respond(req):
        if req.url.host != "sample.test":
            pytest.fail(f"Unexpected request: {req.url}")
        calls.append(req.url.path)
        if req.url.path == "/catalog":
            text = "".join(f'<a href="/{n}">第{n}章</a>' for n in range(1, 4))
        else:
            n = int(req.url.path[1:])
            text = f'<h1>第{n}章</h1><div id="content"><p>新内容{n}。{PROSE}</p></div>'
        meta = f'<meta property="og:novel:book_name" content="{TITLE}"><meta property="og:novel:author" content="{AUTHOR}">'
        return httpx.Response(200, html=f"<html><head>{meta}</head><body>{text}</body></html>")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))

    def extract():
        return asyncio.run(engine.extract("https://sample.test/catalog", formats=["all"]))

    paths = extract()
    assert sorted(calls) == ["/2", "/3", "/catalog"]
    assert set(paths) == {"txt", "epub", "json"}
    for fmt, path in paths.items():
        text = Path(path).read_text("utf8") if fmt == "json" else read_book(path)[2]
        assert text.count("旧版正文") == 1
        assert "新内容2。" in text and "新内容3。" in text
    calls.clear()
    assert extract() == paths
    assert calls == ["/catalog"]
    assert [file.read_bytes() for file in files] == originals
    assert len(engine.storage.load_all_chapters(TITLE, AUTHOR)) == 3
    engine.router.fallback_route.assert_not_awaited()
