"""Shared complete-chapter acquisition for extract, update and repair."""
import re
import urllib.parse

from bs4 import BeautifulSoup

from core.exceptions import DataIncompleteError, NetworkProbeError
from core.page_navigation import chapter_identity, merge_identity, next_link
from core.heuristic_catalog import safe_decode_response
from core.parser import extract_chapter_number
from core.pipeline import RegexCleaningPipeline
from core.text_quality import compact_text, visible_length


def _identity(url):
    parsed = urllib.parse.urlsplit(url)
    path = re.sub(r"[_-]\d+(?=\.[^/.]+$)", "", parsed.path)
    # Keep the book/chapter query parameters. Page numbers alone can change.
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    return parsed.hostname, path, sorted((k, v) for k, v in query if k.lower() != "page")


def _number(soup):
    for node in soup.select("h1, h2") + soup.select("title"):
        title = node.get_text(" ", strip=True)
        if re.search(r"第\s*[0-9〇零一二两三四五六七八九十百千万]+\s*[章节回节篇]|Chapter\s+\d+", title, re.I):
            return extract_chapter_number(title)[0]
    return None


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
        number = _number(soup)
        if number is not None and expected_number > 0 and number != expected_number:
            raise DataIncompleteError(title, actual, 0, "分页跳到了其他章节")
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
