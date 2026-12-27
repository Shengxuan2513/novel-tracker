"""A text-only replacement must not silently drop linked notes or attachments."""
import asyncio
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from ebooklib import epub
import httpx
import pytest

from core.book_document import parse_document, read_book
from core.book_health_auditor import NovelHealthAuditor
from core.export_guard import export_metadata
from core.formatters import EpubFormatter, TxtFormatter
from core.incremental_updater import IncrementalNovelUpdater


META = {"title": "山路", "author": "小雨"}
BODY = "溪水沿着山间小径流过，夏日午后偶尔听见几声鸟鸣。" * 25
ROWS = [(1, "第1章", BODY), (2, "第2章", "【暂缺】")]
SOURCE = "https://offline.test/catalog"


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))

    def reject(request):
        pytest.fail(f"Unexpected request to {request.url}")

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(reject), **kw))
    return tmp_path / "《山路》.epub"


def add_resource(path, *, markup="", resource="", declare=False, nonlinear=False):
    with ZipFile(path) as archive:
        contents = [(info, archive.read(info)) for info in archive.infolist()]
    with ZipFile(path, "w") as archive:
        for info, data in contents:
            if info.filename == "OEBPS/chapter_1.xhtml":
                data = data.replace(b"</body>", markup.encode() + b"</body>")
            if info.filename == "OEBPS/content.opf" and declare:
                item = f'<item id="notes" href="{resource}" media-type="application/xhtml+xml"/>'
                data = data.replace(b"</manifest>", item.encode() + b"</manifest>")
                if nonlinear:
                    data = data.replace(b"</spine>", b'<itemref idref="notes" linear="no"/></spine>')
            archive.writestr(info, data)
        if resource:
            archive.writestr("OEBPS/" + resource, '<html xmlns="http://www.w3.org/1999/xhtml">'
                             '<body><p id="map">山谷北面的大树是老松树。</p></body></html>')


@pytest.mark.parametrize("change", [
    dict(markup='<p><a href="notes.xhtml#map">[1]</a></p>', resource="notes.xhtml", declare=True),
    dict(resource="notes.xhtml", declare=True),
    dict(resource="notes.xhtml", declare=True, nonlinear=True),
    dict(resource="notes.xhtml"),
    dict(resource="notes.txt"),
    dict(markup='<p><a href="#map">注释</a></p><p id="map">山谷北面的松树。</p>'),
    dict(markup='<p role="doc-footnote">山谷北面的松树。</p>'),
    dict(markup='<p epub:type="note footnote">山谷北面的松树。</p>'),
    dict(markup='<p style="background-image:url(data:image/png;base64,ABC)">图例</p>'),
])
@pytest.mark.parametrize("use_txt", [False, True])
def test_rich_edition_and_its_backup_survive_all_rewrite_paths(book, change, use_txt):
    EpubFormatter.export(str(book), META, ROWS, SOURCE)
    add_resource(book, **change)
    txt = book.with_suffix(".txt")
    if use_txt:
        TxtFormatter.export(str(txt), META, ROWS, SOURCE)
    backup = book.with_suffix(".epub.bak")
    backup.write_bytes(b"earlier backup")
    before = {path: path.read_bytes() for path in (book, txt, backup) if path.exists()}
    source = txt if use_txt else book
    with patch.object(IncrementalNovelUpdater, "_catalog", new_callable=AsyncMock) as catalog:
        with pytest.raises(ValueError, match="纯文本"):
            asyncio.run(NovelHealthAuditor().repair_file(source, SOURCE))
        with pytest.raises(ValueError, match="纯文本"):
            asyncio.run(IncrementalNovelUpdater().update_book(source, SOURCE))
        catalog.assert_not_awaited()
    with pytest.raises(ValueError, match="纯文本"):
        export_metadata(book)
    assert before == {path: path.read_bytes() for path in (book, txt, backup) if path.exists()}
    assert not txt.with_suffix(".txt.bak").exists()


def third_party_book(path, front=''):
    book = epub.EpubBook()
    book.set_identifier("independent-test-edition")
    book.set_title(META["title"])
    book.add_author(META["author"])
    book.set_language("zh")
    content = epub.EpubHtml(title="", file_name="Text/part.xhtml", lang="zh")
    content.content = (f'<section>{front}<h2 class="heading">第1章</h2><p>{BODY}</p>'
                       '<h2>第2章</h2><p>【暂缺】</p></section>')
    book.add_item(content)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.add_item(epub.EpubItem(uid="custom", file_name="Styles/main.css",
                                media_type="text/css", content=b"p { text-indent: 2em }"))
    book.spine = ["nav", content]
    book.toc = [content]
    epub.write_epub(str(path), book)


@pytest.mark.parametrize("mode", ["repair", "update"])
def test_third_party_plain_epub_keeps_manual_update_support(book, mode):
    third_party_book(book)
    with ZipFile(book) as archive:
        assert "OEBPS/content.opf" not in archive.namelist()
    original = book.read_bytes()
    with pytest.raises(ValueError, match="专用导出"):
        export_metadata(book)
    catalog = [(i, f"第{i}章", f"https://offline.test/{i}", i) for i in (1, 2)]
    updater = IncrementalNovelUpdater()
    updater._catalog = AsyncMock(return_value=(SOURCE, catalog))
    replacement = "到了第二天。" + BODY
    updater.universal_engine.fetch_single_chapter = AsyncMock(return_value=(2, "第2章", replacement))
    with patch("core.book_health_auditor.IncrementalNovelUpdater", return_value=updater):
        if mode == "repair":
            assert asyncio.run(NovelHealthAuditor().repair_file(book)) == {"repaired": 1, "remaining": 0}
        else:
            assert asyncio.run(updater.update_book(book))
    updater.universal_engine.fetch_single_chapter.assert_awaited_once()
    assert book.with_suffix(".epub.bak").read_bytes() == original
    for path in (book, book.with_suffix(".txt")):
        title, author, text = read_book(path)
        assert (title, author) == (META["title"], META["author"])
        assert [chapter.body.strip() for chapter in parse_document(text)[1]] == [BODY, replacement]


@pytest.mark.parametrize("front", [
    "<p>这是独立保留的前言。</p>",
    "<nav><span>章节引导</span></nav><p>这一段是作者的序言。</p>",
    '<p><a href="#map">批注</a></p><p id="map">山谷北面。</p>',
])
def test_preface_or_notes_in_a_non_nav_document_must_not_be_skipped(book, front):
    third_party_book(book, front)
    original = book.read_bytes()
    text = read_book(book)[2]
    assert any(label in text for label in ("前言", "序言", "批注"))
    updater = IncrementalNovelUpdater()
    updater._catalog = AsyncMock()
    with pytest.raises(ValueError, match="前言|纯文本"):
        asyncio.run(updater.update_book(book))
    updater._catalog.assert_not_awaited()
    assert book.read_bytes() == original


def test_preface_sharing_a_navigation_document_is_protected(book):
    third_party_book(book)
    with ZipFile(book) as archive:
        contents = [(info, archive.read(info)) for info in archive.infolist()]
    with ZipFile(book, "w") as archive:
        for info, data in contents:
            if info.filename.endswith("/nav.xhtml"):
                data = data.replace(b"</body>", b"<p>Reader's notes</p></body>")
            archive.writestr(info, data)
    original = book.read_bytes()
    with pytest.raises(ValueError, match="纯文本"):
        asyncio.run(NovelHealthAuditor().repair_file(book))
    assert book.read_bytes() == original
