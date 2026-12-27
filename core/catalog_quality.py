"""Identity and continuity checks shared by discovery and bookshelf refresh."""
import re
import unicodedata
from dataclasses import dataclass
from typing import List, Tuple

from core.parser import SPECIAL_CHAPTERS

Catalog = List[Tuple[int, str, str, float]]
_SPECIAL = set(SPECIAL_CHAPTERS.values())


BOOK_IN_TITLE = re.compile(r"《((?:[^《》]|《[^《》]*》)+)》")


def unwrap_title(name: str) -> str:
    """Remove a single outer title wrapper, keeping punctuation inside the name."""
    name = name.strip()
    wrapped = BOOK_IN_TITLE.fullmatch(name)
    return wrapped[1].strip() if wrapped else name


def identity(text: str) -> str:
    """Allow typographical differences, never accept a substring as a title."""
    value = unwrap_title(unicodedata.normalize("NFKC", text or ""))
    return re.sub(r"\s+", "", value).casefold()


def known_author(author: str) -> str:
    value = identity(author)
    return "" if value in ("未知", "未知作者", "佚名", "unknown") else value


def matches_book(meta: dict, title: str, author: str = "") -> bool:
    if not identity(title) or identity(meta.get("title")) != identity(title):
        return False
    return not known_author(author) or known_author(author) == known_author(meta.get("author"))


@dataclass(frozen=True)
class CatalogQuality:
    numbered: int
    missing: int
    repeated: int

    @property
    def continuous(self):
        return not (self.missing or self.repeated)

    @property
    def coverage(self):
        total = self.numbered + self.missing + self.repeated
        return self.numbered / total if total else 0.0


def assess_catalog(rows: Catalog, *, require_start=True) -> CatalogQuality:
    """Count gaps arithmetically. Explicit ranges may start after chapter one."""
    numbers = [int(n) for _, _, _, n in rows if n > 0 and n not in _SPECIAL]
    unique = set(numbers)
    first = 1 if require_start else min(unique, default=1)
    missing = max(unique) - first + 1 - len(unique) if unique else 0
    return CatalogQuality(len(unique), missing, len(numbers) - len(unique))


def catalog_rank(meta: dict, rows: Catalog):
    """Prefer consistent numbering before using catalog size as a tie breaker."""
    quality = assess_catalog(rows)
    return (quality.coverage, bool(known_author(meta.get("author"))),
            quality.numbered, len(rows))
