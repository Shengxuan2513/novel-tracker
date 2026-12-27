"""Persistent cache for source selection, shared by the CLI and web service."""

import warnings
from datetime import datetime
from typing import Dict, Optional

from core.catalog_quality import known_author
from core.json_store import JsonRecordStore
from core.paths import data_dir
from core.parser import SPECIAL_CHAPTERS, extract_chapter_number
from core.safe_publish import ConcurrentBookChange


def _key(book_name: str) -> str:
    return book_name.replace("《", "").replace("》", "").strip()


class SourceCache(JsonRecordStore):
    def __init__(self, storage_path: Optional[str] = None):
        super().__init__(storage_path or data_dir() / "source_cache.json", optional=True)

    @staticmethod
    def _validate(records) -> None:
        JsonRecordStore._validate(records)
        for item in records.values():
            if (not isinstance(item.get("author", ""), str)
                    or not isinstance(item.get("catalog_url", ""), str)
                    or not isinstance(item.get("last_chapter_title", ""), str)
                    or not isinstance(item.get("total_chapters", 0), int)):
                raise ValueError("书源缓存字段无效")

    def get(self, book_name: str, author: str = "") -> Optional[dict]:
        """Reject an ambiguous title when the caller supplies a known author."""
        record = self._records().get(_key(book_name))
        expected = known_author(author)
        if record and expected and known_author(record.get("author")) != expected:
            return None
        return record

    def set(
        self,
        book_name: str,
        catalog_url: str,
        total_chapters: int,
        last_chapter_title: str = "",
        author: str = "未知",
        source_name: str = "全网聚合",
        success_rate: float = 100.0,
        status: str = "healthy"
    ) -> dict:
        """Record a verified catalog without replacing other books' records."""
        name = _key(book_name)

        def update(records):
            previous = records.get(name, {})
            current_author = known_author(previous.get("author"))
            if current_author and current_author != known_author(author):
                return previous
            if previous.get("status") == "healthy":
                old_count = previous.get("total_chapters", 0)
                old_last = extract_chapter_number(previous.get("last_chapter_title", ""))[0]
                new_last = extract_chapter_number(last_chapter_title)[0]
                if old_count > total_chapters or (
                    old_count == total_chapters and 0 < new_last < old_last
                    and old_last not in SPECIAL_CHAPTERS.values()
                ):
                    return previous
            entry = {
                "book_name": name,
                "catalog_url": catalog_url.strip(),
                "total_chapters": total_chapters,
                "last_chapter_title": last_chapter_title,
                "author": author,
                "source_name": source_name,
                "success_rate": round(success_rate, 1),
                "status": status,
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }
            records[name] = entry
            return entry

        try:
            return self._change(update)
        except (OSError, ConcurrentBookChange) as error:
            # Failure to persist a cache should not discard acquired chapters.
            warnings.warn(f"书源缓存写入失败，已保留原文件。{error}", RuntimeWarning)
            return {}

    def remove(self, book_name: str) -> bool:
        """Remove a cached novel source."""
        name = _key(book_name)
        return self._change(lambda records: records.pop(name, None) is not None)

    def get_all(self) -> Dict[str, dict]:
        """Return all cached sources."""
        return self._records()
