"""Read and merge existing books without losing headings or EPUB spine order."""
import os
import re
from dataclasses import dataclass

from core.parser import NUMBERED_CHAPTER_PATTERN, extract_chapter_number
from core.text_quality import is_invalid_body, visible_length


# Limit spacing to the current line. A reference in running prose such as
# “第二章里，他说过这句话。” is not the start of another chapter.
_NUMBERED = NUMBERED_CHAPTER_PATTERN.replace(r"\s*", r"[^\S\r\n]*")
_EXPLICIT = rf"(?:正文[ \t　]+)?{_NUMBERED}(?![里裡中][，,。；;：:])|Chapter[ \t　]*[0-9０-９]+\b"
_NUMERIC = r"[0-9０-９]{1,5}(?:[.．](?![0-9０-９])|、)[ \t　]*\S"
HEADING = re.compile(rf"^[ \t　]*(?:{_EXPLICIT}|{_NUMERIC})[^\r\n]*", re.M | re.I)
_EXPLICIT_START = re.compile(_EXPLICIT, re.I)
_NUMERIC_START = re.compile(_NUMERIC)
_EXPORTED_COUNT = re.compile(r"^【(?:正文导出版|未完整，含暂缺章节)】共 *(\d+) *章 *$", re.M)


def heading_indexes(titles, declared=0):
    """Separate list items from chapter titles, keeping genuine numeric catalogs."""
    all_indexes = range(len(titles))
    if not any(_EXPLICIT_START.match(t) for t in titles):
        return all_indexes
    strong = [i for i, t in enumerate(titles) if not _NUMERIC_START.match(t)]
    if len(strong) == len(titles) or declared > len(strong):
        return all_indexes
    # A mixture of numbering styles is valid when it describes a single
    # ordered sequence. A restarted list amid regular headings is body text.
    numbers = [extract_chapter_number(title)[0] for title in titles]
    if all(a < b for a, b in zip(numbers, numbers[1:])):
        return all_indexes
    return strong


@dataclass
class Chapter:
    number: int
    title: str
    body: str


def _trim_blank_lines(body):
    # Leading spaces on the first nonblank paragraph are part of the document.
    return re.sub(r"\A(?:[^\S\r\n]*\r?\n)+", "", body.rstrip())


def parse_document(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    matches = list(HEADING.finditer(text))
    if not matches:
        raise ValueError("未识别到章节标题，请检查文件格式（支持第1章、第一章、Chapter 1）。")
    count = _EXPORTED_COUNT.search(text, 0, matches[0].start())
    indexes = heading_indexes([m.group().strip() for m in matches], int(count[1]) if count else 0)
    matches = [matches[i] for i in indexes]
    chapters = []
    seen = set()
    for index, match in enumerate(matches):
        title = match.group().strip()
        number = int(extract_chapter_number(title)[0])
        if number in seen:
            raise ValueError(f"章节号重复：{title}，请先核对目录，原文件未修改。")
        seen.add(number)
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        chapters.append(Chapter(number, title, _trim_blank_lines(text[match.end():end])))
    return text[:matches[0].start()].rstrip(), chapters


def read_book(file_path):
    file_path = os.fspath(file_path)
    if file_path.lower().endswith(".epub"):
        from ebooklib import epub
        from bs4 import BeautifulSoup
        book = epub.read_epub(file_path)
        parts = []
        for item_id, linear in book.spine:
            item = book.get_item_with_id(item_id)
            # EbookLib may expose a navigation document through its type only.
            # Neither the item's filename nor a <nav> inside a chapter is proof.
            if (item is not None and linear != "no" and not isinstance(item, epub.EpubNav)
                    and "nav" not in getattr(item, "properties", [])):
                parts.append(BeautifulSoup(item.get_content(), "html.parser").get_text("\n"))
        creators = book.get_metadata("DC", "creator")
        author = creators[0][0] if creators else "未知"
        titles = book.get_metadata("DC", "title")
        metadata_title = titles[0][0] if titles else ""
        text = "\n\n".join(parts)
    else:
        with open(file_path, encoding="utf-8-sig") as file:
            text = file.read()
        author = "未知"
        metadata_title = ""
    # Story prose, including the word "作者", must not replace metadata.
    if not author or author == "未知":
        first = HEADING.search(text)
        header = text[:first.start()] if first else ""
        match = re.search(r"^[^\S\r\n]*作者(?:[^\S\r\n]*[：:]|[^\S\r\n]+)([^\r\n]+)$", header, re.M)
        author = (match.group(1).strip() if match else "") or "未知"
    title = os.path.splitext(os.path.basename(file_path))[0].strip()
    if title.startswith("《") and title.endswith("》"):
        title = title[1:-1].strip()
    header_title = re.match(r"\s*《([^\r\n]+)》[^\S\r\n]*(?:\n|$)", text)
    title = metadata_title or (header_title.group(1) if header_title else title)
    return title, author, text


def defective(body, threshold=350):
    return is_invalid_body(body) or visible_length(body) < threshold


def render_document(header, chapters):
    blocks = [header.strip()] if header.strip() else []
    blocks.extend(f"{chapter.title}\n\n{_trim_blank_lines(chapter.body)}" for chapter in chapters)
    return "\n\n".join(blocks) + "\n"
