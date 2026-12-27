"""
Universal Novel Extractor and Pipeline Orchestrator with Self-Healing Architecture.
Coordinates URL classification, heuristic and rule-based catalog discovery, candidate discovery,
search redirect decryption, deep-water pre-fetch probing, parallel chapter fetching,
chapter-level chunked storage, incremental updates, multi-source stitching,
and EPUB/TXT/JSON formatting.
"""

import asyncio
from collections import Counter
from functools import partial
import inspect
import os
import re
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

import httpx
from core.catalog_search import collect_by_host, find_catalog_candidates

from core.url_classifier import URLClassifier, InputType
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.chain_crawler import ChainedChapterCrawler
from core.rule_extractor import DualTrackExtractor
from core.pipeline import RegexCleaningPipeline
from core.fallback_router import FallbackRouter
from core.formatters import TxtFormatter, JsonFormatter, EpubFormatter
from core.source_cache import SourceCache
from core.redirect_resolver import RedirectResolver
from core.chapter_storage import ChapterStorage
from core.chapter_fetcher import fetch_complete_chapter
from core.chapter_workers import run_chapter_workers
from core.safe_publish import capture_states, publish_async
from pathlib import Path
from core.paths import downloads_dir
from core.export_guard import check_existing_exports, missing_format_warning
from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import BookIdentityConflict, DataIncompleteError
from core.catalog_quality import assess_catalog, catalog_rank, known_author, matches_book
from core.text_quality import is_invalid_body, visible_length


class UniversalNovelExtractor:
    def __init__(
        self,
        output_dir: Optional[str] = None,
        concurrency: int = 12,
        timeout: float = 10.0,
        min_char_length: int = 400
    ):
        self.output_dir = output_dir or downloads_dir()
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("并发数必须是正整数。")
        self.concurrency = concurrency
        self.timeout = timeout
        self.classifier = URLClassifier(timeout=timeout)
        self.catalog_extractor = HeuristicCatalogExtractor(timeout=timeout)
        self.chain_crawler = ChainedChapterCrawler(timeout=timeout, min_char_length=min_char_length)
        self.extractor = DualTrackExtractor()
        self.pipeline = RegexCleaningPipeline(min_char_length=min_char_length)
        self.router = FallbackRouter(timeout=timeout, min_char_length=min_char_length)
        self.source_cache = SourceCache()
        self.resolver = RedirectResolver(timeout=timeout)
        self.storage = ChapterStorage()
        self.headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }
        os.makedirs(self.output_dir, exist_ok=True)

    async def find_authentic_catalog_candidates(self, book_name: str) -> List[str]:
        """Discover candidate catalogs with one bounded request pool."""
        return await find_catalog_candidates(
            book_name, resolver=self.resolver, headers=self.headers,
            timeout=self.timeout, concurrency=self.concurrency)

    async def probe_catalog_usability(
        self,
        novel_name: str,
        catalog_url: str,
        chap_list: List[Tuple[int, str, str, float]],
        author: str = ""
    ) -> bool:
        """Sample this catalog alone; fallback success must not qualify a broken source."""
        if not chap_list:
            return False
        positions = sorted({0, len(chap_list) // 2, len(chap_list) - 1})
        gate = asyncio.Semaphore(self.concurrency)
        async with httpx.AsyncClient(
            headers=self.headers, timeout=self.timeout, follow_redirects=True
        ) as client:
            async def sample(position):
                _, title, url, _ = chap_list[position]
                try:
                    async with gate:
                        body = await fetch_complete_chapter(
                            client, url, title, self.extractor, min_chars=self.pipeline.min_char_length,
                            expected_book={"title": novel_name, "author": author})
                    if not is_invalid_body(body) and visible_length(body) >= self.pipeline.min_char_length:
                        return re.sub(r"\s+", "", body)
                except DataIncompleteError as error:
                    if isinstance(error.__cause__, BookIdentityConflict):
                        return error
                except Exception:
                    return None

            samples = await asyncio.gather(*(sample(i) for i in positions))
        if any(isinstance(body, DataIncompleteError) for body in samples):
            return False
        valid = {body for body in samples if body}
        return len(valid) >= min(2, len(positions))

    async def select_catalog(self, name, author, log):
        """Verify metadata before fetching bodies. Keep ambiguous names out of the cache."""
        cached = self.source_cache.get(name) or {}
        expected_author = author if known_author(author) else cached.get("author", "")
        cached_url = cached.get("catalog_url")
        checked = set()
        failures = Counter()

        async def inspect(url):
            meta, rows = await self.catalog_extractor.discover_catalog(url)
            if not rows:
                failures["无有效目录"] += 1
            elif not matches_book(meta, name, expected_author):
                failures["书名或作者不符"] += 1
            elif len(rows) < cached_size:
                failures["短于历史目录"] += 1
            elif not await self.probe_catalog_usability(name, url, rows, meta.get("author", "")):
                failures["正文抽样未通过"] += 1
            else:
                return meta, rows, url
            return None

        async def verify(candidates, budget):
            jobs = []
            for url in candidates:
                if url in checked:
                    continue
                checked.add(url)
                try:
                    host = urllib.parse.urlsplit(url).hostname or "未知站点"
                except ValueError:
                    failures["目录网址无效"] += 1
                    continue
                jobs.append((host, partial(inspect, url)))
            # Each catalog can sample three chapters. Share one time limit across
            # hosts and preserve search order when equally good sources finish late.
            limit = max(1, min(3, self.concurrency // 3))
            deadline = asyncio.get_running_loop().time() + budget
            items = await collect_by_host(jobs, limit, deadline, failures)
            return [item for item in items if item]

        # Do not accept a shorter snapshot as a healthy refresh.
        cached_size = cached.get("total_chapters", 0)
        if type(cached_size) is not int or cached_size < 0:
            cached_size = 0
        if known_author(author) and known_author(cached.get("author")) != known_author(author):
            cached_size = 0
            cached_url = None
        if cached_url and cached.get("status") == "healthy":
            hits = await verify([cached_url], 3 * self.timeout)
            if hits and assess_catalog(hits[0][1]).continuous:
                await log(f"已核对历史书源，共 {len(hits[0][1])} 章。")
                return hits[0]

        await log(f"正在查找《{name}》的目录并核对书名、作者和正文。")
        urls = await self.find_authentic_catalog_candidates(name)
        choices = await verify(urls[:25], 6 * self.timeout)
        if failures:
            await log("目录核对结果：" + "，".join(
                f"{reason} × {count}" for reason, count in sorted(failures.items())))
        authors = {known_author(meta.get("author")) for meta, _, _ in choices}
        if len(authors - {""}) > 1:
            raise ValueError("发现多位作者的同名作品，请填写作者或指定目录网址。")
        if authors - {""} and "" in authors:
            choices = [item for item in choices if known_author(item[0].get("author"))]
            await log("已排除无法核对作者的同名目录。")
        if not choices:
            await log("未找到身份和章节数量均可核实的目录，请核对书名、作者或指定目录网址。")
            return {}, [], ""
        best = max(choices, key=lambda item: catalog_rank(item[0], item[1]))
        await log(f"可用目录 {len(choices)} 个，已选 {len(best[1])} 章的目录。")
        return best

    async def fetch_single_chapter(
        self, novel_name, chap_index, chap_title, chap_url, semaphore,
        log_callback=None, persist=True, client=None, book_author="", validator=None
    ):
        """Use the same complete-chapter reader for downloads, updates and repair."""
        async with semaphore:
            # A supplied task validator already includes the validated cache snapshot.
            if validator is None and persist and known_author(book_author):
                cached = self.storage.get_chapter(novel_name, chap_index, book_author)
                if cached and self.storage.reusable(cached, chap_url, chap_title, self.pipeline.min_char_length):
                    return (chap_index, cached.get("title", chap_title), cached["content"])
            validator = validator or self.pipeline.validator
            own_client = client is None
            c = client or httpx.AsyncClient(headers=self.headers, timeout=self.timeout, follow_redirects=True)
            try:
                content = None
                expected_title = "" if novel_name.startswith(("http://", "https://")) else novel_name
                source = chap_url
                for attempt in range(3):
                    try:
                        content = await fetch_complete_chapter(
                            c, chap_url, chap_title, self.extractor,
                            min_chars=self.pipeline.min_char_length,
                            expected_book={"title": expected_title, "author": book_author})
                        validator.validate_and_record(chap_title, content, chap_url)
                        break
                    except Exception:
                        content = None
                        if attempt < 2:
                            await asyncio.sleep(0.3 * (attempt + 1))
                if content is None:
                    try:
                        content, source = await self.router.fallback_route(
                            novel_name=novel_name, chapter_title=chap_title,
                            author=book_author, client=c, extractor=self.extractor,
                            validator=validator)
                    except Exception:
                        content = None
                if content is not None:
                    if persist:
                        self.storage.save_chapter(
                            book_name=novel_name, index=chap_index, title=chap_title,
                            content=content, url=source,
                            source_domain=urllib.parse.urlparse(source).netloc, complete=True, author=book_author)
                    if log_callback:
                        await log_callback(f"  ✓ [{chap_index}] 提取完整: {chap_title[:20]}")
                    return (chap_index, chap_title, content)
            finally:
                if own_client:
                    await c.aclose()
            return (chap_index, chap_title, f"【本章《{chap_title}》抓取异常或分页不完整，暂缺】")

    async def _load_cached_chapters(self, name, author, chapters, validator):
        """Overlap small disk reads and always compare fingerprints in catalog order."""
        def read_group(group):
            hits = []
            for index, title, url, number in group:
                row = self.storage.get_chapter(name, index, author)
                if self.storage.reusable(row, url, title, self.pipeline.min_char_length, number):
                    hits.append((index, title, url, row["content"]))
            return hits

        loop = asyncio.get_running_loop()
        cached = {}
        # Bound pending reads even for very large catalogs. A cancelled batch
        # cannot mutate the validator or publish results from a worker thread.
        for start in range(0, len(chapters), 32):
            batch = chapters[start:start + 32]
            groups = await asyncio.gather(*(
                loop.run_in_executor(None, read_group, batch[i:i + 8])
                for i in range(0, len(batch), 8)
            ))
            for group in groups:
                for index, title, url, content in group:
                    try:
                        validator.validate_and_record(title, content, url)
                    except DataIncompleteError:
                        continue
                    cached[index] = (index, title, content)
        return cached

    @staticmethod
    async def _failed_chapters(chapters):
        failed = []
        for i, (idx, title, content) in enumerate(chapters):
            if i and i % 32 == 0:
                await asyncio.sleep(0)
            if is_invalid_body(content):
                failed.append((i, idx, title))
        return failed

    async def audit_and_heal_chapters(
        self,
        novel_name: str,
        chapters_data: List[Tuple[int, str, str]],
        semaphore: asyncio.Semaphore,
        log_callback: Optional[callable] = None,
        book_author: str = "",
        chapter_urls=None,
        validator=None
    ) -> Tuple[List[Tuple[int, str, str]], float]:
        """
        Audits chapters_data for missing/incomplete chapters and triggers targeted cross-source fallback healing.
        """
        if not chapters_data:
            return [], 1.0

        failed_items = await self._failed_chapters(chapters_data)
        defect_rate = len(failed_items) / len(chapters_data)
        if not failed_items:
            return chapters_data, 0.0

        if log_callback:
            await log_callback(f"\n🩺 [差额审计] 发现 {len(failed_items)} 章正文缺失 (缺失率 {defect_rate*100:.1f}%)，启动第二轮镜像差额定向自愈...")

        async with httpx.AsyncClient(headers=self.headers, timeout=self.timeout,
                                     follow_redirects=True) as client:
            async def heal_one(item):
                arr_idx, c_idx, c_title = item
                url = (chapter_urls or {}).get(c_idx)
                if not url:
                    return
                _, _, content = await self.fetch_single_chapter(
                    novel_name, c_idx, c_title, url, semaphore, persist=True, book_author=book_author,
                    validator=validator, client=client)
                if not is_invalid_body(content):
                    chapters_data[arr_idx] = (c_idx, c_title, content)

            await run_chapter_workers(failed_items, self.concurrency, heal_one)

        remaining_failed = sum(is_invalid_body(chapters_data[i][2]) for i, _, _ in failed_items)
        final_defect_rate = remaining_failed / len(chapters_data)
        if log_callback:
            recovered = len(failed_items) - remaining_failed
            await log_callback(f"🏁 [自愈完成] 成功补齐 {recovered}/{len(failed_items)} 章，最终缺失率: {final_defect_rate*100:.1f}%")

        return chapters_data, final_defect_rate

    async def extract(
        self,
        input_target: str,
        formats: Optional[List[str]] = None,
        start_chapter: int = 1,
        limit_chapters: Optional[int] = None,
        custom_output_dir: Optional[str] = None,
        log_callback: Optional[callable] = None,
        author: str = "",
        refresh_chapters: bool = False
    ) -> Dict[str, str]:
        """
        Main entry point for universal novel extraction with incremental caching and multi-source stitching.
        """
        if type(refresh_chapters) is not bool:
            raise ValueError("重新获取正文应为布尔值。")
        if not isinstance(input_target, str) or not input_target.strip():
            raise ValueError("请输入书名或网址。")
        if not isinstance(author, str) or len(author) > 100:
            raise ValueError("作者应为不超过 100 字的文本。")
        author = author.strip() if known_author(author) else ""
        input_target = input_target.strip()
        if formats is None:
            formats = ["epub", "txt"]
        if not isinstance(formats, list) or not formats or any(fmt not in ("txt", "epub", "json", "all") for fmt in formats):
            raise ValueError("请选择 txt、epub、json 或 all 导出格式。")
        if "all" in formats:
            formats = ["txt", "epub", "json"]
        if type(start_chapter) is not int or start_chapter < 1 or (limit_chapters is not None and (type(limit_chapters) is not int or limit_chapters < 1)):
            raise ValueError("起始章节和章节数量必须是正整数。")

        out_dir = custom_output_dir or self.output_dir
        os.makedirs(out_dir, exist_ok=True)

        async def _log(msg: str):
            print(msg, flush=True)
            if log_callback:
                try:
                    outcome = log_callback(msg)
                    if inspect.isawaitable(outcome):
                        await outcome
                except Exception:
                    pass

        await _log("=" * 65)
        await _log("🌐 【UniversalNovelExtractor 通用小说提取器 2.0】启动")
        await _log(f"🎯 目标输入: {input_target}")
        await _log("=" * 65)

        initial_states = capture_states([os.path.join(out_dir, name) for name in os.listdir(out_dir)
                                         if os.path.isfile(os.path.join(out_dir, name))])
        start_time = time.time()
        input_type, meta_info = await self.classifier.classify(input_target)
        await _log(f"🔍 [Classifier] 识别输入类型: [{input_type.value.upper()}]")

        book_meta = {"title": "未知小说", "author": "未知"}
        chapters_data: List[Tuple[int, str, str]] = []
        source_url = meta_info.get("url", input_target) if input_type != InputType.BOOK_NAME else ""
        chap_list = []

        # Case 1: Pure Book Name -> Multi-engine Candidate Discovery
        if input_type == InputType.BOOK_NAME:
            book_name = meta_info.get("book_name", input_target)
            book_meta, chap_list, source_url = await self.select_catalog(book_name, author, _log)
            if not chap_list:
                return {}

        # Case 2: Catalog Page or Book Detail Page -> Heuristic Catalog Extraction
        elif input_type in (InputType.CATALOG_PAGE, InputType.BOOK_DETAIL_PAGE):
            await _log(f"📖 [Catalog] 正在扫描全书目录与分页结构...")
            book_meta, chap_list = await self.catalog_extractor.discover_catalog(
                source_url,
                html_preset=meta_info.get("html")
            )
            if not chap_list:
                await _log(f"\n❌ 该页面未能识别为有效的小说章节目录。")
                return {}

        # Case 3: Single Chapter Page -> Chained Crawler
        elif input_type == InputType.CHAPTER_PAGE:
            await _log(f"🔗 [Chain] 正在沿单章阅读页链式拓扑追溯...")
            book_meta, chapters_data = await self.chain_crawler.crawl_chain(
                source_url,
                html_preset=meta_info.get("html"),
                start_chapter=start_chapter,
                max_chapters=limit_chapters,
                log_callback=_log
            )
            if book_meta.get("stop_reason"):
                await _log(f"⚠️ {book_meta['stop_reason']}")

        if input_type == InputType.UNKNOWN_URL:
            await _log("❌ 页面无法读取，请核对网址和访问状态。")
            return {}
        if author and known_author(book_meta.get("author")) != known_author(author):
            raise ValueError("无法核对指定作者，未写入文件。")

        # Per-run status must not leak into metadata reused by a source.
        book_meta = dict(book_meta)

        # Fetch chapters with ChapterStorage incremental caching
        if chap_list:
            novel_name_for_tasks = book_meta.get("title") or input_target
            book_author = book_meta.get("author", "")
            target_chaps = [c for c in chap_list if c[0] >= start_chapter]
            if limit_chapters:
                target_chaps = target_chaps[:limit_chapters]

            # Only read requested chapters. Use the exact rows that were validated.
            validator = ContentFingerprintValidator(min_char_length=self.pipeline.min_char_length)
            cached = {}
            if refresh_chapters:
                await _log("正在重新获取所选正文，跳过已有章节缓存。")
            elif known_author(book_author):
                cached = await self._load_cached_chapters(
                    novel_name_for_tasks, book_author, target_chaps, validator)
            needed_chaps = [c for c in target_chaps if c[0] not in cached]

            if cached:
                hit_count = len(target_chaps) - len(needed_chaps)
                await _log(f"⚡ [增量命中] 本地已命中 {hit_count}/{len(target_chaps)} 章独立分片，仅需增量拉取 {len(needed_chaps)} 章！")
            else:
                await _log(f"📚 共锁定 {len(target_chaps)} 个正文章节，准备并发采集...")

            semaphore = asyncio.Semaphore(self.concurrency)
            fetched_results = []
            if needed_chaps:
                async with httpx.AsyncClient(
                    headers=self.headers,
                    timeout=self.timeout,
                    follow_redirects=True,
                    limits=httpx.Limits(max_connections=35, max_keepalive_connections=25)
                ) as shared_client:
                    total = len(needed_chaps)

                    async def collect(item):
                        idx, title, url, _ = item
                        res = await self.fetch_single_chapter(
                            novel_name_for_tasks, idx, title, url, semaphore, client=shared_client,
                            book_author=book_author, validator=validator)
                        fetched_results.append(res)
                        completed = len(fetched_results)
                        if completed % 10 == 0 or completed == total:
                            pct = completed / total * 100
                            await _log(f"📥 增量进度: [{completed}/{total}] {pct:.1f}% ({res[1][:15]}...)")

                    await run_chapter_workers(needed_chaps, self.concurrency, collect)

            # Failed placeholders remain visible, without becoming complete cache entries.
            cached.update({row[0]: row for row in fetched_results})
            chapters_data = [cached.get(index, (index, title, "【暂缺】"))
                             for index, title, url, number in target_chaps]

            # Audit & Self-Healing Gap Filling
            chapters_data, defect_rate = await self.audit_and_heal_chapters(
                novel_name=novel_name_for_tasks,
                chapters_data=chapters_data,
                semaphore=semaphore,
                log_callback=_log,
                book_author=book_author,
                chapter_urls={row[0]: row[2] for row in target_chaps}, validator=validator
            )

            # Validate the actual assembled rows, including cached and recovered ones.
            final_check = ContentFingerprintValidator(min_char_length=self.pipeline.min_char_length)
            for position, (idx, title, body) in enumerate(chapters_data):
                if position % 32 == 0:
                    await asyncio.sleep(0)
                try:
                    final_check.validate_and_record(title, body)
                except DataIncompleteError:
                    if not is_invalid_body(body):
                        chapters_data[position] = (idx, title, "【暂缺】")
            quality = assess_catalog(target_chaps, require_start=start_chapter == 1 and limit_chapters is None)
            if not quality.continuous:
                book_meta["stop_reason"] = f"目录有 {quality.missing} 个缺号，{quality.repeated} 个重复章号"

        if not chapters_data:
            await _log("\n❌ 未能提取到任何有效章节正文。")
            return {}

        await _log(f"\n💾 采集完毕 (共 {len(chapters_data)} 章)，正在导出指定格式...")
        results = {}

        book_title = book_meta.get("title") or "未命名小说"
        author = book_meta.get("author") or "未知"

        safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", book_title).rstrip(". ") or "未命名小说"
        # A chain starting at an arbitrary chapter can never prove full coverage.
        suffix = "（单章接续）" if input_type == InputType.CHAPTER_PAGE else ""
        if start_chapter > 1 or limit_chapters is not None:
            last_index = max(row[0] for row in chapters_data)
            suffix += f"（章节范围{start_chapter}-{last_index}）"
        failed = await self._failed_chapters(chapters_data)
        partial = bool(failed or book_meta.get("stop_reason"))
        if partial:
            suffix += "（未完整）"
            book_meta["complete"] = False
            reason = book_meta.get("stop_reason") or ""
            if failed:
                positions = "、".join(str(idx) for _, idx, _ in failed[:10])
                if len(failed) > 10:
                    positions += " 等"
                missing = f"仍有 {len(failed)} 章暂缺（目录位置 {positions}）"
                reason = f"{reason}。{missing}" if reason else missing
                book_meta["stop_reason"] = reason
            await _log(f"⚠️ 部分完成：{reason}，未覆盖已有完整版本。")
        if len(failed) == len(chapters_data):
            await _log("❌ 未取得有效正文，已有文件未修改。")
            return {}
        exporters = {"txt": TxtFormatter, "json": JsonFormatter, "epub": EpubFormatter}
        targets = {fmt: str(Path(out_dir, f"《{safe_title}》{suffix}.{fmt}").resolve())
                   for fmt in exporters if fmt in formats}
        if not targets:
            raise ValueError("请至少选择一种有效导出格式。")

        def write_exports(staged):
            check_existing_exports(targets.values(), book_title, author, len(chapters_data),
                                   chapter_titles=[row[1] for row in chapters_data])
            for fmt, path in targets.items():
                exporters[fmt].export(staged[path], book_meta, chapters_data, source_url)

        expected = {path: initial_states.get(path) for path in targets.values()}
        await publish_async(list(targets.values()), expected, write_exports)
        # Do not replace a good source after a partial task or rejected publication.
        if (chap_list and source_url and not partial and start_chapter == 1
                and limit_chapters is None and book_meta.get("title")):
            self.source_cache.set(
                book_name=novel_name_for_tasks, catalog_url=source_url,
                total_chapters=len(chap_list), last_chapter_title=chap_list[-1][1],
                author=book_author or "未知", success_rate=(1.0 - defect_rate) * 100.0,
                status="healthy" if defect_rate < 0.2 else "degraded",
            )
        warning = missing_format_warning(targets.values())
        if warning:
            await _log(f"⚠️ {warning}")
        results.update(targets)
        for fmt, path in targets.items():
            await _log(f"  ✓ [{fmt.upper()} 导出成功] -> {path}")

        elapsed = time.time() - start_time
        status = "⚠️ 提取部分完成，结果已另存" if partial else "✅ 提取完成"
        await _log(f"\n{status}，耗时 {elapsed:.2f} 秒。\n")
        return results
