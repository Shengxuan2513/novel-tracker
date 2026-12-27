"""The CLI must never enable writes implicitly or repeat an entire download."""
import asyncio
import os
import sys
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

import cli
from core.book_document import parse_document, read_book
from core.formatters import EpubFormatter, TxtFormatter
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.incremental_updater import IncrementalNovelUpdater
from core.source_cache import SourceCache
from core.tracker import NovelTracker
from core.universal_engine import UniversalNovelExtractor
from sources.base import NovelSearchResult


BOOK = "山路"
AUTHOR = "小雨"
URL = "https://library.test/list"
META = {"title": BOOK, "author": AUTHOR}
BODY = "春雨过后，群山显出青翠的颜色。山路上有两三个赶集的人。" * 22


def row(number):
    return number, f"第{number}章", f"https://library.test/{number}", number


def search_hit(author=AUTHOR, number=2):
    return NovelSearchResult(BOOK, author, row(number)[1], number, row(number)[2],
                             URL, "", "测试来源", "library.test")


def write_book(path, meta=META):
    formatter = TxtFormatter if path.suffix == ".txt" else EpubFormatter
    formatter.export(str(path), meta, [(1, "第1章", BODY)], URL)
    return path.read_bytes()


def chapter_numbers(path):
    return [ch.number for ch in parse_document(read_book(path)[2])[1]]


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    folder = tmp_path / "downloads"
    folder.mkdir()
    path = folder / f"《{BOOK}》.txt"
    tracker = NovelTracker()
    tracker.add_book(BOOK, AUTHOR, "第1章", 1, catalog_url=URL)

    def no_network(request):
        pytest.fail(f"Unexpected request: {request.url}")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(no_network), **kw))
    hit = search_hit()
    search = AsyncMock(return_value=(hit, [hit]))
    notifier = Mock()
    monkeypatch.setattr(cli, "SourceManager", lambda: SimpleNamespace(search_novel=search))
    monkeypatch.setattr(cli, "Notifier", lambda: notifier)
    rows = [row(1), row(2)]
    discover = AsyncMock(return_value=(META, rows))
    select = AsyncMock(return_value=(META, rows, URL))
    fetch = AsyncMock(return_value=(2, "第2章", BODY))
    monkeypatch.setattr(HeuristicCatalogExtractor, "discover_catalog", discover)
    monkeypatch.setattr(UniversalNovelExtractor, "select_catalog", select)
    monkeypatch.setattr(UniversalNovelExtractor, "fetch_single_chapter", fetch)
    return SimpleNamespace(txt=path, epub=path.with_suffix(".epub"), folder=folder, tracker=tracker,
                           search=search, notify=notifier.notify_update, discover=discover, select=select,
                           fetch=fetch)


def check(**kwargs):
    return asyncio.run(cli.cmd_check(auto_update=True, **kwargs))


def test_default_check_only_notifies(case, monkeypatch):
    before = write_book(case.txt)
    monkeypatch.setattr(sys, "argv", ["cli.py", "check"])
    cli.main()
    case.search.assert_awaited_once_with(BOOK)
    case.notify.assert_called_once()
    case.discover.assert_not_awaited()
    case.fetch.assert_not_awaited()
    assert case.txt.read_bytes() == before and not case.epub.exists()


def test_auto_without_dedicated_file_only_notifies(case):
    for name in ("山路.txt", "《山路》（未完整）.txt", "《山路》（第1-1章）.txt"):
        write_book(case.folder / name)
    nested = case.folder / "nested" / case.txt.name
    write_book(nested)
    assert check() == 0
    case.search.assert_awaited_once_with(BOOK)
    case.notify.assert_called_once()
    case.discover.assert_not_awaited()
    assert not case.txt.exists() and not case.epub.exists()
    assert chapter_numbers(nested) == [1]


@pytest.mark.parametrize("editions", ["txt", "epub", "both"])
def test_one_catalog_and_one_body_per_book_no_repeat(case, editions):
    originals = {}
    if editions != "epub":
        originals[case.txt] = write_book(case.txt)
    if editions != "txt":
        originals[case.epub] = write_book(case.epub)
    assert check() == 0
    case.discover.assert_awaited_once_with(URL)
    for p, original in originals.items():
        assert p.with_suffix(p.suffix + ".bak").read_bytes() == original
    after = {p: p.read_bytes() for p in (case.txt, case.epub)}
    assert check() == 0
    for p in after:
        assert p.read_bytes() == after[p]
        assert chapter_numbers(p) == [1, 2]
    assert case.discover.await_count == 2
    case.fetch.assert_awaited_once()
    assert case.fetch.await_args.args[1] == 2
    assert case.fetch.await_args.kwargs["book_author"] == AUTHOR
    case.select.assert_not_awaited()
    case.search.assert_not_awaited()
    case.notify.assert_called_once()


@pytest.mark.parametrize("missing", [2, 3])
def test_retry_gaps_and_tail_even_after_notification(case, missing):
    write_book(case.txt)
    case.discover.return_value = (META, [row(1), row(2), row(3)])

    async def partial(name, index, title, *args, **kwargs):
        return index, title, "" if index == missing else f"新章{index}。{BODY}"

    case.fetch.side_effect = partial
    assert check() == 2
    assert case.tracker.get_book(BOOK)["last_known_chapter_num"] == 3
    assert chapter_numbers(case.txt) == [1, 5 - missing]
    case.fetch.reset_mock()
    case.fetch.side_effect = None
    case.fetch.return_value = (missing, row(missing)[1], BODY)
    assert check() == 0
    case.fetch.assert_awaited_once()
    assert case.fetch.await_args.args[1] == missing
    assert chapter_numbers(case.txt) == chapter_numbers(case.epub) == [1, 2, 3]
    case.notify.assert_called_once()


def test_failed_fetch_retains_original_and_retries(case):
    before = write_book(case.txt)
    case.fetch.return_value = (2, "第2章", "")
    assert check() == 2
    assert case.txt.read_bytes() == before and not case.epub.exists()
    case.fetch.return_value = (2, "第2章", BODY)
    assert check() == 0
    assert chapter_numbers(case.txt) == [1, 2]
    case.notify.assert_called_once()


@pytest.mark.parametrize("change", ["missing_author", "other_author", "missing_title", "other_title",
                                     "unknown_shelf", "ambiguous_file", "ambiguous_shelf", "hardlink"])
def test_invalid_local_identity_never_requests_or_writes(case, change, tmp_path):
    meta = dict(META)
    if change == "missing_author":
        meta["author"] = "未知"
    if change == "other_author":
        meta["author"] = "别人"
    if change == "other_title":
        meta["title"] = "别的书"
    write_book(case.txt, meta)
    if change == "missing_title":
        case.txt.write_text("作者：小雨\n第1章\n" + BODY, encoding="utf-8")
    if change == "unknown_shelf":
        case.tracker.remove_book(BOOK)
        case.tracker.add_book(BOOK, "未知")
    if change == "ambiguous_shelf":
        case.tracker.add_book("《山路》", AUTHOR)
    if change == "ambiguous_file":
        write_book(case.folder / "《山 路》.txt")
    if change == "hardlink":
        os.link(case.txt, tmp_path / "外部.txt")
    before = case.txt.read_bytes()
    assert check() == 2
    assert case.txt.read_bytes() == before and not case.epub.exists()
    case.discover.assert_not_awaited()
    case.select.assert_not_awaited()
    case.fetch.assert_not_awaited()
    case.notify.assert_not_called()


@pytest.mark.parametrize("problem", ["author", "title", "unknown", "gap", "stale", "duplicate"])
def test_reject_unverified_or_regressing_catalog(case, problem):
    before = write_book(case.txt)
    if problem == "stale":
        case.tracker.check_and_update(BOOK, "第3章", 3)
    elif problem == "duplicate":
        case.discover.return_value = (META, [row(1), row(2), row(2)])
    elif problem == "gap":
        case.discover.return_value = (META, [row(2), row(3)])
    else:
        meta = {"title": "别的书" if problem == "title" else BOOK,
                "author": {"author": "别人", "unknown": "未知"}.get(problem, AUTHOR)}
        case.discover.return_value = (meta, [row(1), row(2)])
    assert check() == 2
    assert case.txt.read_bytes() == before and not case.epub.exists()
    case.fetch.assert_not_awaited()
    case.notify.assert_not_called()


@pytest.mark.parametrize("change", ["refollow", "unfollow", "edited"])
def test_mid_download_changes_cancel_publication(case, change):
    original = write_book(case.txt)

    async def concurrent(*args, **kwargs):
        if change == "edited":
            case.txt.write_bytes(original + b"\n\n")
        else:
            tracker = NovelTracker()
            tracker.remove_book(BOOK)
            if change == "refollow":
                tracker.add_book(BOOK, AUTHOR)
        return 2, "第2章", BODY

    case.fetch.side_effect = concurrent
    assert check() == 2
    assert case.txt.read_bytes() == original + (b"\n\n" if change == "edited" else b"")
    assert not case.epub.exists()
    case.notify.assert_not_called()


@pytest.mark.parametrize("use_cache", [False, True])
def test_resolve_once_and_reuse_catalog(case, use_cache):
    write_book(case.txt)
    case.tracker.remove_book(BOOK)
    case.tracker.add_book(BOOK, AUTHOR)
    if use_cache:
        SourceCache().set(BOOK, URL, 2, author=AUTHOR)
    assert check() == 0
    assert case.tracker.get_book(BOOK)["catalog_url"] == URL
    assert check() == 0
    assert case.select.await_count == (0 if use_cache else 1)
    assert case.discover.await_count == (2 if use_cache else 1)
    case.fetch.assert_awaited_once()


def test_cli_custom_library_is_exclusive_and_one_failure_does_not_block_next(case, monkeypatch, tmp_path):
    other = tmp_path / "my-books"
    untouched = write_book(case.txt)
    write_book(other / case.txt.name)
    case.tracker.add_book("山谷", AUTHOR, "第1章", 1, catalog_url=URL)
    healthy = other / "《山谷》.txt"
    meta = dict(META, title="山谷")
    write_book(healthy, meta)
    case.discover.side_effect = [TimeoutError("模拟超时"), (meta, [row(1), row(2)])]
    monkeypatch.setattr(sys, "argv", ["cli.py", "check", "--auto-update", "--library-dir", str(other)])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert case.txt.read_bytes() == untouched and not case.epub.exists()
    assert chapter_numbers(healthy) == [1, 2]
    assert chapter_numbers(other / case.txt.name) == [1]
    case.notify.assert_called_once()


@pytest.mark.parametrize("args", [["check", "--library-dir", "."], ["check", "--auto"],
                                  ["monitor", "--auto-update", "--library-dir", "not-a-directory"]])
def test_no_implicit_opt_in(case, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["cli.py", *args])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    case.search.assert_not_awaited()
    case.discover.assert_not_awaited()


def test_monitor_retries_after_partial_failure(case, monkeypatch):
    check_cmd = AsyncMock(side_effect=[2, 0])
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr(cli, "cmd_check", check_cmd)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["cli.py", "monitor", "-i", "7", "--auto-update",
                                     "--library-dir", str(case.folder)])
    cli.main()
    assert check_cmd.await_count == 2
    check_cmd.assert_awaited_with(auto_update=True, library_dir=str(case.folder))
    sleep.assert_awaited_with(420)


def test_follow_author_selects_matching_result_and_never_copies_wrong_progress(case, monkeypatch):
    case.tracker.remove_book(BOOK)
    case.tracker.add_book(BOOK, "未知")
    wrong = search_hit("别人", 20)
    case.search.return_value = (wrong, [wrong, search_hit()])
    monkeypatch.setattr(sys, "argv", ["cli.py", "follow", BOOK, "--author", AUTHOR])
    cli.main()
    assert case.tracker.get_book(BOOK)["author"] == AUTHOR
    assert case.tracker.get_book(BOOK)["last_known_chapter_num"] == 2
    case.search.return_value = (wrong, [wrong])
    cli.main()
    assert case.tracker.get_book(BOOK)["last_known_chapter_num"] == 2


@pytest.mark.parametrize("edition", ["txt", "epub", "pair"])
def test_manual_edition_or_unverified_sibling_is_preserved(case, edition):
    if edition == "txt":
        case.txt.write_text("《山路》\n作者：小雨\n第1章\n" + BODY, encoding="utf-8")
    elif edition == "epub":
        write_book(case.epub)
        with zipfile.ZipFile(case.epub, "a") as archive:
            archive.writestr("OEBPS/notes.txt", "读者笔记".encode("utf-8"))
    else:
        write_book(case.txt)
        write_book(case.epub, dict(META, author="未知"))
    originals = {p: p.read_bytes() for p in (case.txt, case.epub) if p.exists()}
    assert check() == 2
    assert originals == {p: p.read_bytes() for p in (case.txt, case.epub) if p.exists()}
    case.discover.assert_not_awaited()
    case.notify.assert_not_called()


def test_damaged_export_count_does_not_disappear_in_automatic_refresh(case):
    write_book(case.txt)
    text = case.txt.read_text(encoding="utf-8")
    case.txt.write_text(text.replace("共 1 章", "共 3 章"), encoding="utf-8")
    before = case.txt.read_bytes()
    assert check() == 2
    assert case.txt.read_bytes() == before
    case.discover.assert_not_awaited()
    case.fetch.assert_not_awaited()


def test_legacy_underreported_count_can_be_refreshed(case):
    TxtFormatter.export(str(case.txt), META, [(1, "第1章", BODY), (2, "第2章", "二。" + BODY)])
    text = case.txt.read_text(encoding="utf-8")
    case.txt.write_text(text.replace("共 2 章", "共 1 章"), encoding="utf-8")
    case.discover.return_value = (META, [row(1), row(2), row(3)])
    case.fetch.return_value = (3, "第3章", "三。" + BODY)
    assert check() == 0
    assert "共 3 章" in case.txt.read_text(encoding="utf-8")


def test_alternate_library_does_not_create_default_downloads(case, tmp_path):
    case.folder.rmdir()
    chosen = tmp_path / "only-here"
    path = chosen / case.txt.name
    write_book(path)
    assert check(library_dir=chosen) == 0
    assert chapter_numbers(path) == [1, 2]
    assert not case.folder.exists()


@pytest.mark.parametrize("formats", ["txt", "epub", "both"])
@pytest.mark.parametrize("extra", ["序章·春行", "番外·春行", "未编号的独立章节"])
def test_extra_chapter_cannot_merge_into_preface_or_previous_body(case, formats, extra):
    rows = [(1, "第1章", "【暂缺】"), (2, extra, BODY)]
    if extra.startswith("序章"):
        rows.reverse()
    if formats != "epub":
        TxtFormatter.export(str(case.txt), META, rows, URL)
    if formats != "txt":
        EpubFormatter.export(str(case.epub), META, rows, URL)
    originals = {p: p.read_bytes() for p in (case.txt, case.epub) if p.exists()}
    assert check() == 2
    assert originals == {p: p.read_bytes() for p in (case.txt, case.epub) if p.exists()}
    case.discover.assert_not_awaited()
    case.fetch.assert_not_awaited()


def test_failure_marker_in_prose_is_not_an_automatic_replacement(case):
    quoted = BODY + "她在原稿上写下“【暂缺】”，合上笔记。"
    TxtFormatter.export(str(case.txt), META, [(1, "第1章", quoted)], URL)
    assert check() == 0
    case.fetch.assert_awaited_once()
    assert case.fetch.await_args.args[1] == 2
    for path in (case.txt, case.epub):
        assert quoted in read_book(path)[2]


def test_legacy_epub_update_without_txt_header_explains_safe_recovery(case, tmp_path, capsys):
    original_epub = write_book(case.epub)
    # Earlier EPUB updates could write their plain-text spine without metadata.
    case.txt.write_text("第1章\n\n" + BODY + "\n", encoding="utf8")
    original_txt = case.txt.read_bytes()
    assert check() == 2
    message = capsys.readouterr().out
    assert "无新章时手动续更不会补写文件头" in message
    assert "书库外备份" in message and "保留同名 EPUB" in message
    case.discover.assert_not_awaited()
    case.notify.assert_not_called()
    case.discover.return_value = (META, [row(1)])
    assert asyncio.run(IncrementalNovelUpdater().update_book(case.epub, URL))
    assert check() == 2
    assert case.txt.read_bytes() == original_txt and case.epub.read_bytes() == original_epub

    saved = tmp_path / "原始副本.txt"
    case.txt.rename(saved)
    case.discover.return_value = (META, [row(1), row(2)])
    assert check() == 0
    assert saved.read_bytes() == original_txt
    assert case.txt.read_text(encoding="utf8").startswith("《山路》\n作者：小雨\n【正文导出版】共 2 章")
    assert chapter_numbers(case.txt) == chapter_numbers(case.epub) == [1, 2]
