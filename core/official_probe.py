"""
Official origin novel progress prober.
Probes official publishing platforms (Qidian, QQ, Zongheng, Jinjiang, etc.)
to look for verifiable publishing progress.
"""

import re
import urllib.parse
from typing import Dict, Optional
import httpx
from bs4 import BeautifulSoup
from core.catalog_quality import identity, known_author
from core.page_navigation import chapter_identity
from core.parser import extract_chapter_number
from sources.matching import mentions_book, snippet_author


class OfficialProgressProber:
    def __init__(self, timeout: float = 8.0):
        self.timeout = timeout
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }

    async def probe_qidian(self, client: httpx.AsyncClient, clean_name: str) -> Optional[Dict[str, any]]:
        """Probe Qidian Mobile API/HTML directly."""
        try:
            search_url = f"https://m.qidian.com/search?kw={urllib.parse.quote(clean_name)}"
            r = await client.get(search_url)
            if r.status_code != 200:
                return None

            soup = BeautifulSoup(r.text, "html.parser")
            book_ids = set()
            for a in soup.find_all("a", href=True):
                href = a["href"]
                m = re.search(r'/chapter/(\d+)/', href)
                if m and mentions_book(clean_name, a.get_text(strip=True)):
                    book_ids.add(m.group(1))

            if len(book_ids) == 1:
                book_id = book_ids.pop()
                catalog_url = f"https://m.qidian.com/book/{book_id}/catalog/"
                r_cat = await client.get(catalog_url)
                if r_cat.status_code == 200:
                    soup_cat = BeautifulSoup(r_cat.text, "html.parser")
                    meta = chapter_identity(soup_cat)
                    if meta.get("title") and identity(meta["title"]) != identity(clean_name):
                        return None
                    chapters = []
                    for el in soup_cat.find_all(string=True):
                        txt = el.strip()
                        if "第" in txt and "章" in txt and len(txt) <= 40:
                            chapters.append(txt)

                    if chapters:
                        last_chap = chapters[-1]
                        num, _ = extract_chapter_number(last_chap)
                        return {
                            "official_author": meta.get("author", "未知"),
                            "official_chapter": last_chap,
                            "official_num": num if num > 0 else len(chapters),
                            "official_source": "起点中文网 (官方首发)",
                            "official_url": f"https://www.qidian.com/book/{book_id}/",
                            "official_time": "正版连载中"
                        }
        except Exception:
            pass
        return None

    async def probe(self, book_name: str, author: str = "") -> Dict[str, any]:
        """
        Probe official publishing progress for a book.
        Returns dict with official_chapter, official_num, official_source, official_url, official_time.
        """
        clean_name = book_name.strip().replace("《", "").replace("》", "")
        expected = known_author(author)

        async with httpx.AsyncClient(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=True
        ) as client:
            # 1. Primary: Qidian Direct Search & Catalog Probe
            res = await self.probe_qidian(client, clean_name)
            if res and (not expected or expected == known_author(res.get("official_author"))):
                return res

            # 2. Fallback: Search SERP
            try:
                q = f"{clean_name} 起点 最新章节"
                url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(q)}"
                resp = await client.get(url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    by_author = {}
                    for r in soup.select(".results .result"):
                        full_text = r.get_text(" ", strip=True)
                        heading = r.select_one(".result__title")
                        if not mentions_book(clean_name, heading.get_text(strip=True) if heading else "", full_text):
                            continue
                        found = snippet_author(full_text)
                        if expected and known_author(found) != expected:
                            continue
                        m = re.findall(
                            r'(第\s*[0-9零一二两三四五六七八九十百千万]+\s*[章节回集卷篇节][^\s,，。；\n\r<]{0,25})',
                            full_text
                        )
                        if m:
                            best_title = m[-1].strip().replace(" ", "")
                            num, _ = extract_chapter_number(best_title)
                            key = known_author(found)
                            if num > by_author.get(key, {}).get("official_num", 0):
                                by_author[key] = {
                                    "official_author": found,
                                    "official_chapter": best_title,
                                    "official_num": num,
                                    "official_source": "起点中文网 (搜索引擎同步)",
                                    "official_url": "",
                                    "official_time": "连载中"
                                }
                    if len(by_author) == 1:
                        return next(iter(by_author.values()))
            except Exception:
                pass

        return {
            "official_chapter": "",
            "official_num": 0.0,
            "official_source": "官方首发站",
            "official_url": "",
            "official_time": "未知"
        }
