"""Do not replace an existing edition with a shifted catalog or a plain-text downgrade."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest

from core.downloader import NovelDownloader
from core.export_guard import check_existing_exports, missing_format_warning
from core.formatters import EpubFormatter, JsonFormatter, TxtFormatter
from core.probe import ChapterMetadata
from core.universal_engine import UniversalNovelExtractor
from core.url_classifier import InputType


META = {"title": "山雨", "author": "小雨"}
URL = "https://books.test/list"
FORMATS = {"txt": TxtFormatter, "epub": EpubFormatter, "json": JsonFormatter}
PROSE = "雨点敲在青石板上，一只花猫从屋檐下探出头来。" * 30


def write_book(root, fmt, titles):
    path = root / f"《山雨》.{fmt}"
    rows = [(i, title, f"这是第 {i} 段。\n{PROSE}") for i, title in enumerate(titles, 1)]
    FORMATS[fmt].export(str(path), META, rows, URL)
    return path


def check(path, incoming):
    check_existing_exports([path], "山雨", "小雨", len(incoming), chapter_titles=incoming)


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("titles", [
    ["第2章", "第3章", "第4章"], ["第1章", "第3章", "第2章"],
    ["第1章", "第2章 另一本书", "第3章", "第4章"],
])
def test_equal_or_larger_size_does_not_guarantee_coverage(tmp_path, fmt, titles):
    path = write_book(tmp_path, fmt, ["第1章", "第2章", "第3章"])
    before = path.read_bytes()
    with pytest.raises(ValueError, match="原顺序"):
        check(path, titles)
    assert path.read_bytes() == before


@pytest.mark.parametrize("fmt", FORMATS)
def test_allow_insertions_and_equivalent_chinese_numerals(tmp_path, fmt):
    path = write_book(tmp_path, fmt, ["序章 春", "第一章 雨声", "第三章 停雨", "番外"])
    check(path, ["序章 春", "第1章  雨声", "第2章 初晴", "第3章 停雨", "第4章", "番外"])


def test_txt_recovers_actual_count_in_stale_legacy_header(tmp_path):
    path = write_book(tmp_path, "txt", ["第1章", "第2章", "第3章"])
    path.write_text(path.read_text(encoding="utf8").replace("共 3 章", "共 1 章"), encoding="utf-8-sig")
    with pytest.raises(ValueError, match="多于"):
        check(path, ["第1章", "第2章"])
    check(path, ["第1章", "第2章", "第3章", "第4章"])


def mutate_epub(path, markup):
    with ZipFile(path) as archive:
        entries = [(info, archive.read(info)) for info in archive.infolist()]
    with ZipFile(path, "w") as archive:
        for info, data in entries:
            if info.filename == "OEBPS/chapter_1.xhtml":
                data = data.replace(b"</body>", markup + b"</body>")
            archive.writestr(info, data)


@pytest.mark.parametrize("markup", [
    b'<aside epub:type="footnote" id="n">Note</aside>',
    b'<p><img src="data:image/png;base64,YQ==" /></p>',
    b'<p><a href="#note">Jump to note</a></p>',
    b'<p><strong>Emphasis</strong></p>',
    b"Notes from the editor",
])
def test_plain_export_never_replaces_rich_epub(tmp_path, markup):
    path = write_book(tmp_path, "epub", ["第1章"])
    mutate_epub(path, markup)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        check(path, ["第1章", "第2章"])
    assert path.read_bytes() == before


def test_unlisted_appendix_is_not_discarded(tmp_path):
    path = write_book(tmp_path, "epub", ["第1章"])
    with ZipFile(path, "a") as archive:
        archive.writestr("OEBPS/notes.xhtml", "<p>Notes</p>")
    with pytest.raises(ValueError):
        check(path, ["第1章", "第2章"])


def test_txt_prose_with_years_and_decimals_is_not_an_extra_chapter(tmp_path):
    path = tmp_path / "《山雨》.txt"
    TxtFormatter.export(str(path), META, [(1, "第1章", "2025 年春天。\n3.14 是近似值。")])
    check(path, ["第1章", "第2章"])


def test_warn_only_for_existing_unselected_formats(tmp_path):
    files = [tmp_path / f"《山雨》.{fmt}" for fmt in FORMATS]
    assert not missing_format_warning(files[:1])
    for path in files:
        path.write_bytes(b"old")
    assert not missing_format_warning(files)
    warning = missing_format_warning(files[:1])
    assert "EPUB" in warning and "JSON" in warning
    assert all(path.read_bytes() == b"old" for path in files)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))

    def reject(req):
        pytest.fail(f"Unexpected HTTP request {req.url}")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reject), **kw))
    app = UniversalNovelExtractor(output_dir=tmp_path)
    app.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))

    async def fetch(name, index, title, url, *args, **kwargs):
        return index, title, PROSE + title

    app.fetch_single_chapter = fetch
    return app


def extract(engine, numbers, formats):
    rows = [(i, f"第{n}章", f"https://books.test/{n}", n) for i, n in enumerate(numbers, 1)]
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), rows))
    return asyncio.run(engine.extract(URL, formats=formats))


def test_shifted_catalog_rejected_before_replacing_any_format(engine, tmp_path):
    paths = extract(engine, [1, 2, 3], ["all"])
    before = {Path(path): Path(path).read_bytes() for path in paths.values()}
    with pytest.raises(ValueError, match="原顺序"):
        extract(engine, [2, 1, 3], ["all"])
    shifted = extract(engine, [2, 3, 4], ["all"])
    assert all("未完整" in path for path in shifted.values())
    assert all(path.read_bytes() == data for path, data in before.items())
    assert not list(tmp_path.glob("*.bak"))
    assert engine.source_cache.get("山雨")["last_chapter_title"] == "第3章"


def test_unselected_epub_remains_untouched_with_warning(engine, tmp_path, capsys):
    epub = write_book(tmp_path, "epub", ["第1章"])
    original = epub.read_bytes()
    paths = extract(engine, [1, 2], ["txt"])
    assert set(paths) == {"txt"}
    assert epub.read_bytes() == original
    assert "未选择的同名 EPUB" in capsys.readouterr().out


def test_legacy_downloader_checks_real_chapter_coverage(tmp_path, engine):
    path = write_book(tmp_path, "txt", ["第1章", "第2章"])
    original = path.read_bytes()
    downloader = NovelDownloader(output_dir=str(tmp_path))
    downloader.probe.metadata = META.copy()
    downloader.probe.probe_catalog = AsyncMock(return_value=[
        ChapterMetadata(i, f"第{n}章", f"https://books.test/{n}", n)
        for i, n in enumerate((2, 1), 1)
    ])

    async def fetch(client, name, row, semaphore, **kwargs):
        return row.index, row.title, PROSE + row.title, "主节点"

    downloader.fetch_single_chapter = fetch
    with pytest.raises(ValueError, match="原顺序"):
        asyncio.run(downloader.download_novel("山雨", URL))
    assert path.read_bytes() == original
