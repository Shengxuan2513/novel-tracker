"""Resolve ordinary HTTP and static HTML redirects in public search results."""

import asyncio
import re
import urllib.parse
from typing import Dict, List, Optional
import httpx
from bs4 import BeautifulSoup


class RedirectResolver:
    def __init__(self, timeout: float = 6.0):
        self.timeout = timeout
        self._cache: Dict[str, str] = {}
        self.headers = {
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                'AppleWebKit/537.36 (KHTML, like Gecko) '
                'Chrome/124.0.0.0 Safari/537.36'
            ),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        }

    @staticmethod
    def _provider(url):
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower().rstrip(".")
        except ValueError:
            return None
        if parsed.path.rstrip("/") != "/link":
            return None
        return next((site for site in ("baidu.com", "so.com", "sogou.com")
                     if host == site or host.endswith("." + site)), None)

    def is_redirect_url(self, url: str) -> bool:
        return bool(url and self._provider(url))

    def _destination(self, value, base):
        if not value:
            return None
        try:
            url = httpx.URL(urllib.parse.urljoin(base, value.strip()))
            if url.scheme not in ("http", "https") or not url.host or url.userinfo:
                return None
            if url.port is not None and not 0 < url.port <= 65535:
                return None
            host = url.host.lower().rstrip(".")
            if any(host == site or host.endswith("." + site) for site in ("baidu.com", "so.com", "sogou.com")):
                return None
            return str(url)
        except (ValueError, httpx.InvalidURL):
            return None

    def _response_target(self, response):
        actual = str(response.url)
        if response.is_redirect:
            return self._destination(response.headers.get("Location"), actual)
        if not response.is_success:
            return None
        # The external landing page may itself contain unrelated scripts or
        # URL parameters. Its HTTP destination takes priority over its body.
        final = self._destination(actual, actual)
        if final:
            return final
        soup = BeautifulSoup(response.text, "html.parser")
        for meta in soup.find_all("meta", content=True):
            if meta.get("http-equiv", "").lower() == "refresh":
                match = re.search(r"(?:^|;)\s*url\s*=\s*(.+)$", meta["content"], re.I)
                if match:
                    target = self._destination(match[1].strip().strip("'\""), actual)
                    if target:
                        return target
        # Read a literal navigation directive only. Do not evaluate JavaScript.
        for script in soup.find_all("script"):
            match = re.match(
                r"""^\s*(?:window\.)?location\.replace\(\s*(['"])([^'"\r\n]+)\1\s*\)""",
                script.string or "")
            if match:
                target = self._destination(match[2], actual)
                if target:
                    return target
        return None

    async def resolve_single_url(self, url: str, client: Optional[httpx.AsyncClient] = None) -> str:
        """Return the input on an inconclusive response so a later attempt can retry."""
        url = (url or "").strip()
        provider = self._provider(url)
        if not provider:
            return url
        if url in self._cache:
            return self._cache[url]
        if client is None:
            async with httpx.AsyncClient(
                headers=self.headers, timeout=self.timeout, follow_redirects=True
            ) as owned:
                return await self.resolve_single_url(url, client=owned)

        target = None
        if provider == "baidu.com":
            try:
                response = await client.head(url, follow_redirects=False, timeout=self.timeout)
                if response.is_redirect:
                    target = self._response_target(response)
            except httpx.HTTPError:
                pass
        if not target:
            try:
                response = await client.get(url, timeout=self.timeout)
                target = self._response_target(response)
            except httpx.HTTPError:
                return url
        if target:
            self._cache[url] = target
        return target or url

    async def resolve_all(self, urls: List[str], concurrency: int = 12) -> List[str]:
        """
        Concurrently resolves a batch of URLs with rate limiting.
        """
        if type(concurrency) is not int or concurrency < 1:
            raise ValueError("并发数必须是正整数。")
        if not urls:
            return []

        semaphore = asyncio.Semaphore(concurrency)
        resolved_list: List[str] = []

        async with httpx.AsyncClient(
            headers=self.headers,
            timeout=self.timeout,
            follow_redirects=True
        ) as client:
            async def _worker(raw_url: str):
                async with semaphore:
                    res = await self.resolve_single_url(raw_url, client=client)
                    return res

            tasks = [_worker(u) for u in urls]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            seen = set()
            for r in results:
                if (isinstance(r, str) and r.startswith(("http://", "https://"))
                        and not self.is_redirect_url(r) and r not in seen):
                    seen.add(r)
                    resolved_list.append(r)

        return resolved_list
