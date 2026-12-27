"""Legacy gap repair entry point using the same checks and backups as audit --fix."""
from pathlib import Path
import re
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cli import main as run_cli
from core.book_document import parse_document
from core.book_health_auditor import NovelHealthAuditor
from core.catalog_quality import identity
from core.exceptions import SourceExhaustedError
from core.fallback_router import FallbackRouter


class DeepFallbackRouter(FallbackRouter):
    """Retain the older script API while validating search results in core."""

    def __init__(self, timeout=8.0, min_char_length=300):
        super().__init__(timeout=timeout, min_char_length=min_char_length)

    def clean_query_title(self, raw_title: str) -> str:
        """Strips redundant chapter numbers and brackets for high search recall."""
        # Strip all chapter numbers (e.g. 第336章 第332章 -> empty prefix)
        t = re.sub(r'第\s*[0-9零一二两三四五六七八九十百千万]+\s*[章节回集卷篇节]', '', raw_title)
        # Strip brackets
        t = re.sub(r'[\(（\[【].*?[\)）\]】]', '', t)
        # Strip trailing noise
        t = re.sub(r'(?:求月票|求推荐票|求追读|感谢.*?盟主|还月票贷.*|打赏).*$', '', t)
        return t.strip()

    async def search_candidates_top10(self, novel_name, chapter_title):
        query = self.build_search_query(novel_name, chapter_title)
        return (await self.search_candidates(query))[:10]

    async def recover_chapter(self, novel_name, chapter_title):
        try:
            return await self.fallback_route(novel_name, chapter_title, max_retries=10)
        except SourceExhaustedError:
            return None


class NovelGapFiller:
    """Read the actual book identity and validate any caller-supplied name."""

    def __init__(self, file_path, novel_name=None, concurrency=8):
        self.file_path = file_path
        self.novel_name = novel_name
        self.concurrency = concurrency
        self.auditor = NovelHealthAuditor(min_char_threshold=300, concurrency=concurrency)

    def identify_failed_chapters(self):
        defects, name, _, content = self.auditor.audit_file(self.file_path)
        if self.novel_name and identity(self.novel_name) != identity(name):
            raise ValueError("指定书名与本地文件不符，原文件未修改。")
        _, chapters = parse_document(content)
        items = []
        for defect in defects:
            index = defect["index"]
            chapter = chapters[index] if defect["type"] == "CONTENT_DEFECT" else None
            items.append({
                "block_index": index,
                "title": defect["title"],
                "raw_block": chapter.title + "\n\n" + chapter.body if chapter else "",
                "current_len": len(chapter.body) if chapter else 0,
            })
        return content, items

    async def run_repair(self):
        return await self.auditor.repair_file(self.file_path, expected_title=self.novel_name)


def main():
    return run_cli(["audit", "--fix", "--threshold", "300", *sys.argv[1:]])


if __name__ == "__main__":
    main()
