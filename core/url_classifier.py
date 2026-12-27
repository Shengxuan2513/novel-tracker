"""
Smart URL and Input Classifier for Universal Novel Extractor.
Classifies input string into: BOOK_NAME, CATALOG_PAGE, CHAPTER_PAGE, BOOK_DETAIL_PAGE.
"""

import enum
import re
from urllib.parse import urlparse
from typing import Tuple, Optional
import httpx
from bs4 import BeautifulSoup

from core.heuristic_catalog import safe_decode_response


class InputType(enum.Enum):
    BOOK_NAME = "book_name"
    CATALOG_PAGE = "catalog_page"
    CHAPTER_PAGE = "chapter_page"
    BOOK_DETAIL_PAGE = "book_detail_page"
    UNKNOWN_URL = "unknown_url"


class URLClassifier:
    def __init__(self, timeout: float = 6.0):
        self.timeout = timeout
        self.headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }

    def is_url(self, text: str) -> bool:
        """Checks if input is an HTTP/HTTPS URL."""
        if not text:
            return False
        text_clean = text.strip()
        if text_clean.startswith("http://") or text_clean.startswith("https://"):
            try:
                result = urlparse(text_clean)
                return all([result.scheme, result.netloc])
            except Exception:
                return False
        return False

    async def classify(self, input_str: str) -> Tuple[InputType, Optional[dict]]:
        """
        Classifies input string and returns (InputType, metadata_dict).
        """
        text = input_str.strip()
        if not self.is_url(text):
            return InputType.BOOK_NAME, {"book_name": text}

        try:
            async with httpx.AsyncClient(
                headers=self.headers, timeout=self.timeout, follow_redirects=True
            ) as client:
                response = await client.get(text)
                response.raise_for_status()
                html = safe_decode_response(response)
                url = str(response.url)
        except httpx.HTTPError as error:
            return InputType.UNKNOWN_URL, {"url": text, "error": str(error)}
        if not html.strip():
            return InputType.UNKNOWN_URL, {"url": url, "error": "页面为空"}

        soup = BeautifulSoup(html, "html.parser")
        labels = [a.get_text(strip=True) for a in soup.find_all("a", href=True)]
        info = {"url": url, "html": html, "page_title": soup.title.get_text(strip=True) if soup.title else ""}
        chapter_count = sum(bool(re.search(
            r"第\s*[0-9〇零一二两三四五六七八九十百千万]+\s*[章节回集篇]|Chapter\s*\d+", label, re.I
        )) for label in labels)
        # A numeric path or a "next page" link alone does not identify a chapter.
        chapter_nav = any(re.search(r"[上下]\s*一\s*章", label) for label in labels)
        body = soup.select_one("#content, #chaptercontent, .read-content, #txtContent, .chapter-box, article")
        if chapter_nav and (body or chapter_count < 3):
            return InputType.CHAPTER_PAGE, info
        if any(btn in label for label in labels for btn in ("章节目录", "查看目录", "全部章节", "开始阅读", "免费试读", "加入书架")):
            return InputType.BOOK_DETAIL_PAGE, info
        if chapter_count >= 2 or (chapter_count and not body):
            info["chapter_count"] = chapter_count
            return InputType.CATALOG_PAGE, info
        if body or chapter_nav or re.search(r"/\d+(?:_\d+)?\.html$", urlparse(url).path):
            return InputType.CHAPTER_PAGE, info
        return InputType.BOOK_DETAIL_PAGE, info
