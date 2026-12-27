"""Persistent watchlist with separate official and available chapter progress."""

import math
from datetime import datetime
from typing import List, Optional, Tuple
from uuid import uuid4

from core.catalog_quality import known_author
from core.json_store import JsonRecordStore
from core.paths import data_dir
from core.parser import SPECIAL_CHAPTERS


class BookAuthorConflict(ValueError):
    """The current shelf format has room for one author per title."""


def _new_book(name: str, now: str) -> dict:
    return {
        "book_name": name,
        "follow_id": uuid4().hex,
        "author": "未知",
        "last_known_chapter": "",
        "last_known_chapter_num": 0.0,
        "last_known_chapter_url": "",
        "source_name": "全网聚合",
        "official_chapter": "",
        "official_chapter_num": 0.0,
        "official_source": "",
        "official_url": "",
        "official_time": "",
        "crawlable_chapter": "",
        "crawlable_chapter_num": 0.0,
        "crawlable_source": "全网聚合",
        "catalog_url": "",
        "added_at": now,
        "updated_at": now,
    }


def _number(title, number):
    # Parser sentinels order unnumbered extras. They are not progress counters.
    if number and any(value == number and word in title for word, value in SPECIAL_CHAPTERS.items()):
        return 0.0
    return number


def _gap(book):
    official = book.get("official_chapter_num", 0.0)
    available = book.get("crawlable_chapter_num", book.get("last_known_chapter_num", 0.0))
    return max(0, int(official - available)) if available > 0 else 0


def _merge_progress(
    book, now, *, title, number, url, source, catalog_url, official_chapter,
    official_chapter_num, official_source, official_url, official_time,
) -> Tuple[bool, str]:
    """Apply each progress stream independently, ignoring stale probe results."""
    number = _number(title, number)
    official_chapter_num = _number(official_chapter, official_chapter_num)
    old_title = book.get("last_known_chapter", "")
    old_num = book.get("last_known_chapter_num", 0.0)
    advanced = bool(title and number > old_num)
    book["last_checked_at"] = now

    if title and (advanced or (not old_title and number >= old_num)):
        book.update(
            last_known_chapter=title,
            last_known_chapter_num=number,
            crawlable_chapter=title,
            crawlable_chapter_num=number,
            last_known_chapter_url=url,
            updated_at=now,
        )
        if source:
            book["source_name"] = book["crawlable_source"] = source
    elif title and title == old_title and number == old_num:
        if url and not book.get("last_known_chapter_url"):
            book["last_known_chapter_url"] = url
        if source and book.get("source_name") in (None, "", "全网聚合"):
            book["source_name"] = book["crawlable_source"] = source

    if catalog_url and (not book.get("catalog_url") or advanced):
        book["catalog_url"] = catalog_url

    old_official = book.get("official_chapter_num", 0.0)
    if (official_chapter and official_chapter != "暂无官方数据"
            and official_chapter_num >= old_official):
        book["official_chapter"] = official_chapter
        book["official_chapter_num"] = official_chapter_num
        if official_source:
            book["official_source"] = official_source
        if official_url:
            book["official_url"] = official_url
        if official_time:
            book["official_time"] = official_time

    book["gap_chapters"] = _gap(book)
    return advanced and old_num > 0, old_title


class NovelTracker(JsonRecordStore):
    def __init__(self, storage_path: Optional[str] = None):
        super().__init__(storage_path or data_dir() / "watchlist.json")

    @staticmethod
    def _validate(records) -> None:
        JsonRecordStore._validate(records)
        for name, item in records.items():
            if item.get("book_name") != name or not isinstance(item.get("author", ""), str):
                raise ValueError("书名或作者字段无效")
            for field in ("last_known_chapter", "crawlable_chapter", "official_chapter"):
                if not isinstance(item.get(field, ""), str):
                    raise ValueError("章节标题无效")
            for field in ("last_known_chapter_num", "crawlable_chapter_num", "official_chapter_num"):
                number = item.get(field, 0)
                if type(number) not in (int, float) or not math.isfinite(number) or number < 0:
                    raise ValueError(f"章节号字段 {field} 无效")

    def _read(self):
        books = super()._read()
        # Older versions copied the crawlable chapter into the official fields
        # when the official probe was missing. Do not treat this as evidence.
        for book in books.values():
            legacy_copy = (
                "follow_id" not in book and book.get("official_source") == "官方首发站"
                and book.get("official_time") == "正版连载中" and not book.get("official_url")
                and book.get("official_chapter") == book.get("last_known_chapter")
            )
            if legacy_copy or book.get("official_chapter") == "暂无官方数据":
                book.update(official_chapter="", official_chapter_num=0.0, official_source="",
                            official_time="", official_url="")
            for key in ("last_known_chapter", "crawlable_chapter", "official_chapter"):
                if key + "_num" in book:
                    book[key + "_num"] = _number(book.get(key, ""), book[key + "_num"])
            book["gap_chapters"] = _gap(book)
        return books

    def get_all(self) -> List[dict]:
        """Return all tracked novels as a list."""
        return list(self._records().values())

    def get_book(self, book_name: str) -> Optional[dict]:
        """Get a specific tracked novel."""
        return self._records().get(book_name.strip())

    def add_book(
        self,
        book_name: str,
        author: str = "",
        latest_chapter: str = "",
        latest_chapter_num: float = 0.0,
        latest_chapter_url: str = "",
        source_name: str = "",
        official_chapter: str = "",
        official_chapter_num: float = 0.0,
        official_source: str = "",
        official_url: str = "",
        official_time: str = "",
        crawlable_chapter: str = "",
        crawlable_chapter_num: float = 0.0,
        crawlable_source: str = "",
        catalog_url: str = ""
    ) -> dict:
        """Follow a book or refresh its metadata without resetting progress."""
        name = book_name.strip()
        author = (author or "").strip()
        if not name:
            raise ValueError("书名不能为空。")

        def follow(records):
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            book = records.setdefault(name, _new_book(name, now))
            if known_author(author):
                previous = known_author(book.get("author"))
                if previous and previous != known_author(author):
                    raise BookAuthorConflict("书架中已有不同作者的同名书，原记录未修改。")
                book["author"] = author
            _merge_progress(
                book, now,
                title=crawlable_chapter or latest_chapter,
                number=crawlable_chapter_num or latest_chapter_num,
                url=latest_chapter_url,
                source=crawlable_source or source_name,
                catalog_url=catalog_url,
                official_chapter=official_chapter,
                official_chapter_num=official_chapter_num,
                official_source=official_source,
                official_url=official_url,
                official_time=official_time,
            )
            return book

        return self._change(follow)

    def remove_book(self, book_name: str, *, allow_brackets: bool = False) -> bool:
        """Unfollow a book if it is still present."""
        name = book_name.strip()

        def bare(title):
            if title.startswith("《") and title.endswith("》"):
                return title[1:-1].strip()
            return title

        def remove(records):
            selected = name
            if allow_brackets:
                # Resolve and remove under the same optimistic transaction.
                target = bare(name)
                choices = [key for key in records if target and bare(key) == target]
                if len(choices) > 1:
                    raise ValueError("书架中有多个书名号写法不同的同名记录，请在网页书架中核对后移除。")
                if not choices:
                    return False
                selected = choices[0]
            return records.pop(selected, None) is not None

        return self._change(remove)

    def check_and_update(
        self,
        book_name: str,
        new_chapter_title: str = "",
        new_chapter_num: float = 0.0,
        new_chapter_url: str = "",
        source_name: str = "",
        official_chapter: str = "",
        official_chapter_num: float = 0.0,
        official_source: str = "",
        official_url: str = "",
        official_time: str = "",
        crawlable_chapter: str = "",
        crawlable_chapter_num: float = 0.0,
        crawlable_source: str = "",
        catalog_url: str = "",
        *,
        expected_follow_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Return (is_updated, old_title). A late probe must never re-follow a book."""
        name = book_name.strip()

        def update(records):
            book = records.get(name)
            if book is None:
                return False, None
            if expected_follow_id is not None and expected_follow_id != book.get("follow_id", ""):
                return False, None
            return _merge_progress(
                book, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                title=crawlable_chapter or new_chapter_title,
                number=crawlable_chapter_num or new_chapter_num,
                url=new_chapter_url,
                source=crawlable_source or source_name,
                catalog_url=catalog_url,
                official_chapter=official_chapter,
                official_chapter_num=official_chapter_num,
                official_source=official_source,
                official_url=official_url,
                official_time=official_time,
            )

        return self._change(update)
