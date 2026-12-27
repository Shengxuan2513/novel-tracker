"""Detect repeated chapter bodies without counting network retries as new chapters."""
import hashlib

from core.exceptions import DataIncompleteError
from core.text_quality import compact_text, is_invalid_body, visible_length


class ContentFingerprintValidator:
    """Limit identical content shared by different chapters during a download."""

    def __init__(self, max_duplicate_allowed: int = 2, min_char_length: int = 100):
        self.max_duplicate_allowed = max_duplicate_allowed
        self.min_char_length = min_char_length
        self._titles_by_fingerprint = {}

    @staticmethod
    def _generate_fingerprint(text: str) -> bytes:
        # Full text avoids collisions when realistic chapters share fixed excerpts.
        normalized = compact_text(text)
        return hashlib.blake2s(normalized.encode("utf-8"), digest_size=16).digest()

    def validate_and_record(self, chapter_title: str, text: str, source_url: str = "") -> None:
        length = visible_length(text)
        if length < self.min_char_length or is_invalid_body(text):
            raise DataIncompleteError(chapter_title, source_url, length, "正文不足或包含明确的异常标记")

        fingerprint = self._generate_fingerprint(text)
        chapters = self._titles_by_fingerprint.setdefault(fingerprint, set())
        # Probes, retries and alternate sources for one chapter should be idempotent.
        chapter = compact_text(chapter_title) or source_url
        if chapter in chapters:
            return
        if len(chapters) >= self.max_duplicate_allowed:
            raise DataIncompleteError(
                chapter_title, source_url, length,
                f"第 {len(chapters) + 1} 个不同章节出现相同正文，疑似重复内容"
            )
        chapters.add(chapter)
