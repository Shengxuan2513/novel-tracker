"""Incremental updates that retry gaps and publish TXT/EPUB together."""
import asyncio
from pathlib import Path
import httpx
from core.book_document import Chapter, read_book, parse_document, defective, render_document
from core._update_checks import (
    UpdateValidator, output_paths, read_for_update, render_update, serial_catalog, validate_sequence,
)
from core.safe_publish import capture_states, publish_outputs
from core.formatters import EpubFormatter
from core.catalog_quality import identity, known_author
from core.universal_engine import UniversalNovelExtractor


def save_book(file_path, header, chapters, title, author, source_url, expected, *,
              complete=True, guard=None):
    paths = output_paths(file_path)
    validate_sequence(chapter.number for chapter in chapters)
    text = render_update(header, chapters, title, author, source_url, complete)
    with publish_outputs(paths, expected=expected) as staged:
        Path(staged[str(Path(paths[0]).resolve())]).write_text(text, encoding="utf-8")
        EpubFormatter.export(
            staged[str(Path(paths[1]).resolve())],
            {"title": title, "author": author, "complete": complete},
            [(index, chapter.title, chapter.body) for index, chapter in enumerate(chapters, 1)],
            source_url,
        )
        if guard:
            guard(title, author)
    return paths


class IncrementalNovelUpdater:
    def __init__(self, timeout=12.0, concurrency=15):
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("并发数必须大于零。")
        self.timeout = timeout
        self.concurrency = concurrency
        self.universal_engine = UniversalNovelExtractor(timeout=timeout, min_char_length=350)
        self.catalog_extractor = self.universal_engine.catalog_extractor

    def analyze_local_file(self, file_path):
        title, author, text = read_book(file_path)
        header, chapters = parse_document(text)
        validate_sequence(chapter.number for chapter in chapters)
        if author == "未知":
            cached = self.universal_engine.source_cache.get(title)
            if cached:
                author = cached.get("author", author)
        last = chapters[-1]
        base = text.rstrip()
        if defective(last.body) and len(chapters) > 1:
            last = chapters[-2]
            base = render_document(header, chapters[:-1]).rstrip()
        return title, author, float(last.number), last.title, base

    async def _catalog(self, title, custom_source_url, author=""):
        if custom_source_url:
            meta, chapters = await self.catalog_extractor.discover_catalog(custom_source_url)
            source_title = identity(meta.get("title"))
            authors = {known_author(author), known_author(meta.get("author"))} - {""}
            if (source_title not in ("", "未知小说", identity(title)) or len(authors) > 1):
                raise ValueError("指定书源的书名或作者与本地文件不一致，原文件未修改。")
            return custom_source_url, chapters

        async def log(message):
            print(message)

        _, chapters, source = await self.universal_engine.select_catalog(
            title, author if known_author(author) else "", log)
        return source, chapters

    async def update_book(self, file_path, custom_source_url=None, *, guard=None, catalog_provider=None):
        """Optional shelf checks run before the first request and after staging exports."""
        expected = capture_states(output_paths(file_path))
        title, author, header, chapters = read_for_update(file_path)
        if guard:
            guard(title, author)
        local = {chapter.number: chapter for chapter in chapters}
        first = min(local)
        if catalog_provider:
            source_url, catalog = await catalog_provider(title, author, local)
        else:
            source_url, catalog = await self._catalog(title, custom_source_url, author)
        entries = serial_catalog(catalog, local, require_anchor=bool(
            catalog and not custom_source_url and not known_author(author)))
        if not entries:
            print("❌ 未找到可按章号续更的有效目录，原文件未修改。")
            return False
        selected = {number: row for number, row in entries.items()
                    if number >= first and (number not in local or defective(local[number].body))}
        validate_sequence(sorted(local.keys() | selected.keys()))
        if not selected:
            unresolved = sorted(set(range(first, max(local) + 1)) - set(local)
                                | {number for number, chapter in local.items() if defective(chapter.body)})
            if unresolved:
                print(f"⚠️ 本地仍有缺失或残缺章节 {unresolved}，当前书源未提供对应正文；原文件未修改。")
                return False
            print("✅ 当前书源未发现需要补抓或新增的章节。")
            return True
        validator = UpdateValidator(local, selected)
        semaphore = asyncio.Semaphore(self.concurrency)
        successful, failures = {}, []
        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True,
                                    headers=self.universal_engine.headers) as client:
            pending = iter(selected.items())

            async def worker():
                for number, (index, chapter_title, url) in pending:
                    _, _, content = await self.universal_engine.fetch_single_chapter(
                        title, index, chapter_title, url, semaphore, persist=False, client=client,
                        book_author=author, validator=validator)
                    original = local.get(number)
                    if validator.accepts(chapter_title, content):
                        successful[number] = Chapter(number, original.title if original else chapter_title, content)
                    else:
                        failures.append(number)

            tasks = [asyncio.create_task(worker()) for _ in range(min(self.concurrency, len(selected)))]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        if not successful:
            print("❌ 未取得可安全替换或新增的章节，原文件未修改；下次执行会重试。")
            return False
        local.update(successful)
        merged = [local[number] for number in sorted(local)]
        validate_sequence(chapter.number for chapter in merged)
        missing = [number for number in range(first, max(local) + 1) if number not in local]
        remaining = sorted(set(failures + missing)
                           | {number for number, chapter in local.items() if defective(chapter.body)})
        save_book(file_path, header, merged, title, author, source_url, expected,
                  complete=not remaining, guard=guard)
        if remaining:
            print(f"⚠️ 部分完成：保存 {len(successful)} 章，仍缺失或不完整 {remaining}；下次续更会重试。")
            return False
        print(f"✅ 续更完成：保存 {len(successful)} 章，TXT/EPUB 已更新，旧版本保存在 .bak。")
        return True
