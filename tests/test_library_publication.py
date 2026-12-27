"""Only committed files should be visible, with consistent OPDS metadata and bytes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import stat
import threading
from types import SimpleNamespace
from unittest.mock import patch
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

from aiohttp.test_utils import TestClient, TestServer
import pytest

from core.formatters import EpubFormatter
from core.legado_bridge import LegadoBridge
from core.library_files import is_library_file, iter_library_files
from core.safe_publish import publish_outputs
from core.versioned_download import file_version, snapshot_file
from core.web_server import WebApp


NS = {"a": "http://www.w3.org/2005/Atom", "d": "DAV:"}


def entries(root, host="http://localhost"):
    xml = LegadoBridge(downloads_dir=str(root)).generate_opds_feed(host)
    return ET.fromstring(xml).findall("a:entry", NS)


def test_publishable_files_only(tmp_path):
    for name in ["example.TXT", "example.epub", "example.json", "other.tmp", "old.txt.bak",
                 ".novel-stage-x.txt", ".secret.epub", ".hidden.json"]:
        (tmp_path / name).touch()
    (tmp_path / "folder.txt").mkdir()
    assert {p.name for p in iter_library_files(tmp_path)} == {"example.TXT", "example.epub", "example.json"}
    assert set(iter_library_files(tmp_path)) == {p for p in tmp_path.iterdir() if is_library_file(p)}
    assert not is_library_file(tmp_path / "missing.epub")
    assert not list(iter_library_files(tmp_path / "missing"))


@pytest.mark.parametrize("mode,flags", [
    (stat.S_IFLNK, 0), (stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT),
    (stat.S_IFREG, stat.FILE_ATTRIBUTE_HIDDEN),
])
def test_hidden_files_and_links_are_not_published(tmp_path, mode, flags):
    # Tests also run on Windows hosts without the privilege to create symlinks.
    info = SimpleNamespace(st_mode=mode, st_file_attributes=flags)
    with patch.object(Path, "lstat", return_value=info):
        assert not is_library_file(tmp_path / "fake.txt")


def test_opds_reads_only_package_metadata_once_per_version(tmp_path, monkeypatch):
    path = tmp_path / "《纸船》.epub"
    chapters = [(n, f"第{n}章", "合成正文内容。" * 100) for n in range(1, 201)]
    EpubFormatter.export(str(path), {"title": "纸船", "author": "甲 & 乙"}, chapters)
    opened = []
    original = zipfile.ZipFile.open

    def record(archive, name, *args, **kwargs):
        opened.append(name)
        return original(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", record)
    first = entries(tmp_path)[0]
    assert first.findtext("a:author/a:name", namespaces=NS) == "甲 & 乙"
    assert opened == ["META-INF/container.xml", "OEBPS/content.opf"]
    opened.clear()
    again = entries(tmp_path, "http://reader.test:8123")[0]
    assert again.find("a:link", NS).get("href").startswith("http://reader.test:8123/")
    assert not opened
    stamp = path.stat().st_mtime_ns
    os.utime(path, ns=(stamp, stamp + 1_000_000_000))
    changed = entries(tmp_path)[0]
    assert changed.find("a:link", NS).get("href") != first.find("a:link", NS).get("href")
    assert opened == ["META-INF/container.xml", "OEBPS/content.opf"]


def test_opds_resolves_nondefault_package_location_and_keeps_bad_book_isolated(tmp_path):
    with zipfile.ZipFile(tmp_path / "A.epub", "w") as book:
        book.writestr("META-INF/container.xml",
                      '<container><rootfiles><rootfile full-path="custom/meta.opf"/></rootfiles></container>')
        book.writestr("custom/meta.opf", '<package xmlns:dc="http://purl.org/dc/elements/1.1/">'
                      '<metadata><dc:creator>作者甲</dc:creator></metadata></package>')
    (tmp_path / "B.epub").write_bytes(b"invalid epub")
    with zipfile.ZipFile(tmp_path / "C.epub", "w") as book:
        book.writestr("META-INF/container.xml", '<?xml version="1.0" encoding="bad-encoding"?><container/>')
    (tmp_path / "folder.txt").mkdir()
    records = entries(tmp_path)
    assert [b.findtext("a:author/a:name", namespaces=NS) for b in records] == ["作者甲", "未知", "未知"]


def test_opds_does_not_infer_author_from_story_or_claim_completeness(tmp_path):
    path = tmp_path / "《纸船》（未完整）.txt"
    path.write_text("第一章 开端\n作者回到了故乡。\n", encoding="utf-8")
    first = entries(tmp_path)[0]
    assert first.findtext("a:author/a:name", namespaces=NS) == "未知"
    assert "未完整" in first.findtext("a:summary", namespaces=NS)
    path.write_text("作者：\x01甲 <&> 乙\n第一章 开端\n正文", encoding="utf-8-sig")
    second = entries(tmp_path)[0]
    assert second.findtext("a:author/a:name", namespaces=NS) == "甲 <&> 乙"


def test_change_during_scan_skips_one_file_and_recovers(tmp_path, monkeypatch):
    changed = tmp_path / "A.txt"
    changed.write_text("作者：甲", encoding="utf-8")
    (tmp_path / "B.txt").write_text("作者：乙", encoding="utf-8")
    original = Path.open

    def opened(path, *args, **kwargs):
        if path == changed:
            monkeypatch.setattr(Path, "open", original)
            path.write_text("作者：新的作者", encoding="utf-8")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", opened)
    assert [b.findtext("a:title", namespaces=NS) for b in entries(tmp_path)] == ["B"]
    assert entries(tmp_path)[0].findtext("a:author/a:name", namespaces=NS) == "新的作者"


def test_snapshot_recovers_truncation_and_serializes_same_version(tmp_path):
    source = tmp_path / "book.txt"
    source.write_bytes(b"book text" * 200)
    version = file_version(source.stat())
    original = snapshot_file(source, version)
    original.write_bytes(b"")
    with patch("core.versioned_download.shutil.copyfileobj", wraps=shutil.copyfileobj) as copy:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: snapshot_file(source, version), range(16)))
        copy.assert_called_once()
    assert set(results) == {original}
    assert original.read_bytes() == source.read_bytes()


def test_generated_lock_and_snapshot_can_be_longer_than_windows_book_path(tmp_path):
    # The book fits under MAX_PATH, but generated names include a full digest.
    root = tmp_path.resolve()
    directory = root / ("d" * max(1, 202 - len(str(root))))
    directory.mkdir()
    path = directory / "book.txt"
    with publish_outputs([path]) as staged:
        Path(staged[str(path)]).write_bytes(b"edition")
    version = file_version(path.stat())
    snapshot = snapshot_file(path, version)
    assert snapshot.read_bytes() == path.read_bytes() == b"edition"
    assert snapshot_file(path, version) == snapshot


def test_publication_boundary_across_live_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))
    root = tmp_path / "library"
    app = WebApp(output_dir=str(root))
    (root / "主书.txt").write_text("作者：甲", encoding="utf-8")
    (root / "folder.epub").mkdir()
    (root / "index.json").write_text("{}", encoding="utf-8")
    (root / ".private.txt").write_text("草稿", encoding="utf-8")

    loop_thread = threading.get_ident()
    original = LegadoBridge.generate_opds_feed
    calls = []

    def feed(bridge, host):
        calls.append(threading.get_ident())
        return original(bridge, host)

    monkeypatch.setattr(LegadoBridge, "generate_opds_feed", feed)

    async def run():
        async with TestClient(TestServer(app.create_app())) as client:
            final = root / "新书.txt"
            with publish_outputs([final]) as staged:
                temporary = Path(staged[str(final.resolve())])
                temporary.write_text("预备稿", encoding="utf-8")
                files = await (await client.get("/api/files")).json()
                assert {item["name"] for item in files["files"]} == {"主书.txt", "index.json"}
                opds = ET.fromstring(await (await client.get("/opds")).text())
                assert [item.text for item in opds.findall("a:entry/a:title", NS)] == ["主书"]
                for path in ("/webdav", "/webdav/"):
                    for depth, count in (("0", 1), ("1", 2)):
                        response = await client.request("PROPFIND", path, headers={"Depth": depth})
                        assert response.status == 207
                        tree = ET.fromstring(await response.text())
                        assert len(tree.findall("d:response", NS)) == count
                        if depth == "1":
                            href = tree.findall("d:response/d:href", NS)[1].text
                            assert urllib.parse.unquote(href).endswith("/主书.txt")
                            assert await (await client.get(href)).text() == "作者：甲"
                for path in (temporary, root / ".private.txt"):
                    version = file_version(path.stat())
                    for prefix in ("/api/download/", "/downloads/", f"/api/download/version/{version}/"):
                        response = await client.get(prefix + path.name)
                        assert response.status == 404
                        await response.read()
            assert await (await client.get("/api/download/新书.txt")).text() == "预备稿"

    asyncio.run(run())
    assert calls and loop_thread not in calls


def test_webdav_ranges_never_mix_equal_size_editions(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))
    app = WebApp(output_dir=str(tmp_path))
    path = tmp_path / "山路 50% & 海.txt"
    old, new = "旧版流云".encode(), "新版暮雨".encode()
    path.write_bytes(old)
    initial = path.stat().st_mtime_ns

    async def href(client):
        response = await client.request("PROPFIND", "/webdav", headers={"Depth": "1"})
        assert response.status == 207
        tree = ET.fromstring(await response.read())
        return tree.findall("d:response/d:href", NS)[1].text

    async def run():
        async with TestClient(TestServer(app.create_app())) as client:
            original = await href(client)
            first = await client.get(original, headers={"Range": "bytes=0-5"})
            assert first.status == 206
            assert await first.read() == old[:6]
            path.write_bytes(new)
            os.utime(path, ns=(initial, initial + 2_000_000_000))
            stale = await client.get(original, headers={"Range": "bytes=6-"})
            assert stale.status == 410
            await stale.read()
            latest = await href(client)
            assert latest == stale.headers["X-NovelTracker-Latest-URL"] != original
            tail = await client.get(latest, headers={"Range": "bytes=6-"})
            assert tail.status == 206
            assert await tail.read() == new[6:]
            legacy = await client.get("/api/download/" + urllib.parse.quote(path.name))
            assert await legacy.read() == new

    asyncio.run(run())


def test_opds_reports_incomplete_epub_after_partial_update_and_clears_on_repair(tmp_path):
    path = tmp_path / "《重读《春秋》》.epub"
    meta = {"title": "重读《春秋》", "author": "甲"}
    chapters = [(1, "第1章", "原文" * 300), (2, "第2章", "【暂缺】")]
    EpubFormatter.export(str(path), dict(meta, complete=False), chapters)
    partial = entries(tmp_path)[0]
    assert "未完整" in partial.findtext("a:summary", namespaces=NS)
    assert partial.findtext("a:title", namespaces=NS) == meta["title"]
    assert partial.findtext("a:author/a:name", namespaces=NS) == "甲"
    chapters[1] = 2, "第2章", "修复正文" * 150
    EpubFormatter.export(str(path), dict(meta, complete=True), chapters)
    assert "未完整" not in entries(tmp_path)[0].findtext("a:summary", namespaces=NS)


def test_epub_range_has_sequential_navigation_and_one_identifier(tmp_path):
    path = tmp_path / "range.epub"
    rows = [(n, f"第{n}章", "一段正文") for n in (101, 102, 103)]
    EpubFormatter.export(str(path), {"title": "晴日"}, rows)
    with zipfile.ZipFile(path) as archive:
        package = ET.fromstring(archive.read("OEBPS/content.opf"))
        navigation = ET.fromstring(archive.read("OEBPS/toc.ncx"))
        uid = navigation.find(".//{*}meta[@name='dtb:uid']").get("content")
        assert uid == package.findtext(".//{*}identifier")
        points = navigation.findall(".//{*}navPoint")
        assert [p.get("playOrder") for p in points] == ["1", "2", "3"]
        for point, (number, title, _) in zip(points, rows):
            target = point.find("{*}content").get("src")
            assert target == f"chapter_{number}.xhtml"
            assert ET.fromstring(archive.read("OEBPS/" + target)).findtext(".//{*}h1") == title
