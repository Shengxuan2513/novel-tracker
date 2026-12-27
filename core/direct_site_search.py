"""Catalog lookup on configured sites, shared by standalone and combined search."""
import asyncio
import re
import urllib.parse
from typing import List, Tuple, Dict
import httpx
from bs4 import BeautifulSoup

from core.fallback_router import DomainStrategy
from core.heuristic_catalog import safe_decode_response


class DirectSiteSearchHub:
    """Run the configured searches for a title."""
    SEARCH_ENDPOINTS = [
        # 1. 51read
        {
            "name": "51read",
            "url": "https://m.51read.org/search/?searchkey={encoded_utf8}",
            "method": "GET",
            "encoding": "utf-8",
            "link_selector": "a[href*='/xiaoshuo/'], a[href*='/zhangjiemulu/']",
            "base_url": "https://m.51read.org"
        },
        # 2. 笔趣阁 3 (bige3)
        {
            "name": "bige3",
            "url": "https://www.bige3.cc/s?q={encoded_utf8}",
            "method": "GET",
            "encoding": "utf-8",
            "link_selector": ".bookbox a, .search-list li a, .common-book a, a[href*='/book/']",
            "base_url": "https://www.bige3.cc"
        },
        # 3. 新笔趣微 (xbiquwx)
        {
            "name": "xbiquwx",
            "url": "https://www.xbiquwx.la/modules/article/search.php?searchkey={encoded_gbk}",
            "method": "GET",
            "encoding": "gbk",
            "link_selector": "a[href*='/book/'], a[href*='/modules/']",
            "base_url": "https://www.xbiquwx.la"
        },
        # 4. 89文学 (89wx)
        {
            "name": "89wx",
            "url": "https://www.89wx.cc/search/?searchkey={encoded_utf8}",
            "method": "GET",
            "encoding": "utf-8",
            "link_selector": "a[href*='/book/'], a[href*='/read/']",
            "base_url": "https://www.89wx.cc"
        },
        # 5. 飘天文学 (piaotian)
        {
            "name": "piaotian",
            "url": "https://www.piaotia.com/modules/article/search.php?searchkey={encoded_gbk}",
            "method": "GET",
            "encoding": "gbk",
            "link_selector": "a[href*='/book/'], a[href*='/html/']",
            "base_url": "https://www.piaotia.com"
        },
        # 6. 书海阁 (shuhaige)
        {
            "name": "shuhaige",
            "url": "https://www.shuhaige.net/search/?searchkey={encoded_utf8}",
            "method": "GET",
            "encoding": "utf-8",
            "link_selector": "a[href*='/book/'], a[href*='/shu/']",
            "base_url": "https://www.shuhaige.net"
        }
    ]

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

    async def query_site(
        self, client: httpx.AsyncClient, site_cfg: Dict, book_name: str,
    ) -> List[Tuple[str, str, str]]:
        """Return title, URL and site name. The caller handles provider failures."""
        encoded = urllib.parse.quote(book_name, safe="", encoding="utf-8")
        try:
            gbk = urllib.parse.quote(book_name, safe="", encoding="gbk")
        except UnicodeEncodeError:
            gbk = encoded
        url = site_cfg["url"].format(encoded_utf8=encoded, encoded_gbk=gbk)
        response = await client.get(url, timeout=self.timeout)
        response.raise_for_status()
        soup = BeautifulSoup(safe_decode_response(response), "html.parser")
        results, seen = [], set()
        clean_name = re.sub(r"[()（《》）\s]", "", book_name)
        for node in soup.select(site_cfg.get("link_selector", "a")):
            title = node.get_text(strip=True)
            clean_title = re.sub(r"[()（《》）\s]", "", title)
            if not clean_title or not clean_name or clean_name not in clean_title:
                continue
            href = node.get("href", "").strip()
            if not href or href.startswith("#"):
                continue
            full_url = urllib.parse.urljoin(str(response.url), href)
            if full_url.startswith(("http://", "https://")) and full_url not in seen:
                seen.add(full_url)
                results.append((title, full_url, site_cfg["name"]))
        return results

    async def search_all_direct_sites(self, book_name: str) -> List[str]:
        """
        Dispatches concurrent search across all direct novel site endpoints.
        Returns sorted list of validated novel URLs.
        """
        candidates: List[str] = []
        async with httpx.AsyncClient(headers=self.headers, timeout=self.timeout, follow_redirects=True) as client:
            tasks = [
                self.query_site(client, cfg, book_name)
                for cfg in self.SEARCH_ENDPOINTS
            ]
            all_batches = await asyncio.gather(*tasks, return_exceptions=True)

            for batch in all_batches:
                if isinstance(batch, list):
                    for _, url, _ in batch:
                        candidates.append(url)

        return DomainStrategy.filter_and_sort_candidates(candidates)
