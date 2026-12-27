import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urldefrag, urljoin

import httpx
from bs4 import BeautifulSoup

from core.catalog_quality import BOOK_IN_TITLE, unwrap_title
from core.exceptions import NetworkProbeError
from core.page_navigation import (
    chapter_label, check_origin, control_label, merge_identity, navigation_url, next_link,
)
from core.parser import SPECIAL_CHAPTERS, extract_chapter_number


def safe_decode_response(resp: httpx.Response) -> str:
    """Accurately decodes HTTP response detecting GBK/GB2312/GB18030/UTF-8 charsets."""
    head = resp.content[:2000].decode("latin-1")
    match = re.search(r"""charset\s*=\s*["']?\s*([a-zA-Z0-9_-]+)""", head, re.I)
    http_encoding = (resp.charset_encoding or "").lower()
    declared = match.group(1) if match else http_encoding
    # A stale GBK meta tag can silently decode valid UTF-8 as different Chinese
    # characters. Honour a BOM or an explicit UTF-8 response before such a tag.
    if resp.content.startswith(b"\xef\xbb\xbf") or http_encoding in ("utf-8", "utf8"):
        try:
            return resp.content.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    # httpx.encoding defaults to UTF-8 even for a missing header. Replacing
    # invalid bytes there would make a later GB18030 fallback unreachable.
    encodings = ["utf-8-sig", "gb18030"]
    if declared and declared.lower() not in ("iso-8859-1", "ascii", "utf-8", "utf8"):
        encodings.insert(0, "gb18030" if declared.lower() in ("gbk", "gb2312") else declared)
    for encoding in encodings:
        try:
            return resp.content.decode(encoding)
        except (LookupError, UnicodeError):
            continue
    return resp.content.decode("utf-8", errors="replace")


class HeuristicCatalogExtractor:
    """
    Heuristic catalog and chapter list extractor.
    Discovers full chapter index from catalog pages, novel detail pages, or paginated catalogs.
    """

    def __init__(self, timeout: float = 10.0):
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

    def extract_novel_meta(self, soup: BeautifulSoup) -> Dict[str, str]:
        """Extracts book title and author heuristically from HTML."""
        meta = {"title": "", "author": "未知", "description": ""}

        # 1. OpenGraph / Novel Meta Tags
        og_title = soup.find("meta", property=re.compile(r"^og:(?:novel:)?book_name$", re.I))
        if not og_title:
            og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            meta["title"] = og_title["content"].strip()

        og_author = soup.find("meta", property=re.compile(r"og:(?:novel:)?author", re.I))
        if og_author and og_author.get("content"):
            meta["author"] = og_author["content"].strip()

        # 2. Heading inspection
        if not meta["title"]:
            h1 = soup.find("h1")
            if h1:
                meta["title"] = h1.get_text(strip=True)

        if not meta["title"] and soup.title:
            t = soup.title.get_text(strip=True)
            m = BOOK_IN_TITLE.search(t)
            if m:
                meta["title"] = m.group(1)
            else:
                meta["title"] = re.sub(r'[_|\-—].*$', '', t).replace('最新章节', '').replace('全文阅读', '').strip()

        desc_meta = soup.find("meta", attrs={"name": re.compile(r"description", re.I)})
        if desc_meta and desc_meta.get("content"):
            meta["description"] = desc_meta["content"].strip()
            if meta["author"] == "未知":
                m_desc = re.search(r'(?:由|提供|作者|作家)([^\s,，。；|_\-—\n\r<]{1,10})创作', meta["description"])
                if m_desc:
                    meta["author"] = m_desc.group(1).strip()

        if meta["author"] == "未知":
            full_text = soup.get_text(" ", strip=True)
            m = re.search(r'作\s*者[：:\s]+([^\s,，。；|_\-—\n\r<]{1,30})', full_text)
            if m:
                meta["author"] = m.group(1).strip()

        if meta["title"]:
            title = re.sub(r'^\s*\d+(?:\.\d+)?[万千]?字\s+', '', meta["title"]).strip()
            title = re.sub(r"[_\s-]*[（(]?(?:第\s*\d+\s*页|\d+\s*/\s*\d+)[）)]?$", "", title)
            title = re.sub(r'(?:最新章节|全文阅读|TXT下载|在线阅读|无弹窗|章节列表|章节目录|目录)$', '', title)
            meta["title"] = unwrap_title(title.rstrip(" _-"))

        if any(k in meta["author"] for k in ("实时更新", "网友提供", "同步", "免费", "章节")):
            meta["author"] = "未知"

        return meta

    def find_catalog_link_from_detail(self, soup: BeautifulSoup, current_url: str) -> Optional[str]:
        """Finds entry link to full catalog from a book detail page."""
        anchors = soup.find_all("a", href=True)
        for node in anchors:
            label = control_label(node.get_text(strip=True))
            if re.fullmatch(r"(?:查看)?(?:全部章节|章节目录|查看目录|完整目录|目录列表|更多章节)(?:[（(]\d+章?[）)])?", label):
                return navigation_url(node, current_url)

        # A chapter or paging link can itself live under /catalog/. Only
        # infer a directory from the path if no chapter links are visible.
        if any(chapter_label(node.get_text(strip=True)) for node in anchors):
            return None
        for node in anchors:
            href = node["href"]
            label = control_label(node.get_text(strip=True))
            if re.fullmatch(r"上一?[页頁]|下一?[页頁]|[后後]一[页頁]|Next(?:Page)?|Previous(?:Page)?|\d+", label, re.I):
                continue
            if any(k in href for k in ("/mulu", "/catalog", "/chapters", "/zhangjie", "/dir")):
                return navigation_url(node, current_url)
        return None

    def find_next_page_link(self, soup: BeautifulSoup, current_url: str) -> Optional[str]:
        return next_link(soup, current_url, "catalog")

    def parse_single_catalog_page(
        self,
        soup: BeautifulSoup,
        base_url: str,
        start_idx: int = 1
    ) -> List[Tuple[int, str, str, float]]:
        """
        Parses all chapter links from a single catalog HTML page.
        Returns: [(index, title, full_url, chapter_num), ...]
        """
        results = []
        seen_urls = set()

        # Sibling lists often represent separate volumes. Keeping only the
        # largest list silently loses the others. Exclude peripheral links when
        # the main page itself has a chapter list.
        anchors = soup.find_all("a", href=True)
        candidates = [node for node in anchors if chapter_label(node.get_text(strip=True))]
        primary = [node for node in candidates if not node.find_parent(["aside", "footer", "header", "nav"])]
        for a in primary or candidates:
            txt = a.get_text(strip=True)
            href = a["href"].strip()
            if href.lower().startswith("javascript:") or href.startswith("#") or not href:
                continue

            full_url = urldefrag(urljoin(base_url, href))[0]
            if full_url in seen_urls:
                continue

            seen_urls.add(full_url)
            ch_num, _ = extract_chapter_number(txt)
            results.append((len(results) + start_idx, txt, full_url, ch_num))

        return results

    async def discover_catalog(
        self,
        target_url: str,
        html_preset: Optional[str] = None
    ) -> Tuple[Dict[str, str], List[Tuple[int, str, str, float]]]:
        """
        Discovers complete book metadata and all chapter links (including handling multi-page catalogs).
        Returns:
            (book_meta: Dict, chapters: List[(idx, title, url, num)])
        """
        chapters: List[Tuple[int, str, str, float]] = []
        book_meta: Dict[str, str] = {"title": "未知小说", "author": "未知"}
        visited_urls = set()

        current_url = urldefrag(target_url)[0]

        async with httpx.AsyncClient(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=True
        ) as client:
            # 1. Fetch initial page if not preset
            if html_preset:
                html = html_preset
            else:
                try:
                    resp = await client.get(current_url)
                    resp.raise_for_status()
                    current_url = urldefrag(str(resp.url))[0]
                    html = safe_decode_response(resp)
                except httpx.HTTPError:
                    return book_meta, chapters

            soup = BeautifulSoup(html, "html.parser")
            book_meta = self.extract_novel_meta(soup)

            # Check if this is a book detail page with an external catalog link
            catalog_link = self.find_catalog_link_from_detail(soup, current_url)
            if catalog_link and catalog_link != current_url:
                check_origin(current_url, catalog_link)
                try:
                    resp = await client.get(catalog_link)
                    resp.raise_for_status()
                    c_html = safe_decode_response(resp)
                    current_url = urldefrag(str(resp.url))[0]
                    check_origin(catalog_link, current_url)
                    soup = BeautifulSoup(c_html, "html.parser")
                    merge_identity(book_meta, self.extract_novel_meta(soup))
                except httpx.HTTPError as error:
                    raise NetworkProbeError("无法打开完整目录，已停止提取。") from error

            # An index shared from a search result may start on a later page.
            # Rewind first, then reuse pages already read on the way back.
            max_pages = 25
            following = []
            rewound = {current_url}
            while True:
                previous = next_link(soup, current_url, "previous")
                if not previous:
                    break
                if previous in rewound or len(rewound) >= max_pages:
                    raise NetworkProbeError("目录向前翻页形成循环或超出上限。")
                following.append((current_url, soup))
                try:
                    response = await client.get(previous)
                    response.raise_for_status()
                except httpx.HTTPError as error:
                    raise NetworkProbeError("无法读取目录上一页，已停止提取。") from error
                current_url = urldefrag(str(response.url))[0]
                check_origin(previous, current_url)
                if current_url in rewound:
                    raise NetworkProbeError("目录上一页重定向形成循环。")
                rewound.add(current_url)
                soup = BeautifulSoup(safe_decode_response(response), "html.parser")
                merge_identity(book_meta, self.extract_novel_meta(soup))

            known_links = set()
            current_page = 1

            while current_url and current_url not in visited_urls and current_page <= max_pages:
                visited_urls.add(current_url)

                page_chapters = self.parse_single_catalog_page(soup, current_url, start_idx=len(chapters) + 1)
                # Deduplicate repeated links across pages, not chapter names.
                # A second volume may reuse a title at a distinct URL.
                fresh_rows = [row for row in page_chapters if row[2] not in known_links]
                next_url = self.find_next_page_link(soup, current_url)
                if not fresh_rows and (current_page > 1 or next_url or following):
                    raise NetworkProbeError(f"目录第 {current_page} 页未识别到新章节，已停止提取。")
                known_links.update(row[2] for row in fresh_rows)
                chapters.extend(fresh_rows)
                if following:
                    current_url, soup = following.pop()
                    if next_url and next_url != current_url:
                        raise NetworkProbeError("目录前后分页链接不一致，无法确认完整性。")
                    current_page += 1
                    continue
                if not next_url:
                    break
                if next_url in visited_urls or current_page >= max_pages:
                    raise NetworkProbeError("目录分页循环或达到页数上限，无法确认完整性。")

                current_page += 1
                try:
                    resp = await client.get(next_url)
                    resp.raise_for_status()
                except httpx.HTTPError as error:
                    raise NetworkProbeError(f"目录第 {current_page} 页请求失败，已停止提取。") from error
                current_url = urldefrag(str(resp.url))[0]
                check_origin(next_url, current_url)
                if current_url in visited_urls:
                    raise NetworkProbeError("目录分页重定向形成循环，已停止提取。")
                soup = BeautifulSoup(safe_decode_response(resp), "html.parser")
                merge_identity(book_meta, self.extract_novel_meta(soup))

        # Keep unnumbered prologues and extras in the author's order. Numeric
        # parser sentinels are not actual ordinals for sorting a catalog.
        specials = set(SPECIAL_CHAPTERS.values())
        numbers = [row[3] for row in chapters if row[3] not in specials]
        if len(numbers) >= 2 and all(a > b for a, b in zip(numbers, numbers[1:])):
            chapters.reverse()
        elif (len(numbers) == len(chapters) == len(set(numbers))
              and all(number > 0 for number in numbers)):
            # Local numbering may restart in each volume. Never interleave
            # repeated chapter numbers from distinct volumes.
            chapters.sort(key=lambda row: row[3])
        final_chapters = [
            (index, title, url, number)
            for index, (_, title, url, number) in enumerate(chapters, 1)
        ]

        return book_meta, final_chapters
