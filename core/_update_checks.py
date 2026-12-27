"""Preflight checks shared by incremental updates and in-place chapter repair."""
import math
import os
import re
import zipfile
from itertools import chain
from pathlib import Path

from core.book_document import HEADING, parse_document, read_book, render_document
from core.catalog_quality import identity, known_author
from core.chapter_storage import chapter_identity
from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import DataIncompleteError
from core.parser import CHAPTER_NUMBER_PATTERN, SPECIAL_CHAPTERS
from core.text_quality import compact_text, is_failure_record, is_invalid_body


# Bound the number of individual gap records that an accidental large chapter
# number can generate. The length of a contiguous book is unrestricted.
_MAX_GAPS = 10_000
_STATUS = re.compile(r"^【(?:正文导出版|未完整，含暂缺章节)】共 *(\d+) *章 *$", re.M)


# A non-numbered section would otherwise be folded into a previous chapter
# or the TXT preface, and could disappear when that chapter is repaired.
EXTRA_HEADING = re.compile(
    rf"^(?:第\s*{CHAPTER_NUMBER_PATTERN}\s*卷(?!宗)|"
    r"(?:" + "|".join((*SPECIAL_CHAPTERS, "尾声", "序言", "附录")) +
    r")(?:$|[\s：:（(·•・—…\-【「一二三四五六七八九十\d]))"
)


def _check_sections(header, chapters, epub_count=0):
    status = _STATUS.search(header)
    span = chapters[-1].number - chapters[0].number + 1
    if (status and int(status[1]) > span) or (epub_count and epub_count != len(chapters)):
        raise ValueError("原书章数与可识别章目不一致，可能含未编号章节，原文件未修改。")
    for block in chain((header,), (chapter.body for chapter in chapters)):
        for line in block.splitlines():
            if EXTRA_HEADING.match(line.strip()):
                raise ValueError("书中含未编号的序章、番外或分卷，无法完整保留章目，原文件未修改。")


def validate_sequence(numbers):
    previous = None
    missing = 0
    for number in numbers:
        if previous is not None:
            if number <= previous:
                raise ValueError(f"第 {number} 章重复或章节顺序异常，请核对目录，原文件未修改。")
            missing += number - previous - 1
            if missing > _MAX_GAPS:
                raise ValueError(f"章节号跨度异常（{previous} → {number}），请核对目录，原文件未修改。")
        previous = number


def output_paths(file_path):
    path = os.path.abspath(file_path)
    base, suffix = os.path.splitext(path)
    if suffix.lower() not in (".txt", ".epub"):
        raise ValueError("续更和修复仅支持 TXT 或 EPUB 文件。")
    return [path if suffix.lower() == ext else base + ext for ext in (".txt", ".epub")]


def _paragraphs(body):
    return [line.strip() for line in body.splitlines() if line.strip()]


def _same_chapters(left, right):
    # EPUB reading inserts extra newlines between paragraphs and drops indents.
    return len(left) == len(right) and all(
        a.number == b.number and a.title == b.title and _paragraphs(a.body) == _paragraphs(b.body)
        for a, b in zip(left, right)
    )


def _require_text_epub(path):
    # The exporter rebuilds a text-only book. Replacing a richer edition would
    # discard its artwork, footnotes or other resources, even if the text agrees.
    media = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".avif", ".mp3", ".mp4")
    markup = re.compile(rb"<(?:img|image|audio|video|svg|aside)\b|epub:type=[\"'](?:footnote|endnote|noteref)", re.I)
    count = 0
    with zipfile.ZipFile(path) as archive:
        for item in archive.infolist():
            name = item.filename.lower()
            if re.fullmatch(r"oebps/chapter_[0-9]+\.xhtml", name):
                count += 1
            if name.endswith(media) or (name.endswith((".html", ".xhtml")) and markup.search(archive.read(item))):
                raise ValueError("EPUB 含插图、脚注或媒体，纯文本重建会丢失内容。请先移开原版，原文件未修改。")
    return count


def read_for_update(file_path):
    """Prefer the TXT preface and formatting only after verifying both editions."""
    txt, epub = output_paths(file_path)
    from_txt = str(file_path).lower().endswith(".txt")
    epub_count = _require_text_epub(epub) if Path(epub).exists() else 0
    title, author, text = read_book(file_path)
    header, chapters = parse_document(text)
    _check_sections(header, chapters, 0 if from_txt else epub_count)
    if not from_txt and header:
        raise ValueError("EPUB 包含未分章的前言，请先保留原版并转换为 TXT，原文件未修改。")
    validate_sequence(c.number for c in chapters)
    other = epub if from_txt else txt
    if Path(other).exists():
        other_title, other_author, other_text = read_book(other)
        other_header, other_chapters = parse_document(other_text)
        _check_sections(other_header, other_chapters, epub_count if from_txt else 0)
        if ((from_txt and other_header) or identity(title) != identity(other_title)
                or len({known_author(author), known_author(other_author)} - {""}) > 1
                or not _same_chapters(chapters, other_chapters)):
            raise ValueError("同名 TXT 与 EPUB 的书籍信息、章节或正文不一致。"
                             "请先核对并移开冲突版本，原文件未修改。")
        if not known_author(author):
            author = other_author
        if not from_txt:
            header, chapters = other_header, other_chapters
    return title, author, header, chapters


def serial_catalog(catalog, local, *, require_anchor=False):
    """Reject ambiguous numbering before indexing titles or starting any jobs."""
    entries = {}
    skipped = 0
    anchor = False
    for index, title, url, number in catalog:
        if (type(number) not in (int, float) or (type(number) is float and not math.isfinite(number))
                or number < 0 or number != int(number)):
            raise ValueError(f"目录章节号异常：{title}，原文件未修改。")
        number = int(number)
        title = title.strip()
        if not HEADING.fullmatch(title):
            # The parser assigns synthetic high numbers to unnumbered epilogues.
            # Never expand those into hundreds of thousands of missing chapters.
            if number == 0 or any(name in title and number == n for name, n in SPECIAL_CHAPTERS.items()):
                skipped += 1
                continue
            raise ValueError(f"无法可靠识别目录标题：{title}，原文件未修改。")
        parsed_number, subtitle = chapter_identity(title)
        if parsed_number != number or number in entries:
            raise ValueError(f"目录章节号重复或不匹配：{title}，原文件未修改。")
        if number in local and subtitle:
            _, previous = chapter_identity(local[number].title)
            if previous and subtitle != previous:
                raise ValueError(f"第 {number} 章标题与本地不一致，请核对书源，原文件未修改。")
            anchor = anchor or previous == subtitle
        entries[number] = (index, title, url)
    validate_sequence(entries)
    if require_anchor and not anchor:
        raise ValueError("作者未知且无法匹配已有章节副标题，请用 -s 指定核实过的书源，原文件未修改。")
    if skipped:
        print(f"⚠️ 已略过 {skipped} 个没有可用章号的序章、番外或附录。")
    return entries


_RANGE = re.compile(r"（章节范围([0-9]+)-([0-9]+)）(?:（未完整）)?$")


def within_export_range(file_path, entries, local):
    """Export bounds are catalog positions, not printed chapter numbers."""
    match = _RANGE.search(Path(file_path).stem)
    if not match:
        return entries
    start, end = map(int, match.groups())
    if start < 1 or end < start or any(type(row[0]) is not int for row in entries.values()):
        raise ValueError("目录序号或原导出范围无效，原文件未修改。")
    bounded = {n: row for n, row in entries.items() if start <= row[0] <= end}
    # A changed index (e.g. new preface) or alternate catalog must not move
    # the boundaries. Only interior gaps and damaged bodies may be filled.
    if (len(bounded) != end - start + 1
            or any(row[0] != pos for pos, row in enumerate(bounded.values(), start))
            or not local.keys() <= bounded.keys()
            or min(local) != min(bounded) or max(local) != max(bounded)):
        raise ValueError("目录位置与原导出范围不一致，请重新按范围提取，原文件未修改。")
    print(f"范围书仅修复目录第 {start} 至 {end} 项，不向范围外追加章节。")
    return bounded


class UpdateValidator(ContentFingerprintValidator):
    """Check candidates against retained chapters and the current batch together."""

    def __init__(self, local, targets, threshold=350):
        super().__init__(min_char_length=threshold)
        self._originals = {}
        repeated = []
        for number, chapter in local.items():
            try:
                super().validate_and_record(chapter.title, chapter.body)
            except DataIncompleteError:
                # Never invalidate the whole book or choose an existing text
                # for replacement just because a legacy copy has defects.
                if is_failure_record(chapter.body):
                    continue
                original = compact_text(chapter.body)
                if len(original) >= threshold and not is_invalid_body(chapter.body):
                    repeated.append(number)
                elif number in targets:
                    self._originals[targets[number][1]] = original
        if repeated:
            print(f"⚠️ 已有 {len(repeated)} 章疑似重复，保留原文，请手动核对 {repeated[:10]}。")

    def validate_and_record(self, chapter_title, text, source_url=""):
        # Reject unrelated replacements before they consume the duplicate
        # allowance for an actual new chapter. The engine can try another source.
        original = self._originals.get(chapter_title)
        if original and original not in compact_text(text):
            raise DataIncompleteError(chapter_title, source_url, len(text or ""), "与本地短章原文不符")
        super().validate_and_record(chapter_title, text, source_url)

    def accepts(self, title, body):
        # Validate the actual result too. Re-checking one title is idempotent.
        try:
            self.validate_and_record(title, body)
        except DataIncompleteError:
            return False
        return True


def render_update(header, chapters, title, author, source_url, complete):
    """Update only the generated status line, preserving a user's own preface."""
    label = "正文导出版" if complete else "未完整，含暂缺章节"
    status = f"【{label}】共 {len(chapters)} 章"
    if not header:
        header = f"《{title}》\n作者：{author}\n{status}\n"
        if source_url:
            header += f"提取来源：{source_url}\n"
        header += "=" * 60
    else:
        header = _STATUS.sub(status, header, count=1)
    result = render_document(header, chapters)
    # Catch extra chapter-like lines or unrecognised titles before publishing.
    _, read_back = parse_document(result)
    _check_sections(header, chapters)
    if not _same_chapters(chapters, read_back):
        raise ValueError("合并后的章节无法原样读取，原文件未修改。")
    return result
