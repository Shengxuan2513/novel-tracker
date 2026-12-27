"""
Fallback Routing and Heuristic Content Extraction Engine.
Dispatches queries across multi-engine SERP adapters (Baidu, Sogou, Bing, DuckDuckGo)
with domain scoring to guarantee high-reliability full chapter extraction.
"""

from contextlib import AsyncExitStack
import logging
import re
import urllib.parse
from typing import List, Tuple
import httpx
from bs4 import BeautifulSoup

from core.catalog_quality import identity, matches_book
from core.chapter_fetcher import fetch_complete_chapter
from core.chapter_storage import chapter_identity as heading_identity
from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import SourceExhaustedError
from core.heuristic_catalog import safe_decode_response
from core.heuristic_extractor import HeuristicExtractor
from core.page_navigation import chapter_identity as page_identity
from core.parser import SPECIAL_CHAPTERS


_LOG = logging.getLogger(__name__)


def _matches_chapter(soup, book, author, title):
    """Search links lack catalog provenance, so require positive identity evidence."""
    if not matches_book(page_identity(soup), book, author):
        return False
    number, subtitle = heading_identity(title)
    for node in soup.select("h1, h2"):
        heading = node.get_text(" ", strip=True)
        heading = re.sub(r"[（(]\s*\d+\s*/\s*\d+\s*[）)]$", "", heading).strip()
        if identity(heading) == identity(title):
            return True
        if number > 0 and number not in SPECIAL_CHAPTERS.values():
            actual, suffix = heading_identity(heading)
            if actual == number and (not subtitle or not suffix or subtitle == suffix):
                return True
    return False


class DomainStrategy:
    """
    Domain whitelist and scoring table.
    Prioritizes clean content mirrors and blacklists paywalled/community sites.
    """
    DOMAIN_WEIGHTS = {
        "51read.org": 100,
        "bige3.cc": 95,
        "xbiquwx.la": 90,
        "69shu.me": 85,
        "shuhaige.net": 85,
        "piaotia.com": 80,
        "biquge.com": 75,
        "biqu70.cc": 75,
        "89wx.cc": 70,
        "ttkan.co": 70,
        "kmcha.com": -2000,
        "hgcha.com": -2000,
        "hanyuguoxue.com": -2000,
        "zdic.net": -2000,
        "cidian": -2000,
        "zidian": -2000,
        "dictionary": -2000,
        "baike.baidu.com": -2000,
        "wenku.baidu.com": -2000,
        "steampowered.com": -2000,
        "kuwo.cn": -2000,
        "kugou.com": -2000,
        "163.com": -2000,
        "sohu.com": -2000,
        "sina.com": -2000,
        "xxsy.net": -100,
        "readnovel.com": -100,
        "hongxiu.com": -100,
        "xs8.cn": -100,
        "qdmm.com": -300,
        "qidian.com": -500,
        "qq.com": -500,
        "weread.qq.com": -500,
        "novel.qq.com": -500,
        "chuangshi.qq.com": -500,
        "tieba.baidu.com": -1000,
        "zhihu.com": -1000,
        "bilibili.com": -1000,
        "weibo.com": -1000,
        "douban.com": -1000,
    }

    @classmethod
    def get_domain_score(cls, url: str) -> int:
        for domain, score in cls.DOMAIN_WEIGHTS.items():
            if domain in url:
                return score
        return 10

    @classmethod
    def score_url(cls, url: str) -> int:
        return cls.get_domain_score(url)

    @classmethod
    def is_blacklisted(cls, url: str) -> bool:
        return cls.get_domain_score(url) <= -300

    @classmethod
    def filter_and_sort_candidates(cls, candidate_urls: List[str]) -> List[str]:
        valid_urls = []
        seen = set()
        for url in candidate_urls:
            if not url or not url.startswith("http"):
                continue
            if url in seen:
                continue
            seen.add(url)
            if not cls.is_blacklisted(url):
                valid_urls.append(url)

        valid_urls.sort(key=lambda u: cls.get_domain_score(u), reverse=True)
        return valid_urls


class FallbackRouter:
    """
    Orchestrates fallback query construction, multi-engine SERP scraping,
    and heuristic content extraction.
    """
    def __init__(self, timeout: float = 8.0, min_char_length: int = 350):
        self.timeout = timeout
        self.extractor = HeuristicExtractor()
        self.min_char_length = min_char_length
        self.headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }

    def build_search_query(self, novel_name: str, chapter_title: str) -> str:
        """Builds clean high-recall search query."""
        clean_ch = re.sub(r'第\s*[0-9零一二两三四五六七八九十百千万]+\s*[章节回集卷篇节]\s*', '', chapter_title)
        clean_ch = re.sub(r'[\(（\[【].*?[\)）\]】]', '', clean_ch).strip()
        sub_title = clean_ch if len(clean_ch) >= 2 else chapter_title
        return f"{novel_name} {sub_title}"

    def build_query(self, novel_name: str, chapter_title: str) -> str:
        return self.build_search_query(novel_name, chapter_title)

    async def search_candidates(self, query: str) -> List[str]:
        """
        Dispatches multi-engine search across Baidu, Sogou, Bing, and DuckDuckGo.
        """
        candidates: List[str] = []
        encoded_q = urllib.parse.quote(query)

        async with httpx.AsyncClient(headers=self.headers, timeout=self.timeout, follow_redirects=True) as client:
            # 1. Baidu Search
            try:
                baidu_url = f"https://www.baidu.com/s?wd={encoded_q}&rn=10"
                resp = await client.get(baidu_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    for a in soup.select(".result h3 a, .c-container h3 a"):
                        href = a.get("href")
                        if href and href.startswith("http"):
                            candidates.append(href)
            except Exception:
                pass

            # 2. Sogou Web
            try:
                sogou_url = f"https://www.sogou.com/web?query={encoded_q}"
                resp = await client.get(sogou_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    for a in soup.select(".results a"):
                        href = a.get("href", "")
                        if href.startswith("/"):
                            href = f"https://www.sogou.com{href}"
                        if href.startswith("http") and "sogou.com/link" in href:
                            candidates.append(href)
            except Exception:
                pass

            # 3. Bing Web
            try:
                bing_url = f"https://cn.bing.com/search?q={encoded_q}"
                resp = await client.get(bing_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.content.decode("utf-8", errors="ignore"), "html.parser")
                    for a in soup.select("#b_results li.b_algo h2 a"):
                        href = a.get("href", "")
                        if href.startswith("http"):
                            candidates.append(href)
            except Exception:
                pass

            # 4. DuckDuckGo HTML
            try:
                ddg_url = f"https://html.duckduckgo.com/html/?q={encoded_q}"
                resp = await client.post(ddg_url, data={"q": query})
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    for a in soup.select(".result__url, .result__title a"):
                        href = a.get("href", "")
                        if "uddg=" in href:
                            m = re.search(r'uddg=([^&]+)', href)
                            if m:
                                href = urllib.parse.unquote(m.group(1))
                        if href.startswith("http"):
                            candidates.append(href)
            except Exception:
                pass

        return DomainStrategy.filter_and_sort_candidates(candidates)

    async def fallback_route(
        self,
        novel_name: str,
        chapter_title: str,
        max_retries: int = 8,
        *,
        author: str = "",
        client=None,
        extractor=None,
        validator=None,
    ) -> Tuple[str, str]:
        """Try each candidate through identity, pagination, cleaning and duplicate checks."""
        if (identity(novel_name) in ("", "未知小说", "未命名小说")
                or novel_name.startswith(("http://", "https://")) or not chapter_title.strip()):
            raise SourceExhaustedError(chapter_title, [])
        query = self.build_search_query(novel_name, chapter_title)
        candidates = await self.search_candidates(query)
        attempted = candidates[:max(0, max_retries)]
        validator = validator or ContentFingerprintValidator(min_char_length=self.min_char_length)
        async with AsyncExitStack() as stack:
            if client is None:
                client = await stack.enter_async_context(httpx.AsyncClient(
                    headers=self.headers, timeout=self.timeout, follow_redirects=True))
            for url in attempted:
                try:
                    resp = await client.get(url, timeout=self.timeout)
                    if resp.status_code != 200:
                        continue
                    html = safe_decode_response(resp)
                    soup = BeautifulSoup(html, "html.parser")
                    if not _matches_chapter(soup, novel_name, author, chapter_title):
                        continue
                    actual = str(resp.url)
                    body = await fetch_complete_chapter(
                        client, actual, chapter_title, extractor or self.extractor,
                        min_chars=self.min_char_length, html_preset=html,
                        expected_book={"title": novel_name, "author": author})
                    validator.validate_and_record(chapter_title, body, actual)
                    return body, actual
                except Exception as error:
                    _LOG.debug("回源候选未通过核验（%s）", type(error).__name__)
        raise SourceExhaustedError(chapter_title, attempted)
