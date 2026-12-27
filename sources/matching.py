"""Verify search snippets before using their numbers as bookshelf progress."""
import re
import unicodedata

from core.catalog_quality import BOOK_IN_TITLE, identity, known_author, unwrap_title
from core.parser import SPECIAL_CHAPTERS


class AmbiguousBook(ValueError):
    """A query matches more than one author and needs user input."""


def mentions_book(name, headline, snippet=""):
    """Allow common search suffixes, never count a sequel as the requested book."""
    name = unwrap_title(unicodedata.normalize("NFKC", name))
    if not name:
        return False
    headline = unicodedata.normalize("NFKC", headline)
    snippet = unicodedata.normalize("NFKC", snippet)
    quoted = BOOK_IN_TITLE.findall(headline + " " + snippet)
    if any(identity(title) != identity(name) for title in quoted):
        # A snippet mentioning several books cannot reliably assign chapter numbers.
        return False
    if BOOK_IN_TITLE.search(headline):
        return True
    # Headlines like "雨声最新章节" are common. A boundary is still required
    # on both sides of a bare title ("听雨声", "雨声续传" are other works).
    pattern = re.compile(
        r"(?:^|[\W_])" + re.escape(name) +
        r"(?=$|[\W_]|最新(?:章节|更新)|章节(?:列表|目录)|全文(?:阅读|免费)|"
        r"在线阅读|无弹窗|免费阅读|小说|作者|第\s*[0-9一二两三四五六七八九十百千万]+[章节回])",
        re.I,
    )
    if name.casefold() in headline.casefold():
        return bool(pattern.search(headline))
    return bool(pattern.search(snippet))


def snippet_author(text):
    match = re.search(r"作者[:：\s]*([^\s:：,，。；|_\-—《》【】()（）]{1,40})", text)
    return match[1].strip() if match else "未知"


def progress_candidate(name, author, best, results):
    """Select from all hits. A high chapter number alone cannot establish identity."""
    candidates = [row for row in (results or ([best] if best else []))
                  if identity(getattr(row, "book_name", name)) == identity(name)]
    authors = {known_author(getattr(row, "author", "")) for row in candidates} - {""}
    expected = known_author(author)
    if not expected and len(authors) > 1:
        raise AmbiguousBook("检索到不同作者的同名书，请指定作者后重试。")
    if not expected and authors:
        expected = next(iter(authors))
    return max(
        (row for row in candidates
         if known_author(getattr(row, "author", "")) == expected
         and row.latest_chapter_num > 0 and row.latest_chapter_num not in SPECIAL_CHAPTERS.values()),
        key=lambda row: row.latest_chapter_num,
        default=None,
    )
