"""
Universal Novel Extractor and Pipeline Orchestrator with Self-Healing Architecture.
Coordinates URL classification, heuristic and rule-based catalog discovery, candidate discovery,
search redirect decryption, deep-water pre-fetch probing, parallel chapter fetching,
chapter-level chunked storage, incremental updates, multi-source stitching,
and EPUB/TXT/JSON formatting.
"""

import asyncio
import os
import re
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from core.url_classifier import URLClassifier, InputType
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.chain_crawler import ChainedChapterCrawler
from core.rule_extractor import DualTrackExtractor
from core.pipeline import RegexCleaningPipeline
from core.fallback_router import FallbackRouter, DomainStrategy
from core.formatters import TxtFormatter, JsonFormatter, EpubFormatter
from core.source_cache import SourceCache
from core.redirect_resolver import RedirectResolver
from core.chapter_storage import ChapterStorage
from core.chapter_fetcher import fetch_complete_chapter
from core.safe_publish import capture_states, publish_outputs
from pathlib import Path
from core.paths import downloads_dir
from core.export_guard import check_existing_exports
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
        """
        Searches across DirectSiteSearchHub, SourceManager, and multi-engine SERP,
        decrypts search redirects, and applies domain strategy filtering.
        """
        raw_candidates: List[str] = []

        # 1. First priority: Direct novel site search endpoints
        try:
            from core.direct_site_search import DirectSiteSearchHub
            hub = DirectSiteSearchHub(timeout=self.timeout)
            direct_hits = await hub.search_all_direct_sites(book_name)
            for url in direct_hits:
                if url and url not in raw_candidates:
                    raw_candidates.append(url)
        except Exception:
            pass

        # 2. Second priority: Multi-source search manager
        try:
            from sources.manager import SourceManager
            sm = SourceManager(timeout=self.timeout)
            _, all_res = await sm.search_novel(book_name)
            for r in all_res:
                if r.book_url and r.book_url not in raw_candidates:
                    raw_candidates.append(r.book_url)
                if r.latest_chapter_url and r.latest_chapter_url not in raw_candidates:
                    raw_candidates.append(r.latest_chapter_url)
        except Exception:
            pass

        # 3. Third priority: Multi-Engine Fallback SERP search
        search_queries = [
            f"{book_name} 目录",
            f"{book_name} 最新章节",
            f"{book_name} 笔趣阁 目录",
            f"{book_name} 章节列表"
        ]

        async with httpx.AsyncClient(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=True,
            verify=False
        ) as client:
            for q in search_queries:
                encoded_q = urllib.parse.quote(q)

                # 360 Search endpoint
                try:
                    so_url = f"https://www.so.com/s?q={encoded_q}"
                    resp = await client.get(so_url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for a in soup.select(".res-list h3 a"):
                            j_url = a.get("href", "")
                            if j_url and j_url not in raw_candidates:
                                raw_candidates.append(j_url)
                except Exception:
                    pass

                # Baidu search endpoint
                try:
                    baidu_url = f"https://www.baidu.com/s?wd={encoded_q}&rn=10"
                    resp = await client.get(baidu_url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for a in soup.select(".result h3 a, .c-container h3 a"):
                            href = a.get("href", "")
                            if href and href.startswith("http") and href not in raw_candidates:
                                raw_candidates.append(href)
                except Exception:
                    pass

                # DuckDuckGo HTML endpoint
                try:
                    url = f"https://html.duckduckgo.com/html/?q={encoded_q}"
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for a in soup.select(".results .result__url"):
                            href = a.get_text(strip=True)
                            if not href.startswith("http"):
                                href = f"https://{href}"
                            if href not in raw_candidates:
                                raw_candidates.append(href)
                except Exception:
                    pass

                # Bing search endpoint
                try:
                    bing_url = f"https://cn.bing.com/search?q={encoded_q}&setlang=zh-Hans"
                    resp = await client.get(bing_url)
                    if resp.status_code == 200:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        for a in soup.select("#b_results .b_algo h2 a[href]"):
                            href = a["href"].strip()
                            if href.startswith("http") and href not in raw_candidates:
                                raw_candidates.append(href)
                except Exception:
                    pass

        # Phase 1: Decrypt and resolve all search engine redirect links before blacklisting
        resolved_candidates = await self.resolver.resolve_all(raw_candidates, concurrency=12)

        # Apply domain strategy filtering and scoring on canonical URLs
        return DomainStrategy.filter_and_sort_candidates(resolved_candidates)

    async def probe_catalog_usability(
        self,
        novel_name: str,
        catalog_url: str,
        chap_list: List[Tuple[int, str, str, float]]
    ) -> bool:
        """Sample this catalog alone; fallback success must not qualify a broken source."""
        if not chap_list:
            return False
        positions = sorted({0, len(chap_list) // 2, len(chap_list) - 1})
        async with httpx.AsyncClient(
            headers=self.headers, timeout=self.timeout, follow_redirects=True
        ) as client:
            async def sample(position):
                _, title, url, _ = chap_list[position]
                try:
                    body = await fetch_complete_chapter(
                        client, url, title, self.extractor, min_chars=self.pipeline.min_char_length,
                        expected_book={"title": novel_name})
                    if not is_invalid_body(body) and visible_length(body) >= self.pipeline.min_char_length:
                        return re.sub(r"\s+", "", body)
                except Exception:
                    return None

            samples = await asyncio.gather(*(sample(i) for i in positions))
        valid = {body for body in samples if body}
        return len(valid) >= min(2, len(positions))

    async def select_catalog(self, name, author, log):
        """Verify metadata before fetching bodies. Keep ambiguous names out of the cache."""
        cached = self.source_cache.get(name) or {}
        expected_author = author if known_author(author) else cached.get("author", "")
        cached_url = cached.get("catalog_url")
        checked = set()

        async def inspect(url):
            checked.add(url)
            try:
                meta, rows = await self.catalog_extractor.discover_catalog(url)
                if not rows or not matches_book(meta, name, expected_author):
                    return None
                if not await self.probe_catalog_usability(name, url, rows):
                    return None
                return meta, rows, url
            except Exception as error:
                await log(f"跳过无法核实的目录（{type(error).__name__}）")
                return None

        # Do not accept a shorter snapshot as a healthy refresh.
        cached_size = cached.get("total_chapters", 0)
        if type(cached_size) is not int or cached_size < 0:
            cached_size = 0
        if known_author(author) and known_author(cached.get("author")) != known_author(author):
            cached_size = 0
            cached_url = None
        if cached_url and cached.get("status") == "healthy":
            hit = await inspect(cached_url)
            if hit and len(hit[1]) >= cached_size and assess_catalog(hit[1]).continuous:
                await log(f"已核对历史书源，共 {len(hit[1])} 章。")
                return hit

        await log(f"正在查找《{name}》的目录并核对书名、作者和正文。")
        urls = await self.find_authentic_catalog_candidates(name)
        choices = []
        for url in urls[:25]:
            if url in checked:
                continue
            item = await inspect(url)
            if item and len(item[1]) >= cached_size:
                choices.append(item)
        authors = {known_author(meta.get("author")) for meta, _, _ in choices}
        if len(authors - {""}) > 1:
            raise ValueError("发现多位作者的同名作品，请填写作者或指定目录网址。")
        if not choices:
            await log("未找到身份和章节数量均可核实的目录，请核对书名、作者或指定目录网址。")
            return {}, [], ""
        best = max(choices, key=lambda item: catalog_rank(item[0], item[1]))
        await log(f"可用目录 {len(choices)} 个，已选 {len(best[1])} 章的目录。")
        return best

    async def fetch_single_chapter(
        self, novel_name, chap_index, chap_title, chap_url, semaphore,
        log_callback=None, persist=True, client=None, book_author=""
    ):
        """Use the same complete-chapter reader for downloads, updates and repair."""
        async with semaphore:
            if persist and book_author and book_author != "未知":
                cached = self.storage.get_chapter(novel_name, chap_index, book_author)
                if cached and self.storage.valid(cached, chap_title, self.pipeline.min_char_length):
                    return (chap_index, cached.get("title", chap_title), cached["content"])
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
                        self.pipeline.validator.validate_and_record(chap_title, content, chap_url)
                        break
                    except Exception:
                        content = None
                        if attempt < 2:
                            await asyncio.sleep(0.3 * (attempt + 1))
                if content is None:
                    try:
                        _, fallback_url = await self.router.fallback_route(
                            novel_name=novel_name, chapter_title=chap_title)
                        if fallback_url:
                            # First-page text alone is not proof of completeness.
                            content = await fetch_complete_chapter(
                                c, fallback_url, chap_title, self.extractor,
                                min_chars=self.pipeline.min_char_length,
                                expected_book={"title": expected_title, "author": book_author})
                            self.pipeline.validator.validate_and_record(chap_title, content, fallback_url)
                            source = fallback_url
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

    async def audit_and_heal_chapters(
        self,
        novel_name: str,
        chapters_data: List[Tuple[int, str, str]],
        semaphore: asyncio.Semaphore,
        log_callback: Optional[callable] = None,
        book_author: str = "",
        chapter_urls=None
    ) -> Tuple[List[Tuple[int, str, str]], float]:
        """
        Audits chapters_data for missing/incomplete chapters and triggers targeted cross-source fallback healing.
        """
        if not chapters_data:
            return [], 1.0

        failed_items = []
        for i, (idx, title, content) in enumerate(chapters_data):
            if is_invalid_body(content):
                failed_items.append((i, idx, title))

        defect_rate = len(failed_items) / len(chapters_data)
        if not failed_items:
            return chapters_data, 0.0

        if log_callback:
            await log_callback(f"\n🩺 [差额审计] 发现 {len(failed_items)} 章正文缺失 (缺失率 {defect_rate*100:.1f}%)，启动第二轮镜像差额定向自愈...")

        async def _heal_one(arr_idx: int, c_idx: int, c_title: str):
            url = (chapter_urls or {}).get(c_idx)
            if not url:
                return
            _, _, content = await self.fetch_single_chapter(
                novel_name, c_idx, c_title, url, semaphore, persist=True, book_author=book_author)
            if not is_invalid_body(content):
                chapters_data[arr_idx] = (c_idx, c_title, content)

        heal_tasks = [_heal_one(arr_idx, c_idx, c_title) for arr_idx, c_idx, c_title in failed_items]
        await asyncio.gather(*heal_tasks, return_exceptions=True)

        remaining_failed = sum(1 for _, _, content in chapters_data if is_invalid_body(content))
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
        author: str = ""
    ) -> Dict[str, str]:
        """
        Main entry point for universal novel extraction with incremental caching and multi-source stitching.
        """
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
                    if asyncio.iscoroutinefunction(log_callback):
                        await log_callback(msg)
                    else:
                        log_callback(msg)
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

        # Fetch chapters with ChapterStorage incremental caching
        if chap_list:
            novel_name_for_tasks = book_meta.get("title") or input_target
            book_author = book_meta.get("author", "")
            target_chaps = [c for c in chap_list if c[0] >= start_chapter]
            if limit_chapters:
                target_chaps = target_chaps[:limit_chapters]

            # Only read requested chapters. Use the exact rows that were validated.
            cached = {}
            if known_author(book_author):
                for index, title, url, number in target_chaps:
                    row = self.storage.get_chapter(novel_name_for_tasks, index, book_author)
                    if self.storage.valid(row, title, self.pipeline.min_char_length, number):
                        cached[index] = (index, title, row["content"])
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
                    tasks = [
                        self.fetch_single_chapter(novel_name_for_tasks, idx, title, url, semaphore, log_callback=None, persist=True, client=shared_client, book_author=book_author)
                        for idx, title, url, _ in needed_chaps
                    ]

                    completed = 0
                    total = len(tasks)
                    for coro in asyncio.as_completed(tasks):
                        res = await coro
                        fetched_results.append(res)
                        completed += 1
                        if completed % 10 == 0 or completed == total:
                            pct = completed / total * 100
                            await _log(f"📥 增量进度: [{completed}/{total}] {pct:.1f}% ({res[1][:15]}...)")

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
                chapter_urls={row[0]: row[2] for row in target_chaps}
            )

            quality = assess_catalog(target_chaps)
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
        failed = [row for row in chapters_data if is_invalid_body(row[2])]
        partial = bool(failed or book_meta.get("stop_reason"))
        if partial:
            suffix += "（未完整）"
            book_meta["complete"] = False
            reason = book_meta.get("stop_reason") or f"仍有 {len(failed)} 章暂缺"
            await _log(f"⚠️ 部分完成：{reason}，未覆盖已有完整版本。")
        if len(failed) == len(chapters_data):
            await _log("❌ 未取得有效正文，已有文件未修改。")
            return {}
        exporters = {"txt": TxtFormatter, "json": JsonFormatter, "epub": EpubFormatter}
        targets = {fmt: str(Path(out_dir, f"《{safe_title}》{suffix}.{fmt}").resolve())
                   for fmt in exporters if fmt in formats}
        if not targets:
            raise ValueError("请至少选择一种有效导出格式。")
        check_existing_exports(targets.values(), book_title, author, len(chapters_data))
        expected = {path: initial_states.get(path) for path in targets.values()}
        with publish_outputs(list(targets.values()), expected=expected) as staged:
            for fmt, path in targets.items():
                exporters[fmt].export(staged[path], book_meta, chapters_data, source_url)
        # Do not replace a good source after a partial task or rejected publication.
        if (chap_list and source_url and not partial and start_chapter == 1
                and limit_chapters is None and book_meta.get("title")):
            self.source_cache.set(
                book_name=novel_name_for_tasks, catalog_url=source_url,
                total_chapters=len(chap_list), last_chapter_title=chap_list[-1][1],
                author=book_author or "未知", success_rate=(1.0 - defect_rate) * 100.0,
                status="healthy" if defect_rate < 0.2 else "degraded",
            )
        results.update(targets)
        for fmt, path in targets.items():
            await _log(f"  ✓ [{fmt.upper()} 导出成功] -> {path}")

        elapsed = time.time() - start_time
        status = "⚠️ 提取部分完成，结果已另存" if partial else "✅ 提取完成"
        await _log(f"\n{status}，耗时 {elapsed:.2f} 秒。\n")
        return results
