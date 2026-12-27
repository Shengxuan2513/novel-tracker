"""Maintenance must preserve both copies and never certify a broken retry."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from httpx import AsyncClient
import pytest

from core.book_document import parse_document, read_book
from core.book_health_auditor import NovelHealthAuditor
from core.formatters import EpubFormatter, TxtFormatter
from core.incremental_updater import IncrementalNovelUpdater
from core.safe_publish import ConcurrentBookChange


META = {"title": "山路", "author": "小雨"}
SOURCE = "https://books.test/list"
BODY = "    南山下有一条小路，是进城的必经之路。" * 24 + "\n\n    山脚下有一间小屋。"


def row(number, heading=None):
    return number, heading or f"第{number}章", f"https://books.test/{number}", number


def write_pair(txt, body=BODY):
    rows = [(1, "第1章", body)]
    TxtFormatter.export(str(txt), META, rows, SOURCE)
    EpubFormatter.export(str(txt.with_suffix(".epub")), META, rows, SOURCE)


def text(path):
    return path.read_text(encoding="utf-8")


@pytest.fixture
def txt(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "《山路》.txt"


@pytest.fixture
def updater(txt, monkeypatch):
    def reject(request):
        pytest.fail(f"Unexpected network request: {request.url}")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reject), **kw))
    update = IncrementalNovelUpdater()
    update._catalog = AsyncMock(return_value=(SOURCE, [row(1), row(2)]))
    update.universal_engine.fetch_single_chapter = AsyncMock(return_value=(2, "第2章", BODY))
    return update


def repair(path, updater):
    with patch("core.book_health_auditor.IncrementalNovelUpdater", return_value=updater):
        return asyncio.run(NovelHealthAuditor().repair_file(path))


def test_epub_update_keeps_sibling_preface_and_indentation(txt, updater):
    write_pair(txt)
    txt.write_text(text(txt).replace("作者：小雨", "作者：小雨\n编校记录：标点已核对"), encoding="utf-8")
    original = txt.read_bytes()
    epub = txt.with_suffix(".epub")
    assert asyncio.run(updater.update_book(epub))
    assert "编校记录：标点已核对" in text(txt)
    assert f"提取来源：{SOURCE}" in text(txt)
    assert "【正文导出版】共 2 章" in text(txt)
    assert "共 1 章" not in text(txt)
    assert "    山脚下有一间小屋。" in text(txt)
    assert Path(str(txt) + ".bak").read_bytes() == original
    assert len(parse_document(read_book(epub)[2])[1]) == 2


def test_epub_only_generates_txt_metadata(txt, updater):
    epub = txt.with_suffix(".epub")
    EpubFormatter.export(str(epub), META, [(1, "第1章", BODY)])
    assert asyncio.run(updater.update_book(epub))
    assert text(txt).startswith("《山路》\n作者：小雨\n【正文导出版】共 2 章")
    assert read_book(txt)[:2] == ("山路", "小雨")


def test_partial_update_then_repair_refreshes_status_both_ways(txt, updater):
    write_pair(txt)
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    fetch = updater.universal_engine.fetch_single_chapter
    fetch.side_effect = lambda name, index, heading, *a, **kw: (
        index, heading, "【暂缺】" if index == 2 else f"新章{index}。{BODY}")
    assert not asyncio.run(updater.update_book(txt))
    assert "【未完整，含暂缺章节】共 2 章" in text(txt)
    fetch.side_effect = None
    assert repair(txt.with_suffix(".epub"), updater) == {"repaired": 1, "remaining": 0}
    assert "【正文导出版】共 3 章" in text(txt)
    assert "未完整" not in text(txt)


@pytest.mark.parametrize("conflict", ["title", "author", "progress", "content"])
@pytest.mark.parametrize("audit", [True, False])
def test_sibling_conflict_aborts_before_network(txt, updater, conflict, audit):
    txt.write_text("《山路》\n作者：小雨\n第1章\n短章", encoding="utf-8")
    epub = txt.with_suffix(".epub")
    rows = [(1, "第1章", "不同版本" if conflict == "content" else "短章")]
    meta = dict(META)
    if conflict == "progress":
        rows.append((2, "第2章", BODY))
    if conflict in ("title", "author"):
        meta[conflict] = "另一本书"
    EpubFormatter.export(str(epub), meta, rows)
    before = txt.read_bytes(), epub.read_bytes()
    with pytest.raises(ValueError, match="不一致"):
        if audit:
            repair(epub, updater)
        else:
            asyncio.run(updater.update_book(txt))
    assert before == (txt.read_bytes(), epub.read_bytes())
    updater._catalog.assert_not_awaited()


@pytest.mark.parametrize("entries", [
    [row(2), row(2)], [row(3), row(2)], [row(2, "第3章")],
    [row(2.5)], [row(-1)], [row(float("nan"))], [row(float("inf"))],
    [row(10**10)], [row(1, "第一章 另一卷"), row(2)],
])
def test_unsafe_catalog_cannot_start_download(txt, updater, entries):
    txt.write_text(f"第1章 初见\n{BODY}", encoding="utf-8")
    before = txt.read_bytes()
    updater._catalog.return_value = SOURCE, entries
    with pytest.raises(ValueError):
        asyncio.run(updater.update_book(txt))
    assert txt.read_bytes() == before
    updater.universal_engine.fetch_single_chapter.assert_not_awaited()


@pytest.mark.parametrize("numbers", [(2, 1), (1, 10**10), (1, 1)])
def test_invalid_local_numbering_aborts_before_expanding_gaps(txt, updater, numbers):
    txt.write_text("\n".join(f"第{n}章\n{BODY}" for n in numbers), encoding="utf-8")
    with pytest.raises(ValueError):
        NovelHealthAuditor().audit_file(txt)
    with pytest.raises(ValueError):
        asyncio.run(updater.update_book(txt))
    updater._catalog.assert_not_awaited()


def test_special_titles_do_not_create_synthetic_gaps(txt, updater):
    write_pair(txt)
    updater._catalog.return_value = SOURCE, [row(0, "序章"), row(1), row(2), row(999998, "终章")]
    assert asyncio.run(updater.update_book(txt))
    assert [c.number for c in parse_document(text(txt))[1]] == [1, 2]
    updater.universal_engine.fetch_single_chapter.assert_awaited_once()


def test_short_original_requires_matching_longer_copy(txt, updater):
    write_pair(txt, "我只写了一句。")
    before = txt.read_bytes()
    updater._catalog.return_value = SOURCE, [row(1)]
    assert repair(txt, updater) == {"repaired": 0, "remaining": 1}
    assert txt.read_bytes() == before
    updater.universal_engine.fetch_single_chapter.return_value = (1, "第1章", "我只写了一句。\n" + BODY)
    assert repair(txt, updater) == {"repaired": 1, "remaining": 0}
    assert "我只写了一句。" in text(txt)


def test_unexpected_heading_in_fetched_body_does_not_corrupt_book(txt, updater):
    write_pair(txt)
    epub = txt.with_suffix(".epub")
    before = txt.read_bytes(), epub.read_bytes()
    updater.universal_engine.fetch_single_chapter.return_value = (2, "第2章", BODY + "\n第9章 误入\n" + BODY)
    with pytest.raises(ValueError, match="原样读取"):
        asyncio.run(updater.update_book(txt))
    assert before == (txt.read_bytes(), epub.read_bytes())


def test_concurrent_edit_to_other_format_wins(txt, updater):
    write_pair(txt)
    epub = txt.with_suffix(".epub")
    before = epub.read_bytes()

    async def fetch(*args, **kwargs):
        txt.write_text("另一进程的新版本", encoding="utf-8")
        return 2, "第2章", BODY

    updater.universal_engine.fetch_single_chapter.side_effect = fetch
    with pytest.raises(ConcurrentBookChange):
        asyncio.run(updater.update_book(epub))
    assert epub.read_bytes() == before
    assert text(txt) == "另一进程的新版本"


@pytest.mark.parametrize("name,payload", [
    ("OEBPS/cover.png", b"image"),
    ("OEBPS/extra.xhtml", b'<img src="data:image/png;base64,AAA" />'),
    ("OEBPS/notes.xhtml", b'<aside epub:type="footnote">note</aside>'),
])
def test_rich_epub_cannot_be_replaced_by_text_export(txt, updater, name, payload):
    import zipfile
    write_pair(txt)
    epub = txt.with_suffix(".epub")
    with zipfile.ZipFile(epub, "a") as archive:
        archive.writestr(name, payload)
    before = txt.read_bytes(), epub.read_bytes()
    with pytest.raises(ValueError, match="纯文本"):
        asyncio.run(updater.update_book(txt))
    with pytest.raises(ValueError, match="纯文本"):
        repair(epub, updater)
    assert before == (txt.read_bytes(), epub.read_bytes())
    updater._catalog.assert_not_awaited()


def test_automatic_discovery_requires_same_title_and_known_author(txt):
    write_pair(txt)
    update = IncrementalNovelUpdater()
    engine = update.universal_engine
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=[SOURCE])
    update.catalog_extractor.discover_catalog = AsyncMock(return_value=(
        {"title": "山路", "author": "未知"}, [row(1), row(2)]))
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    engine.fetch_single_chapter = AsyncMock()
    assert not asyncio.run(update.update_book(txt))
    engine.probe_catalog_usability.assert_not_awaited()
    engine.fetch_single_chapter.assert_not_awaited()


def test_unknown_author_requires_overlapping_named_chapter_for_auto_source(txt, updater):
    txt.write_text(f"第一章 起点\n{BODY}", encoding="utf-8")
    with pytest.raises(ValueError, match="副标题"):
        asyncio.run(updater.update_book(txt))
    updater.universal_engine.fetch_single_chapter.assert_not_awaited()
    updater._catalog.return_value = SOURCE, [row(1, "第1章 起点"), row(2)]
    assert asyncio.run(updater.update_book(txt))


def test_failure_cancels_other_workers_and_preserves_files(txt, updater):
    write_pair(txt)
    before = txt.read_bytes()
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    events = []

    async def run():
        started = asyncio.Event()

        async def fetch(name, index, *args, **kwargs):
            if index == 2:
                await started.wait()
                raise RuntimeError("unexpected worker failure")
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append("cancelled")

        updater.universal_engine.fetch_single_chapter.side_effect = fetch
        with pytest.raises(RuntimeError, match="unexpected worker failure"):
            await asyncio.wait_for(updater.update_book(txt), timeout=5)
        assert events == ["cancelled"]

    asyncio.run(run())
    assert txt.read_bytes() == before
    assert not Path(str(txt) + ".bak").exists()


@pytest.mark.parametrize("mode", ["update", "repair"])
def test_contradictory_chapter_author_never_reaches_body_extraction(txt, mode):
    TxtFormatter.export(str(txt), META, [(1, "第1章", BODY), (3, "第3章", BODY)])
    original = txt.read_bytes()
    update = IncrementalNovelUpdater()
    update._catalog = AsyncMock(return_value=(SOURCE, [row(1), row(2), row(3)]))
    engine = update.universal_engine
    engine.router.fallback_route = AsyncMock(return_value=(None, ""))
    html = '<meta property="og:novel:author" content="不同作者"><h1>第2章</h1>'
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=html))
    client = httpx.AsyncClient

    with patch("httpx.AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)), \
            patch.object(engine.extractor, "extract_article_text", return_value=BODY) as extract:
        if mode == "update":
            assert not asyncio.run(update.update_book(txt))
        else:
            assert repair(txt, update) == {"repaired": 0, "remaining": 1}
    extract.assert_not_called()
    assert txt.read_bytes() == original
    assert not txt.with_suffix(".epub").exists()


@pytest.mark.parametrize("mode", ["update", "repair"])
def test_existing_pair_of_equal_bodies_rejects_a_third_copy(txt, updater, mode):
    TxtFormatter.export(str(txt), META, [(1, "第1章", BODY), (3, "第3章", BODY)])
    before = txt.read_bytes()
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    fetch = updater.universal_engine.fetch_single_chapter
    fetch.return_value = (2, "第2章", BODY.replace("    ", "\n　"))
    if mode == "repair":
        assert repair(txt, updater) == {"repaired": 0, "remaining": 1}
    else:
        assert not asyncio.run(updater.update_book(txt))
    assert txt.read_bytes() == before
    assert not txt.with_suffix(".epub").exists()
    assert fetch.await_args.kwargs["validator"] is not None
    fetch.return_value = (2, "第2章", "第二天清晨。" + BODY)
    if mode == "repair":
        assert repair(txt, updater) == {"repaired": 1, "remaining": 0}
    else:
        assert asyncio.run(updater.update_book(txt))
    assert "第二天清晨。" in text(txt)


def test_legacy_repetition_never_overwrites_existing_chapters_or_blocks_new_ones(txt, updater, capsys):
    TxtFormatter.export(str(txt), META, [(n, f"第{n}章", BODY) for n in range(1, 11)])
    updater._catalog.return_value = SOURCE, [row(n) for n in range(1, 12)]
    fetch = updater.universal_engine.fetch_single_chapter
    fetch.return_value = (11, "第11章", "从山脚到城门。" + BODY)
    assert asyncio.run(updater.update_book(txt))
    fetch.assert_awaited_once()
    assert fetch.await_args.args[1] == 11
    chapters = parse_document(text(txt))[1]
    assert [c.body.strip() for c in chapters[:10]] == [BODY.strip()] * 10
    assert chapters[10].body.startswith("从山脚到城门。")
    assert "疑似重复" in capsys.readouterr().out


def test_mismatched_short_chapter_repair_does_not_consume_a_new_chapters_allowance(txt, updater):
    TxtFormatter.export(str(txt), META, [(1, "第1章", BODY), (2, "第2章", "只留下雨声。")])
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3), row(4)]
    fetch = updater.universal_engine.fetch_single_chapter

    async def candidates(name, index, heading, *args, **kwargs):
        return index, heading, BODY if index < 4 else "踏上山路。" + BODY

    fetch.side_effect = candidates
    assert not asyncio.run(updater.update_book(txt))
    chapters = parse_document(text(txt))[1]
    assert [c.number for c in chapters] == [1, 2, 3, 4]
    assert chapters[1].body == "只留下雨声。"
    assert chapters[3].body.startswith("踏上山路。")


def test_validator_includes_both_old_and_new_successes(txt, updater):
    write_pair(txt)
    updater._catalog.return_value = SOURCE, [row(n) for n in range(1, 5)]
    fetch = updater.universal_engine.fetch_single_chapter
    fetch.side_effect = lambda name, index, title, *a, **kw: (
        index, title, BODY if index < 4 else "下山。" + BODY)
    assert not asyncio.run(updater.update_book(txt))
    chapters = parse_document(text(txt))[1]
    assert len(chapters) == 3
    assert chapters[0].number == 1 and chapters[-1].number == 4
    assert sum(c.body.strip() == BODY.strip() for c in chapters) == 2


def test_duplicate_from_primary_retries_with_real_engine_and_safe_fallback(txt, updater):
    TxtFormatter.export(str(txt), META, [(1, "第1章", BODY), (2, "第2章", BODY)])
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    engine = updater.universal_engine
    del engine.fetch_single_chapter
    mirror = "https://other.test/3"
    engine.router.search_candidates = AsyncMock(return_value=[mirror])
    response = httpx.Response(200, request=httpx.Request("GET", mirror), text=(
        '<meta property="og:novel:book_name" content="山路">'
        '<meta property="og:novel:author" content="小雨"><h1>第3章</h1>'))
    with patch("core.universal_engine.fetch_complete_chapter", new_callable=AsyncMock) as fetch, \
            patch("core.fallback_router.fetch_complete_chapter", fetch), \
            patch.object(AsyncClient, "get", new=AsyncMock(return_value=response)), \
            patch("core.universal_engine.asyncio.sleep", new_callable=AsyncMock):
        fetch.side_effect = [BODY, BODY, BODY, "冬日来临。" + BODY]
        assert asyncio.run(updater.update_book(txt))
    assert fetch.await_count == 4
    assert fetch.await_args.args[1] == "https://other.test/3"
    assert "冬日来临。" in text(txt)


def test_custom_audit_threshold_applies_to_retained_and_replacement_bodies(txt, updater):
    short = "这里是山脚下的小路。" * 12
    TxtFormatter.export(str(txt), META, [(1, "第1章", short), (3, "第3章", short)])
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    fetch = updater.universal_engine.fetch_single_chapter
    auditor = NovelHealthAuditor(min_char_threshold=80)
    with patch("core.book_health_auditor.IncrementalNovelUpdater", return_value=updater):
        fetch.return_value = (2, "第2章", short)
        assert asyncio.run(auditor.repair_file(txt)) == {"repaired": 0, "remaining": 1}
        fetch.return_value = (2, "第2章", "独立的一章。" + short)
        assert asyncio.run(auditor.repair_file(txt)) == {"repaired": 1, "remaining": 0}


@pytest.mark.parametrize("mode", ["update", "repair"])
@pytest.mark.parametrize("body", ["【暂缺】\n\n原有段落。", BODY + "\n请购买后阅读", BODY + "【暂缺】"])
def test_mixed_failure_record_never_authorizes_unrelated_replacement(txt, updater, mode, body):
    write_pair(txt, body)
    epub = txt.with_suffix(".epub")
    originals = txt.read_bytes(), epub.read_bytes()
    updater._catalog.return_value = SOURCE, [row(1)]
    updater.universal_engine.fetch_single_chapter.return_value = (1, "第1章", "陌生的新章。" * 100)
    if mode == "repair":
        assert repair(txt, updater) == {"repaired": 0, "remaining": 1}
    else:
        assert not asyncio.run(updater.update_book(txt))
    assert originals == (txt.read_bytes(), epub.read_bytes())


@pytest.mark.parametrize("mode", ["update", "repair"])
def test_entire_failed_record_can_be_replaced(txt, updater, mode):
    write_pair(txt, "【暂缺】")
    updater._catalog.return_value = SOURCE, [row(1)]
    updater.universal_engine.fetch_single_chapter.return_value = (1, "第1章", BODY)
    if mode == "repair":
        assert repair(txt, updater) == {"repaired": 1, "remaining": 0}
    else:
        assert asyncio.run(updater.update_book(txt))
    assert BODY.strip() in text(txt)


@pytest.mark.parametrize("extra", ["番外·春行", "附录：书信", "序章—回望", "第十卷 归乡"])
def test_unrecognized_sections_protected_even_with_stale_low_count(txt, updater, extra):
    TxtFormatter.export(str(txt), META, [(1, "第1章", "【暂缺】"), (2, extra, BODY)])
    txt.write_text(text(txt).replace("共 2 章", "共 1 章"), encoding="utf8")
    before = txt.read_bytes()
    with pytest.raises(ValueError, match="未编号"):
        asyncio.run(updater.update_book(txt))
    with pytest.raises(ValueError, match="未编号"):
        repair(txt, updater)
    assert txt.read_bytes() == before
    updater._catalog.assert_not_awaited()


def test_manual_repair_of_gap_still_works_when_header_counts_missing_chapter(txt, updater):
    TxtFormatter.export(str(txt), META, [(1, "第1章", BODY), (3, "第3章", "三。" + BODY)])
    txt.write_text(text(txt).replace("共 2 章", "共 3 章"), encoding="utf8")
    updater._catalog.return_value = SOURCE, [row(1), row(2), row(3)]
    assert repair(txt, updater) == {"repaired": 1, "remaining": 0}
    assert [c.number for c in parse_document(text(txt))[1]] == [1, 2, 3]


def test_epub_unrecognized_tail_is_not_merged_into_one_chapter(txt, updater):
    epub = txt.with_suffix(".epub")
    EpubFormatter.export(str(epub), META, [(1, "第1章", "【暂缺】"), (2, "无人走过的小路", BODY)])
    before = epub.read_bytes()
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(updater.update_book(epub))
    assert epub.read_bytes() == before and not txt.exists()
    updater._catalog.assert_not_awaited()
