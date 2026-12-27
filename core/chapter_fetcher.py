"""Shared complete-chapter acquisition for extract, update and repair."""
import re
import urllib.parse

from bs4 import BeautifulSoup

from core.exceptions import DataIncompleteError, NetworkProbeError
from core.page_navigation import chapter_identity, merge_identity, next_link
from core.heuristic_catalog import safe_decode_response
from core.parser import (
    CHAPTER_NUMBER_PATTERN, NUMBERED_CHAPTER_PATTERN, SPECIAL_CHAPTERS,
    chinese_to_int, extract_chapter_number,
)
from core.pipeline import RegexCleaningPipeline
from core.text_quality import compact_text, visible_length


_HEADING = re.compile(rf"{NUMBERED_CHAPTER_PATTERN}|Chapter\s*\d+|^\d+(?:[.．、]|\s+)", re.I)
_VOLUME = re.compile(rf"^第\s*({CHAPTER_NUMBER_PATTERN})\s*卷")
_SPECIAL = (*SPECIAL_CHAPTERS, "尾声", "尾聲")


def _identity(url):
    parsed = urllib.parse.urlsplit(url)
    # 123_2.html is typically a continuation of 123.html. Do not strip the
    # chapter number itself from chapter-1.html and chapter-2.html.
    path = re.sub(r"(?<=\d)[_-]\d+(?=\.[^/.]+$)", "", parsed.path)
    # Keep the book/chapter query parameters. Page numbers alone can change.
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    return parsed.hostname, path, sorted((k, v) for k, v in query if k.lower() != "page")


def _volume(title):
    match = _VOLUME.match(title)
    return chinese_to_int(match[1]) if match else None


def _page_order(soup):
    for node in soup.select("h1, h2") + soup.select("title"):
        title = node.get_text(" ", strip=True)
        if _HEADING.search(title) or title.startswith(_SPECIAL):
            return extract_chapter_number(title)[0], _volume(title)
    return None, None


def _overlap(previous, following):
    """Length of a substantial exact previous suffix repeated at the next page's start."""
    # Compare only adjacent pages. A short phrase or refrain is not enough to trim.
    minimum = 40
    width = min(len(previous), len(following))
    if width < minimum:
        return 0
    # KMP prefix lengths keep long, repetitive pages linear in size.
    prefix = following[:width]
    suffix = previous[-width:]
    if prefix[:minimum] not in suffix:
        return 0
    lengths = [0] * width
    matched = 0
    for index in range(1, width):
        while matched and prefix[matched] != prefix[index]:
            matched = lengths[matched - 1]
        if prefix[matched] == prefix[index]:
            matched += 1
        lengths[index] = matched
    matched = 0
    for char in suffix:
        while matched and prefix[matched] != char:
            matched = lengths[matched - 1]
        if prefix[matched] == char:
            matched += 1
    return matched if visible_length(prefix[:matched]) >= minimum else 0


async def fetch_complete_chapter(client, url, title, extractor, min_chars=200, max_pages=9,
                                 html_preset=None, return_page=False, expected_book=None):
    """Never return the first page when a declared continuation could not be read."""
    book = dict(expected_book or {})
    expected_number = extract_chapter_number(title)[0]
    volume = _volume(title)
    visited, bodies, parts = set(), set(), []
    current, referer = url, url
    previous = ""
    for page in range(max_pages):
        canonical = urllib.parse.urldefrag(current)[0]
        if canonical in visited:
            raise DataIncompleteError(title, current, 0, "分页链接循环")
        visited.add(canonical)
        if page == 0 and html_preset is not None:
            actual, html = current, html_preset
        else:
            response = await client.get(current, headers={"Referer": referer})
            response.raise_for_status()
            actual = str(response.url)
            html = safe_decode_response(response)
        if page and urllib.parse.urlsplit(actual).hostname != urllib.parse.urlsplit(url).hostname:
            raise DataIncompleteError(title, actual, 0, "分页重定向到了其他站点")
        soup = BeautifulSoup(html, "html.parser")
        try:
            merge_identity(book, chapter_identity(soup))
            continuation = next_link(soup, actual, "page")
        except NetworkProbeError as error:
            raise DataIncompleteError(title, actual, 0, str(error)) from error
        number, page_volume = _page_order(soup)
        # Zero is a real ordinal for a prologue. A "next page" button there
        # may lead to chapter one, which the catalog will fetch separately.
        if number is not None and number != expected_number:
            raise DataIncompleteError(title, actual, 0, "分页跳到了其他章节")
        if page_volume is not None:
            if volume is not None and page_volume != volume:
                raise DataIncompleteError(title, actual, 0, "分页跳到了其他卷")
            volume = page_volume
        # Without a chapter heading, only accept recognisable same-chapter URLs.
        if page and number is None and _identity(actual) != _identity(url):
            raise DataIncompleteError(title, actual, 0, "无法确认分页属于当前章节")
        raw = extractor.extract_article_text(html, url=actual)
        clean = RegexCleaningPipeline(min_char_length=1).clean_text(
            raw, chapter_title=title, source_url=actual)
        canonical_body = compact_text(clean)
        if canonical_body in bodies:
            raise DataIncompleteError(title, actual, visible_length(clean), "分页正文重复")
        bodies.add(canonical_body)
        text = clean.strip()
        overlap = _overlap(previous, text)
        if overlap == len(text):
            raise DataIncompleteError(title, actual, visible_length(clean), "分页未提供新正文")
        parts.append("    " + text[overlap:].lstrip())
        previous = text
        if continuation is None:
            break
        referer, current = actual, continuation
    else:
        raise DataIncompleteError(title, current, 0, "达到分页上限，正文尚未完整")
    combined = "\n\n".join(parts)
    length = visible_length(combined)
    if length < min_chars:
        raise DataIncompleteError(title, url, length, "完整正文字数不足")
    if expected_book is not None:
        # A failed page must not rename the already accepted chapter chain.
        expected_book.update(book)
    return (combined, soup, actual) if return_page else combined
