"""Bounded catalog discovery. Only verified catalogs may later be published."""
import asyncio
from collections import Counter, defaultdict
from functools import partial
import logging
import math
from typing import List
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from core.direct_site_search import DirectSiteSearchHub
from core.fallback_router import DomainStrategy
from core.heuristic_catalog import safe_decode_response


_LOG = logging.getLogger(__name__)
# Search the same providers as the standalone latest-chapter adapters, once
# per distinct query. Catalog links do not require a parseable chapter snippet.
_TERMS = ("目录", "最新章节", "笔趣阁 目录", "章节列表")
_PROVIDERS = (
    ("https://www.so.com/s?q={}", ".res-list h3 a[href]"),
    ("https://www.baidu.com/s?wd={}&rn=15", ".result h3 a[href], .c-container h3 a[href]"),
    ("https://html.duckduckgo.com/html/?q={}", ".result__title a[href], .result__url[href]"),
    ("https://cn.bing.com/search?q={}&setlang=zh-Hans", "#b_results .b_algo h2 a[href]"),
)
_SOGOU = ("https://www.sogou.com/web?query={}", ".results .vrwrap h3 a[href], .results .rb h3 a[href]")
_MAX_LINKS_PER_PAGE = 15
_MAX_REDIRECTS = 40


def _canonical(value):
    """Normalize host, default port and fragment, retaining identity-bearing queries."""
    if not value or not isinstance(value, str):
        return None
    try:
        raw = value.strip()
        if not urlsplit(raw).hostname:
            return None
        url = httpx.URL(raw)
        if url.scheme not in ("http", "https") or not url.host or url.userinfo:
            return None
        if url.port is not None and not 0 < url.port <= 65535:
            return None
        return str(url.copy_with(fragment=None, raw_path=url.raw_path))
    except (ValueError, httpx.InvalidURL):
        return None


async def _search_page(client, url, selector):
    response = await client.get(url)
    response.raise_for_status()
    soup = BeautifulSoup(safe_decode_response(response), "html.parser")
    results = []
    for anchor in soup.select(selector):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            target = urljoin(str(response.url), href)
            parsed = urlsplit(target)
            if parsed.hostname in ("duckduckgo.com", "html.duckduckgo.com"):
                target = parse_qs(parsed.query).get("uddg", [""])[0]
        except ValueError:
            continue
        if target:
            results.append(target)
    return results


async def collect_by_host(jobs, limit, deadline, failures):
    """Keep successful items in request order even when a slow peer times out."""
    if not jobs:
        return []
    loop = asyncio.get_running_loop()
    gate = asyncio.Semaphore(limit)
    hosts = defaultdict(asyncio.Lock)
    paused = set()
    results = [None] * len(jobs)

    async def worker(index, host, fetch):
        async with hosts[host], gate:
            if host in paused:
                return
            if loop.time() >= deadline:
                failures["超出搜索时间预算"] += 1
                return
            try:
                results[index] = await fetch()
            except Exception as error:
                # Stop asking an unavailable provider for more search variants.
                # Do not log raw URLs or queries, which may contain reading history.
                if isinstance(error, httpx.HTTPError):
                    paused.add(host)
                reason = type(error).__name__
                if isinstance(error, httpx.HTTPStatusError):
                    reason = f"HTTP {error.response.status_code}"
                failures[f"{host} {reason}"] += 1

    tasks = [asyncio.create_task(worker(i, *job)) for i, job in enumerate(jobs)]
    try:
        _, pending = await asyncio.wait(tasks, timeout=max(0, deadline - loop.time()))
        if pending:
            failures["超出搜索时间预算"] += len(pending)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return results


async def find_catalog_candidates(
    book_name: str, *, resolver, headers, timeout: float, concurrency: int = 6, budget=None,
) -> List[str]:
    """Return ranked candidate URLs. Bound all searches and redirects as one operation."""
    name = book_name.strip()
    if not name:
        return []
    budget = 2 * timeout if budget is None else budget
    if (not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(budget) or budget <= 0
            or type(concurrency) is not int or concurrency < 1):
        raise ValueError("搜索超时、总时限和并发数必须大于零。")
    limit = min(6, concurrency)
    failures = Counter()
    hub = DirectSiteSearchHub(timeout=timeout)
    async with httpx.AsyncClient(
        headers=headers, timeout=timeout, follow_redirects=True, limits=httpx.Limits(max_connections=limit)
    ) as client:
        async def direct(config):
            rows = await hub.query_site(client, config, name)
            return [url for _, url, _ in rows]

        jobs = [(urlsplit(cfg["base_url"]).hostname, partial(direct, cfg)) for cfg in hub.SEARCH_ENDPOINTS]
        for term in _TERMS:
            query = quote(f"{name} {term}", safe="")
            providers = _PROVIDERS + (_SOGOU,) if term == "最新章节" else _PROVIDERS
            for template, selector in providers:
                url = template.format(query)
                jobs.append((urlsplit(url).hostname, partial(_search_page, client, url, selector)))

        started = asyncio.get_running_loop().time()
        # Leave part of the time budget for resolving already collected links.
        batches = await collect_by_host(jobs, limit, started + budget * 0.75, failures)
        candidates = {}
        for batch in batches:
            seen = set()
            for raw in batch or []:
                url = _canonical(raw)
                if not url or url in seen:
                    continue
                seen.add(url)
                candidates.setdefault(url, url)
                if len(seen) == _MAX_LINKS_PER_PAGE:
                    break

        redirects = []
        for url in candidates:
            if resolver.is_redirect_url(url):
                candidates[url] = None
                if len(redirects) < _MAX_REDIRECTS:
                    redirects.append(url)
        jobs = [(urlsplit(url).hostname, partial(resolver.resolve_single_url, url, client=client))
                for url in redirects]
        resolved = await collect_by_host(jobs, limit, started + budget, failures)
        for raw, target in zip(redirects, resolved):
            target = _canonical(target)
            if target and not resolver.is_redirect_url(target):
                candidates[raw] = target
            elif target:
                failures["未解析的跳转链接"] += 1

    if failures:
        _LOG.warning("部分目录检索未完成（%s）", "，".join(
            f"{reason} × {count}" for reason, count in sorted(failures.items())))
    return DomainStrategy.filter_and_sort_candidates([url for url in candidates.values() if url])
