"""
Chained Chapter Crawler.
Follows '下一章' / '下一页' links sequentially when starting from a single chapter URL.
"""

import re
from typing import List, Tuple, Dict, Optional
from urllib.parse import urldefrag, urljoin
import httpx
from bs4 import BeautifulSoup

from core.heuristic_extractor import HeuristicExtractor
from core.pipeline import RegexCleaningPipeline
from core.heuristic_catalog import safe_decode_response
from core.chapter_fetcher import fetch_complete_chapter
from core.exceptions import DataIncompleteError, NetworkProbeError
from core.page_navigation import chapter_label, check_origin, next_link
from core.parser import SPECIAL_CHAPTERS, extract_chapter_number


class ChainedChapterCrawler:
    def __init__(self, timeout: float = 10.0, min_char_length: int = 300):
        self.timeout = timeout
        self.extractor = HeuristicExtractor()
        self.pipeline = RegexCleaningPipeline(min_char_length=min_char_length)
        self.headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }

    def find_catalog_url_from_chapter(self, soup: BeautifulSoup, current_url: str) -> Optional[str]:
        """Looks for '目录' or '返回目录' link in reading page."""
        for a in soup.find_all("a", href=True):
            text = a.get_text(strip=True)
            if any(k in text for k in ("目 录", "目录", "返回目录", "章节列表", "全书目录")):
                href = a["href"]
                if not href.startswith("javascript") and not href.startswith("#"):
                    return urljoin(current_url, href)
        return None

    def find_next_chapter_url(self, soup: BeautifulSoup, current_url: str) -> Optional[str]:
        return next_link(soup, current_url, "chapter")

    async def crawl_chain(
        self,
        start_chapter_url: str,
        max_chapters: Optional[int] = None,
        progress_callback = None,
        start_chapter: int = 1,
        log_callback = None,
        html_preset: Optional[str] = None
    ) -> Tuple[Dict[str, str], List[Tuple[int, str, str]]]:
        """
        Sequentially crawls along the chapter chain.
        Returns:
            (metadata, chapters: [(index, title, content), ...])
        """
        chapters: List[Tuple[int, str, str]] = []
        meta = {"title": "未知小说", "author": "未知"}
        current_url = urldefrag(start_chapter_url)[0]
        seen_urls = set()
        idx = 1
        previous_number = None
        safety_limit = max_chapters is None
        max_chapters = max_chapters if max_chapters is not None else 2000

        async with httpx.AsyncClient(headers=self.headers, timeout=self.timeout, follow_redirects=True) as client:
            while current_url and idx < start_chapter + max_chapters:
                if current_url in seen_urls:
                    meta["stop_reason"] = "下一章链接循环"
                    break
                seen_urls.add(current_url)

                try:
                    if idx == 1 and html_preset:
                        html = html_preset
                    else:
                        resp = await client.get(current_url)
                        resp.raise_for_status()
                        actual = urldefrag(str(resp.url))[0]
                        if idx > 1:
                            check_origin(current_url, actual)
                        if actual != current_url and actual in seen_urls:
                            meta["stop_reason"] = "下一章重定向循环"
                            break
                        current_url = actual
                        seen_urls.add(actual)
                        html = safe_decode_response(resp)
                    if not html.strip() or "Just a moment" in html or "请稍候" in html[:200]:
                        meta["stop_reason"] = f"第 {idx} 个页面未返回正文"
                        break

                    soup = BeautifulSoup(html, "html.parser")

                    # Extract chapter title
                    h1 = soup.find("h1")
                    if h1:
                        chapter_title = h1.get_text(strip=True)
                    elif soup.title:
                        chapter_title = re.sub(r'[_|\-—].*$', '', soup.title.get_text(strip=True)).strip()
                    else:
                        chapter_title = f"第 {idx} 章"

                    if h1 or soup.title:
                        number = extract_chapter_number(chapter_title)[0]
                        if number not in SPECIAL_CHAPTERS.values():
                            if previous_number is not None and number != previous_number + 1:
                                raise NetworkProbeError(f"章节号从 {previous_number:g} 跳到 {number:g}，请核对目录。")
                            previous_number = number
                        elif not chapter_label(chapter_title) and sum(
                            chapter_label(a.get_text(strip=True)) for a in soup.find_all("a", href=True)
                        ) >= 2:
                            raise NetworkProbeError("下一章链接返回了目录页。")

                    clean_content, soup, final_url = await fetch_complete_chapter(
                        client, current_url, chapter_title, self.extractor,
                        min_chars=self.pipeline.min_char_length, html_preset=html,
                        return_page=True, expected_book=meta)
                    self.pipeline.validator.validate_and_record(chapter_title, clean_content, current_url)
                    if idx >= start_chapter:
                        chapters.append((idx, chapter_title, clean_content))
                    if log_callback:
                        await log_callback(f"  ✓ [{idx}] 完整章节: {chapter_title}")

                    if progress_callback:
                        progress_callback(idx, chapter_title)

                    if not safety_limit and len(chapters) >= max_chapters:
                        break
                    # Find next chapter
                    next_url = self.find_next_chapter_url(soup, final_url)
                    if not next_url:
                        break
                    current_url = next_url
                    idx += 1
                except (NetworkProbeError, DataIncompleteError) as error:
                    reason = error.reason if isinstance(error, DataIncompleteError) else str(error)
                    meta["stop_reason"] = reason or f"第 {idx} 章正文不完整"
                    break
                except Exception as error:
                    meta["stop_reason"] = f"读取第 {idx} 个章节时中断（{type(error).__name__}）"
                    break
            else:
                if safety_limit and current_url:
                    meta["stop_reason"] = "已达到单章链接追踪上限，仍有后续章节"

        return meta, chapters
