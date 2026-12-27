"""Local exports must stay readable by the tools that produced them."""
import asyncio
import html
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from core._update_checks import read_for_update
from core.auto_update import AutoUpdates
from core.book_document import parse_document, read_book
from core.book_health_auditor import NovelHealthAuditor
from core.export_guard import check_existing_exports
from core.formatters import EpubFormatter, TxtFormatter
from core.incremental_updater import IncrementalNovelUpdater
from core.tracker import NovelTracker
from core.universal_engine import UniversalNovelExtractor


URL = "https://library.test/catalog"
META = dict(title="我在《春秋》里", author="小雨")
BODY = "春天到了，小桥下流水淙淙，雨点落在石板上。远处传来牧童轻快的笛声。" * 17
LINES = ["1、许愿。", "2、还愿。", "第二章里，他说过这句话。", "第三卷宗已经送走。",
         "小于 3 < 5，大于 5 > 3，A&B 和“引号”。"]


def row(index, number):
    return index, f"第{number}章", f"https://library.test/{number}", number


def body(n):
    return f"第 {n} 天。" + BODY


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    folder = tmp_path / "downloads"
    folder.mkdir()
    client = httpx.AsyncClient

    def serve(req):
        if req.url.host != "library.test":
            pytest.fail(f"Unexpected network request: {req.url}")
        metadata = (f'<meta property="og:novel:book_name" content="{META["title"]}">'
                    f'<meta property="og:novel:author" content="{META["author"]}">')
        if req.url.path == "/catalog":
            payload = "".join(f'<a href="/{n}">第{n}章</a>' for n in range(1, 6))
        else:
            number = int(req.url.path.strip("/"))
            paras = "".join(f"<p>{html.escape(line)}</p>" for line in [body(number), *LINES])
            payload = f'<h1>第{number}章</h1><div id="content">{paras}</div>'
        return httpx.Response(200, html=f"<html><head>{metadata}</head><body>{payload}</body></html>")

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    return folder


def test_read_and_reexport_real_catalog_with_lists_and_nested_title(library):
    engine = UniversalNovelExtractor(output_dir=library)
    engine.router.fallback_route = AsyncMock(return_value=(None, ""))
    paths = asyncio.run(engine.extract(URL, formats=["all"]))
    assert set(paths) == {"txt", "epub", "json"}
    title, author, _, chapters = read_for_update(paths["txt"])
    assert (title, author) == (META["title"], META["author"])
    assert [c.number for c in chapters] == list(range(1, 6))
    parsed = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
    assert parsed["book_title"] == title
    for line in LINES:
        assert line in chapters[0].body
        assert line in "".join(parsed["chapters"][0]["paragraphs"])
    assert asyncio.run(engine.extract(URL, formats=["all"])) == paths
    engine.router.fallback_route.assert_not_awaited()

    tracker = NovelTracker()
    tracker.add_book(title, author, catalog_url=URL)
    books = tracker.get_all()
    progress, status = asyncio.run(AutoUpdates(tracker, books).sync(books[0]))
    assert status == "current"
    assert progress["new_chapter_num"] == 5


@pytest.mark.parametrize("labels,expected", [
    (["1、初见", "2、再会"], [1, 2]),
    (["1. 初见", "2. 再会"], [1, 2]),
    (["正文 第1章 初见", "正文 第2章 再会"], [1, 2]),
    (["第１章 初见", "第兩節 再会"], [1, 2]),
    (["第一〇一章", "第一〇二章"], [101, 102]),
    (["第一章 初见", "2、再会", "第3章 离别"], [1, 2, 3]),
])
def test_heading_styles_survive_txt_and_epub_round_trip(library, labels, expected):
    txt = library / "《我在《春秋》里》.txt"
    rows = [(index, label, body(index)) for index, label in enumerate(labels, 1)]
    TxtFormatter.export(str(txt), META, rows)
    EpubFormatter.export(str(txt.with_suffix(".epub")), META, rows)
    _, _, _, chapters = read_for_update(txt)
    assert [c.number for c in chapters] == expected
    check_existing_exports([txt, txt.with_suffix(".epub")], META["title"], META["author"],
                           len(rows), chapter_titles=labels)


def test_explicit_range_can_be_reextracted_after_manual_update(library):
    engine = UniversalNovelExtractor(output_dir=library)
    engine.router.fallback_route = AsyncMock(return_value=(None, ""))

    async def extract():
        return await engine.extract(URL, formats=["all"], start_chapter=3, limit_chapters=2)

    paths = asyncio.run(extract())
    originals = {p: Path(p).read_bytes() for p in paths.values()}
    updater = IncrementalNovelUpdater()
    updater.universal_engine.fetch_single_chapter = AsyncMock()
    assert asyncio.run(updater.update_book(paths["epub"], URL))
    updater.universal_engine.fetch_single_chapter.assert_not_awaited()
    assert all(Path(p).read_bytes() == old for p, old in originals.items())
    assert asyncio.run(extract()) == paths


@pytest.mark.parametrize("mode", ["update", "repair"])
@pytest.mark.parametrize("suffix", ["", "（未完整）"])
def test_range_uses_source_position_not_printed_ordinal(library, mode, suffix):
    txt = library / f"《我在《春秋》里》（章节范围2-4）{suffix}.txt"
    rows = [(i, f"第{n}章", "【暂缺】" if n == 103 else body(n))
            for i, n in [(2, 102), (3, 103), (4, 104)]]
    TxtFormatter.export(str(txt), META, rows)
    updater = IncrementalNovelUpdater()
    updater._catalog = AsyncMock(return_value=(URL, [row(i, i + 100) for i in range(1, 7)]))
    fetch = AsyncMock(return_value=(3, "第103章", body(103)))
    updater.universal_engine.fetch_single_chapter = fetch
    if mode == "update":
        assert asyncio.run(updater.update_book(txt))
    else:
        with patch("core.book_health_auditor.IncrementalNovelUpdater", return_value=updater):
            assert asyncio.run(NovelHealthAuditor().repair_file(txt)) == {"repaired": 1, "remaining": 0}
    fetch.assert_awaited_once()
    assert fetch.await_args.args[1:3] == (3, "第103章")
    for path in (txt, txt.with_suffix(".epub")):
        assert [c.number for c in parse_document(read_book(path)[2])[1]] == [102, 103, 104]


@pytest.mark.parametrize("positions", [[1, 2, 3], [2, 3, 3], [2, 4, 3], [3, 4, 5]])
def test_range_rejects_shifted_or_ambiguous_positions(library, positions):
    txt = library / "《我在《春秋》里》（章节范围2-4）.txt"
    TxtFormatter.export(str(txt), META, [(2, "第2章", body(2)), (4, "第4章", body(4))])
    before = txt.read_bytes()
    updater = IncrementalNovelUpdater()
    updater._catalog = AsyncMock(return_value=(URL, [row(i, n) for n, i in enumerate(positions, 2)]))
    fetch = AsyncMock()
    updater.universal_engine.fetch_single_chapter = fetch
    with pytest.raises(ValueError, match="范围"):
        asyncio.run(updater.update_book(txt))
    assert txt.read_bytes() == before
    fetch.assert_not_awaited()
