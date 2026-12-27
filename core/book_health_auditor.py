"""Audit local chapters and insert missing chapters before safe publication."""
import asyncio
import httpx
from core._update_checks import (
    UpdateValidator, output_paths, read_for_update, serial_catalog, validate_sequence, within_export_range,
)
from core.catalog_quality import identity, known_author
from core.chapter_workers import run_chapter_workers
from core.book_document import Chapter, read_book, parse_document, defective
from core.safe_publish import capture_states
from core.incremental_updater import IncrementalNovelUpdater, save_book


class NovelHealthAuditor:
    def __init__(self, min_char_threshold=350, concurrency=3):
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("并发数必须是正整数。")
        self.min_char_threshold = min_char_threshold
        self.concurrency = concurrency

    def _defects(self, chapters):
        validate_sequence(chapter.number for chapter in chapters)
        defects = []
        for index, chapter in enumerate(chapters):
            if index:
                previous = chapters[index - 1].number
                for number in range(previous + 1, chapter.number):
                    defects.append({"type": "GAP_MISSING", "index": index,
                                    "chapter_num": number, "title": f"第{number}章",
                                    "reason": f"缺失第 {number} 章"})
            if defective(chapter.body, self.min_char_threshold):
                defects.append({"type": "CONTENT_DEFECT", "index": index,
                                "chapter_num": chapter.number, "title": chapter.title,
                                "reason": "正文过短、残缺或包含导流/污染内容"})
        return defects

    def audit_file(self, file_path):
        title, author, text = read_book(file_path)
        _, chapters = parse_document(text)
        return self._defects(chapters), title, author, text

    async def repair_file(self, file_path, source_url=None, *, expected_title=None):
        expected = capture_states(output_paths(file_path))
        title, author, header, chapters = read_for_update(file_path)
        if expected_title and identity(expected_title) != identity(title):
            raise ValueError("指定书名与本地文件不符，原文件未修改。")
        defects = self._defects(chapters)
        if not defects:
            print("✅ 未发现质量缺陷，原文件未修改。")
            return {"repaired": 0, "remaining": 0}
        local = {chapter.number: chapter for chapter in chapters}
        updater = IncrementalNovelUpdater(concurrency=self.concurrency)
        updater.universal_engine.pipeline.min_char_length = self.min_char_threshold
        selected_url, catalog = await updater._catalog(title, source_url, author)
        targets = serial_catalog(catalog, local, require_anchor=bool(
            catalog and not source_url and not known_author(author)))
        targets = within_export_range(file_path, targets, local)
        validator = UpdateValidator(local, targets, self.min_char_threshold)
        repaired = 0
        semaphore = asyncio.Semaphore(updater.concurrency)
        async with httpx.AsyncClient(timeout=updater.timeout, follow_redirects=True,
                                    headers=updater.universal_engine.headers) as client:
            async def repair(defect):
                nonlocal repaired
                number = defect["chapter_num"]
                if number not in targets:
                    print(f"⚠️ 当前书源未收录第 {number} 章，保留原内容。")
                    return
                index, chapter_title, url = targets[number]
                _, _, body = await updater.universal_engine.fetch_single_chapter(
                    title, index, chapter_title, url, semaphore, persist=False, client=client,
                    book_author=author, validator=validator)
                original = local.get(number)
                if validator.accepts(chapter_title, body):
                    local[number] = Chapter(number, original.title if original else chapter_title, body)
                    repaired += 1
                else:
                    print(f"⚠️ 第 {number} 章未取得完整且匹配的正文，保留原内容。")

            await run_chapter_workers(defects, self.concurrency, repair)
        remaining = len(defects)
        if repaired:
            merged = [local[number] for number in sorted(local)]
            remaining = len(self._defects(merged))
            save_book(file_path, header, merged, title, author, selected_url, expected, complete=not remaining)
        print(f"{'✅' if remaining == 0 else '⚠️'} 修复 {repaired} 处，剩余 {remaining} 处"
              + ("；未完成部分可再次执行修复。" if remaining else "；TXT/EPUB 已同步更新。"))
        return {"repaired": repaired, "remaining": remaining}
