"""Reject accidental replacement of another book, a richer edition or missing chapters."""
import json
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZipFile, BadZipFile

from core._update_checks import _require_text_epub
from core.book_document import HEADING
from core.catalog_quality import identity, known_author
from core.chapter_storage import chapter_identity
from core.parser import SPECIAL_CHAPTERS


_FORMATS = (".txt", ".epub", ".json")
_EXTRA_HEADING = re.compile(
    r"^(?:\d{1,5}[.、](?!\d)|第\s*[0-9〇零一二两三四五六七八九十百千万]+\s*[集卷]|"
    r"(?:" + "|".join((*SPECIAL_CHAPTERS, "尾声")) + r")(?:$|[\s：:（(一二三四五六七八九十\d]))"
)


def missing_format_warning(paths):
    """A single-format refresh deliberately leaves existing sibling copies untouched."""
    selected = {Path(path) for path in paths}
    omitted = set()
    for path in selected:
        for suffix in _FORMATS:
            sibling = path.with_suffix(suffix)
            if sibling not in selected and sibling.is_file():
                omitted.add(suffix[1:].upper())
    if not omitted:
        return ""
    message = (f"未选择的同名 {'、'.join(sorted(omitted))} 文件仍保留原版本。"
               "如需版本一致，请同时导出所需格式。")
    if omitted & {"TXT", "EPUB"}:
        message += "TXT 和 EPUB 内容不同时无法原地续更。"
    return message


def _epub_metadata(path):
    _require_text_epub(path)
    with ZipFile(path) as archive:
        opf = ElementTree.fromstring(archive.read("OEBPS/content.opf"))
        manifest = {item.attrib["id"]: item.attrib["href"]
                    for item in opf.findall(".//{*}manifest/{*}item")}
        plain_files = {"mimetype", "META-INF/container.xml", "OEBPS/content.opf",
                       "OEBPS/nav.xhtml", "OEBPS/style.css", "OEBPS/toc.ncx"}
        titles = []
        for ref in opf.findall(".//{*}spine/{*}itemref"):
            name = "OEBPS/" + manifest[ref.attrib["idref"]]
            plain_files.add(name)
            chapter = archive.read(name)
            body = ElementTree.fromstring(chapter).find("{*}body")
            # Our formatter creates a single h1 followed by plain paragraphs.
            # Other structures can contain a preface, markup or linked resources.
            if (body is None or len(body) == 0 or body.find("{*}h1") is not body[0]
                    or (body.text or "").strip() or body.attrib
                    or len(body.findall("{*}p")) != len(body) - 1
                    or any(len(node) or node.attrib or (node.tail or "").strip() for node in body)):
                raise ValueError("EPUB 含无法保留的版式或前言")
            titles.append(body[0].text)
        if any(name not in plain_files and not name.endswith("/") for name in archive.namelist()):
            raise ValueError("EPUB 含附加资源")
        return opf.findtext(".//{*}title"), opf.findtext(".//{*}creator"), len(titles), titles


def _txt_metadata(path, expected_titles):
    with path.open(encoding="utf-8-sig") as file:
        header = []
        for line in file:
            if line.strip() == "=" * 60:
                break
            header.append(line)
            if len(header) > 32:
                raise ValueError("缺少导出标识")
        header = "".join(header)
        title = re.match(r"《(.+?)》\s*\n", header)
        author = re.search(r"^作者[：:](.*)$", header, re.M)
        count = re.search(r"^【(?:正文导出版|未完整，含暂缺章节)】共 (\d+) 章", header, re.M)
        if not title or not count:
            raise ValueError("缺少导出标识")
        # Older incremental exports kept the original header count after appending.
        # Scan the actual headings, allowing catalog titles without a number.
        titles = []
        for line in file:
            line = line.strip()
            if line and (HEADING.fullmatch(line) or _EXTRA_HEADING.match(line) or line in expected_titles):
                titles.append(line)
    return title.group(1), author.group(1) if author else "", max(int(count.group(1)), len(titles)), titles


def export_metadata(path, expected_titles=()):
    """Return title, author, declared/observed size and headings of a dedicated export."""
    path = Path(path)
    if path.suffix.lower() == ".epub":
        return _epub_metadata(path)
    if path.suffix.lower() == ".json":
        with path.open(encoding="utf-8-sig") as file:
            obj = json.load(file)
        titles = [chapter["title"] for chapter in obj["chapters"]]
        return obj["book_title"], obj.get("author"), len(titles), titles
    return _txt_metadata(path, expected_titles)


def check_existing_exports(paths, title, author, count, chapter_titles=None):
    """Require all original chapters in order, while allowing inserted gaps and additions."""
    incoming = None
    expected_titles = set()
    if chapter_titles is not None:
        incoming = list(chapter_titles)
        if len(incoming) != count or not all(isinstance(item, str) and item.strip() for item in incoming):
            raise ValueError("本次目录数量或章节标题异常，原文件未修改。")
        expected_titles = {item.strip() for item in incoming}
        incoming = [chapter_identity(item) for item in incoming]

    for filename in paths:
        path = Path(filename)
        if not path.exists():
            continue
        try:
            old_title, old_author, old_count, old_titles = export_metadata(path, expected_titles)
            same_book = (identity(title) == identity(old_title) and
                         (not known_author(old_author) or known_author(author) == known_author(old_author)))
            if incoming is not None and (
                not old_count or len(old_titles) != old_count
                or not all(isinstance(item, str) and item.strip() for item in old_titles)
            ):
                raise ValueError("无法识别全部旧章节")
        except (ValueError, KeyError, TypeError, AttributeError, BadZipFile, ElementTree.ParseError) as error:
            raise ValueError(f"无法核实已有文件 {path.name} 的内容，请另选输出目录。") from error
        if not same_book:
            raise ValueError(f"已有文件 {path.name} 的书名或作者不匹配，请另选输出目录。")
        if old_count > count:
            raise ValueError(f"已有文件 {path.name} 含 {old_count} 章，多于本次的 {count} 章，已保留原文件。")
        if incoming is not None:
            remaining = iter(incoming)
            for previous in old_titles:
                if chapter_identity(previous) not in remaining:
                    raise ValueError(f"本次目录未按原顺序保留 {path.name} 中的「{previous}」，"
                                     "请核对书源或另选输出目录。")
