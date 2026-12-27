"""Offline regressions for catalog selection, publication and range caching."""
import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from core.catalog_quality import assess_catalog, matches_book
from core.export_guard import check_existing_exports
from core.formatters import EpubFormatter, JsonFormatter, TxtFormatter
from core.universal_engine import UniversalNovelExtractor
from core.url_classifier import InputType
from core.text_quality import is_placeholder

BODY = "山道已有薄霜，石桥暂缺的那块木板被人重新铺好了。" * 35
META = {"title": "山道", "author": "甲"}
URL = "https://books.test/catalog"


def catalog(*numbers):
    return [(i, f"第{n}章", f"https://books.test/{n}", n)
            for i, n in enumerate(numbers, 1)]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor(output_dir=str(tmp_path))

    async def fetch(name, index, title, url, *args, **kwargs):
        return index, title, BODY + title
    engine.fetch_single_chapter = AsyncMock(side_effect=fetch)
    return engine


def test_no_substring_or_unknown_author_match():
    assert matches_book(META, "《山 道》", "甲")
    assert not matches_book(META, "山")
    assert not matches_book({"title": "山道"}, "山道", "甲")
    assert not matches_book(META, "山道", "乙")
    assert assess_catalog(catalog(1, 3, 3, 999999)).missing == 1
    assert assess_catalog(catalog(1, 10**10)).missing == 10**10 - 2


def test_probe_never_uses_fallback_or_records_download_fingerprints(engine):
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    with patch("httpx.AsyncClient", return_value=client):
        assert not asyncio.run(engine.probe_catalog_usability("山道", URL, catalog(1, 2, 3)))
    engine.fetch_single_chapter.assert_not_called()


def test_repeated_preview_does_not_qualify_catalog(engine):
    with patch("core.universal_engine.fetch_complete_chapter", new=AsyncMock(return_value=BODY)):
        assert not asyncio.run(engine.probe_catalog_usability("山道", URL, catalog(1, 2, 3)))


def test_wrong_title_and_discontinuous_larger_catalog_lose(engine):
    rows = {
        "other": (dict(META, title="山道续集"), catalog(1, 2, 3, 4, 5, 6)),
        "sparse": (META.copy(), catalog(1, 3, 4, 5, 6)),
        "match": (META.copy(), catalog(1, 2, 3)),
    }
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=list(rows))
    engine.catalog_extractor.discover_catalog = AsyncMock(side_effect=rows.get)
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    paths = asyncio.run(engine.extract("山道", formats=["json"]))
    data = json.loads(Path(paths["json"]).read_text(encoding="utf8"))
    assert data["total_chapters"] == 3
    assert data["source_url"] == "match"
    assert data["complete"] is True
    assert engine.probe_catalog_usability.await_count == 2


def test_author_filter_resolves_ambiguity(engine):
    rows = {"a": (META, catalog(1, 2)), "b": (dict(META, author="乙"), catalog(1, 2, 3))}
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=list(rows))
    engine.catalog_extractor.discover_catalog = AsyncMock(side_effect=rows.get)
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    with pytest.raises(ValueError, match="同名"):
        asyncio.run(engine.extract("山道", formats=["txt"]))
    engine.fetch_single_chapter.assert_not_called()
    paths = asyncio.run(engine.extract("山道", formats=["txt"], author="甲"))
    assert "作者：甲" in Path(paths["txt"]).read_text(encoding="utf8")


def test_old_cache_cannot_rebind_to_different_book(engine):
    engine.source_cache.set("山道", URL, 3, "第3章", author="甲")
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(dict(META, author="乙"), catalog(1, 2, 3)))
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=[])
    assert not asyncio.run(engine.extract("山道", formats=["txt"]))
    assert engine.source_cache.get("山道")["author"] == "甲"
    engine.fetch_single_chapter.assert_not_called()


def test_internal_gap_published_separately_and_not_cached(engine, tmp_path):
    old = tmp_path / "《山道》.txt"
    old.write_bytes(b"full")
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(1, 3)))
    paths = asyncio.run(engine.extract(URL, formats=["txt", "json"]))
    assert old.read_bytes() == b"full"
    assert "未完整" in paths["txt"]
    assert "缺号" in json.loads(Path(paths["json"]).read_text(encoding="utf8"))["stop_reason"]
    assert engine.source_cache.get("山道") is None


def test_range_reads_only_selected_cache_rows(engine):
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(1, 2, 3)))
    engine.storage.save_chapter("山道", 2, "第2章", BODY, author="甲")
    with patch.object(engine.storage, "get_chapter", wraps=engine.storage.get_chapter) as get:
        paths = asyncio.run(engine.extract(URL, formats=["txt"], start_chapter=2, limit_chapters=1))
    assert "暂缺的那块" in Path(paths["txt"]).read_text(encoding="utf8")
    get.assert_called_once_with("山道", 2, "甲")
    engine.fetch_single_chapter.assert_not_called()
    assert engine.source_cache.get("山道") is None


@pytest.mark.parametrize("suffix,formatter", [("txt", TxtFormatter), ("epub", EpubFormatter), ("json", JsonFormatter)])
def test_protect_longer_book_and_other_author(tmp_path, suffix, formatter):
    path = tmp_path / ("book." + suffix)
    formatter.export(str(path), META, [(1, "第1章", BODY), (2, "第2章", BODY)])
    check_existing_exports([path], "山道", "甲", 2)
    with pytest.raises(ValueError, match="多于"):
        check_existing_exports([path], "山道", "甲", 1)
    with pytest.raises(ValueError, match="作者"):
        check_existing_exports([path], "山道", "乙", 3)


@pytest.mark.parametrize("cache_count", [2, 3])
def test_duplicate_body_cannot_become_complete_on_retry(tmp_path, monkeypatch, cache_count):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    engine = UniversalNovelExtractor(output_dir=str(tmp_path))
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(1, 2, 3)))
    engine.router.fallback_route = AsyncMock(return_value=(None, ""))
    for i in range(1, cache_count + 1):
        engine.storage.save_chapter("山道", i, f"第{i}章", BODY, author="甲")
    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(500))
    with patch("httpx.AsyncClient", side_effect=lambda **kw: client_class(transport=transport, **kw)), \
            patch("core.universal_engine.fetch_complete_chapter", new=AsyncMock(return_value=BODY)) as fetch, \
            patch("core.universal_engine.asyncio.sleep", new=AsyncMock()):
        paths = asyncio.run(engine.extract(URL, formats=["json"]))
    assert fetch.await_count > 0
    data = json.loads(Path(paths["json"]).read_text(encoding="utf8"))
    assert not data["complete"]
    assert is_placeholder(data["chapters"][2]["paragraphs"][0])
    assert "未完整" in paths["json"]
    assert not (tmp_path / "《山道》.json").exists()


def test_sample_receives_verified_catalog_author(engine):
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=[URL])
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META, catalog(1, 2)))
    sample = AsyncMock(side_effect=[BODY + "初", BODY + "终"])
    with patch("core.universal_engine.fetch_complete_chapter", sample):
        selected = asyncio.run(engine.select_catalog("山道", "甲", AsyncMock()))
    assert selected[2] == URL
    assert [call.kwargs["expected_book"] for call in sample.await_args_list] == [META, META]


def test_validation_deadline_keeps_verified_catalog_and_drains_slow_one(engine):
    engine.timeout = 0.05
    slow = "https://slow.test/catalog?private=1"
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=[slow, URL])
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    log = AsyncMock()
    cancelled = []

    async def discover(url):
        if url == slow:
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.append(url)
        return META, catalog(1, 2)

    engine.catalog_extractor.discover_catalog = discover
    selected = asyncio.run(engine.select_catalog("山道", "甲", log))
    assert selected[2] == URL
    assert cancelled == [slow]
    messages = "".join(call.args[0] for call in log.await_args_list)
    assert "时间预算" in messages
    assert "private" not in messages


def test_catalog_verification_limits_parallelism_but_preserves_search_order(engine):
    urls = [f"https://{site}.test/book/{n}" for n in (1, 2) for site in "abcdef"]
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=urls + urls)
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    active, visited, counts = set(), [], []

    async def discover(url):
        site = url.split("/")[2]
        if site in active:
            counts.append(-1)
        active.add(site)
        counts.append(len(active))
        visited.append(url)
        await asyncio.sleep(0.01 if url == urls[0] else 0)
        active.discard(site)
        return META, catalog(1, 2)

    engine.catalog_extractor.discover_catalog = discover
    selected = asyncio.run(engine.select_catalog("山道", "", AsyncMock()))
    assert selected[2] == urls[0]
    assert sorted(visited) == sorted(urls)
    assert min(counts) == 1 and max(counts) == 3


def test_anonymous_larger_source_cannot_displace_verified_author(engine):
    candidates = {"a": (META, catalog(1, 3)), "b": ({"title": "山道"}, catalog(1, 2, 3, 4))}
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=list(candidates))
    engine.catalog_extractor.discover_catalog = AsyncMock(side_effect=candidates.get)
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    assert asyncio.run(engine.select_catalog("山道", "", AsyncMock()))[2] == "a"


def test_rejects_shortened_catalog_before_sampling_and_explains_rejections(engine):
    engine.source_cache.set("山道", URL, 4, "第4章", author="甲")
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=["https://[", "other"])
    engine.catalog_extractor.discover_catalog = AsyncMock(
        side_effect=[(META, catalog(1, 2)), (dict(META, author="乙"), catalog(1, 2, 3, 4))])
    engine.probe_catalog_usability = AsyncMock()
    log = AsyncMock()
    assert asyncio.run(engine.select_catalog("山道", "", log)) == ({}, [], "")
    engine.probe_catalog_usability.assert_not_awaited()
    messages = "".join(call.args[0] for call in log.await_args_list)
    assert "短于历史目录" in messages
    assert "书名或作者不符" in messages
    assert "目录网址无效" in messages


def test_latest_chapters_only_lose_to_a_shorter_complete_index(engine):
    candidates = {
        "new": (META.copy(), catalog(*range(101, 107))),
        "full": (META.copy(), catalog(*range(1, 6))),
    }
    engine.find_authentic_catalog_candidates = AsyncMock(return_value=list(candidates))
    engine.catalog_extractor.discover_catalog = AsyncMock(side_effect=candidates.get)
    engine.probe_catalog_usability = AsyncMock(return_value=True)
    assert asyncio.run(engine.select_catalog("山道", "甲", AsyncMock()))[2] == "full"


def test_missing_start_is_partial_but_explicit_range_is_not(engine):
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(side_effect=lambda *a, **kw: (
        META.copy(), catalog(101, 102, 103)))
    paths = asyncio.run(engine.extract(URL, formats=["json"]))
    assert "未完整" in paths["json"]
    assert "100 个缺号" in json.loads(Path(paths["json"]).read_text(encoding="utf8"))["stop_reason"]
    assert not engine.source_cache.get("山道")
    ranged = asyncio.run(engine.extract(URL, formats=["json"], start_chapter=2, limit_chapters=1))
    assert "未完整" not in ranged["json"]
    assert "章节范围2-2" in ranged["json"]


def test_conflicting_sample_cannot_be_outvoted_by_two_valid_ones(engine):
    async def conflict(_, url, *args, **kwargs):
        from core.exceptions import BookIdentityConflict, DataIncompleteError
        if url.endswith("/4"):
            raise DataIncompleteError("第4章", url, 0, "作者冲突") from BookIdentityConflict("作者冲突")
        return BODY + url

    with patch("core.universal_engine.fetch_complete_chapter", new=conflict):
        assert not asyncio.run(engine.probe_catalog_usability("山道", URL, catalog(*range(1, 7)), "甲"))


def test_source_cache_keeps_distinct_titles_inside_brackets(engine):
    from sources.matching import mentions_book

    marked = "重读《春秋》"
    plain = "重读春秋"
    engine.source_cache.set("《重读《春秋》》", URL, 3, author="甲")
    assert engine.source_cache.get(marked)["catalog_url"] == URL
    assert engine.source_cache.get(plain) is None
    assert mentions_book(marked, "《重读《春秋》》最新章节")
    assert not mentions_book(plain, "《重读《春秋》》最新章节")
    assert not mentions_book("春秋", "《重读《春秋》》最新章节")
    assert not mentions_book(marked, "《重读《春秋》》和《其他》")


def test_refresh_only_replaces_verified_chapters_in_the_requested_range(engine):
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(1, 2)))
    for n in (1, 2):
        engine.storage.save_chapter("山道", n, f"第{n}章", BODY + "旧版", author="甲")
    engine.fetch_single_chapter = UniversalNovelExtractor.fetch_single_chapter.__get__(engine)
    with patch("core.universal_engine.fetch_complete_chapter", new=AsyncMock(return_value=BODY + "新版")) as fetch:
        args = dict(start_chapter=2, limit_chapters=1, formats=["txt"])
        paths = asyncio.run(engine.extract(URL, refresh_chapters=True, **args))
        assert "新版" in Path(paths["txt"]).read_text(encoding="utf8")
        assert engine.storage.get_chapter("山道", 1, "甲")["content"] == BODY + "旧版"
        assert engine.storage.get_chapter("山道", 2, "甲")["content"] == BODY + "新版"
        asyncio.run(engine.extract(URL, **args))
        fetch.assert_awaited_once()


@pytest.mark.parametrize("last", [3, 4])
def test_missing_body_records_catalog_position_without_mutating_source_metadata(engine, last):
    metadata = dict(META)
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(metadata, catalog(1, 2, last)))
    engine.fetch_single_chapter = AsyncMock(side_effect=lambda _, i, title, *args, **kw: (
        i, title, "【暂缺】" if i == 3 else BODY + title))
    paths = asyncio.run(engine.extract(URL, formats=["json"]))
    book = json.loads(Path(paths["json"]).read_text(encoding="utf8"))
    assert book["complete"] is False
    assert "1 章暂缺" in book["stop_reason"] and "目录位置 3" in book["stop_reason"]
    assert ("缺号" in book["stop_reason"]) == (last == 4)
    assert metadata == META


def test_slow_cache_read_allows_cancellation_before_download(engine):
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(*range(1, 100))))
    release = threading.Event()
    reads = []

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        main_thread = threading.get_ident()

        def read(name, index, author):
            reads.append((index, threading.get_ident()))
            if index == 1:
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=3)
            return None

        engine.storage.get_chapter = read
        task = asyncio.create_task(engine.extract(URL))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert all(thread_id != main_thread for _, thread_id in reads)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()

    asyncio.run(scenario())
    assert 1 <= len(reads) <= 32
    engine.fetch_single_chapter.assert_not_called()


def test_parallel_cache_reads_still_deduplicate_in_catalog_order(engine):
    from core.content_fingerprint import ContentFingerprintValidator

    chapters = catalog(*range(1, 41))
    for index in (1, 9, 17, 33):
        engine.storage.save_chapter("山道", index, f"第{index}章", BODY, author="甲")
    hits = asyncio.run(engine._load_cached_chapters("山道", "甲", chapters, ContentFingerprintValidator()))
    assert list(hits) == [1, 9]


def test_failed_refresh_keeps_last_saved_copy(engine):
    engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
    engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(META.copy(), catalog(1)))
    engine.storage.save_chapter("山道", 1, "第1章", BODY, author="甲")
    engine.fetch_single_chapter = UniversalNovelExtractor.fetch_single_chapter.__get__(engine)
    engine.router.fallback_route = AsyncMock(side_effect=ValueError("offline"))
    with patch("core.universal_engine.fetch_complete_chapter", new=AsyncMock(side_effect=OSError())), \
            patch("core.universal_engine.asyncio.sleep", new=AsyncMock()):
        assert not asyncio.run(engine.extract(URL, refresh_chapters=True))
    assert engine.storage.get_chapter("山道", 1, "甲")["content"] == BODY
