"""Exercise the actual application's middleware and bookshelf endpoints offline."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import AioHTTPTestCase

from core.web_server import WebApp


class TestShelfAPI(AioHTTPTestCase):
    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"NOVEL_TRACKER_DATA_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.dashboard = WebApp()
        self.dashboard.official_prober.probe = AsyncMock(return_value={"official_chapter": "暂无官方数据"})
        self.dashboard.sources_manager.search_novel = AsyncMock(return_value=(None, []))
        self.dashboard.notifier.notify_update = self.notify = Mock()
        return self.dashboard.create_app()

    async def test_no_official_data_is_not_evidence_of_a_book(self):
        response = await self.client.post("/api/bookshelf/add", json={"name": "雨声"})
        assert response.status == 422
        assert self.dashboard.tracker.get_all() == []

    async def test_corrupt_shelf_does_not_break_file_list(self):
        path = self.root / "watchlist.json"
        path.write_bytes(b"{")
        response = await self.client.get("/api/bookshelf")
        assert response.status == 409
        assert ".bak" in (await response.json())["message"]
        assert (await self.client.get("/api/files")).status == 200
        assert path.read_bytes() == b"{"

    async def test_same_title_conflict_is_actionable(self):
        self.dashboard.tracker.add_book("雨声", author="甲")
        self.dashboard.sources_manager.search_novel.return_value = (
            SimpleNamespace(author="乙", latest_chapter_title="第2章", latest_chapter_num=2,
                            latest_chapter_url="", source_name="演示"), [])
        response = await self.client.post("/api/bookshelf/add", json={"name": "雨声"})
        assert response.status == 409
        assert "作者" in (await response.json())["message"]
        assert self.dashboard.tracker.get_book("雨声")["author"] == "甲"

    async def test_epilogue_and_preface_do_not_override_numbered_progress(self):
        self.dashboard.tracker.add_book("雨声", author="甲", latest_chapter="第1章", latest_chapter_num=1)
        self.dashboard.source_cache.set("雨声", "https://example.test/catalog", 3, "番外", author="甲")
        self.dashboard.catalog_extractor.discover_catalog = AsyncMock(return_value=(
            {"title": "雨声", "author": "甲"},
            [(1, "第2章", "/2", 2), (2, "终章", "/3", 999998), (3, "序章", "/0", 0)]))
        response = await self.client.post("/api/bookshelf/check", json={})
        assert (await response.json())["updates"] == 1
        assert self.dashboard.tracker.get_book("雨声")["last_known_chapter_num"] == 2
        self.notify.assert_called_once()

    async def test_wrong_author_does_not_update_progress(self):
        self.dashboard.tracker.add_book("雨声", author="甲", latest_chapter="第1章", latest_chapter_num=1)
        self.dashboard.sources_manager.search_novel.return_value = (
            SimpleNamespace(author="乙", latest_chapter_title="第2章", latest_chapter_num=2,
                            latest_chapter_url="", source_name="演示"), [])
        response = await self.client.post("/api/bookshelf/check", json={})
        assert (await response.json())["unavailable"] == ["雨声"]
        assert self.dashboard.tracker.get_book("雨声")["last_known_chapter_num"] == 1
        self.notify.assert_not_called()

    async def test_late_search_after_refollow_is_ignored(self):
        self.dashboard.tracker.add_book("雨声", author="甲", latest_chapter="第1章", latest_chapter_num=1)

        async def slow_search(name):
            self.dashboard.tracker.remove_book(name)
            self.dashboard.tracker.add_book(name, author="乙")
            return SimpleNamespace(author="甲", latest_chapter_title="第2章", latest_chapter_num=2,
                                   latest_chapter_url="", source_name="演示"), []

        self.dashboard.sources_manager.search_novel = slow_search
        response = await self.client.post("/api/bookshelf/check", json={})
        assert (await response.json())["updates"] == 0
        assert self.dashboard.tracker.get_book("雨声")["last_known_chapter_num"] == 0
        self.notify.assert_not_called()

    async def test_bad_author_rejected_before_stream(self):
        for author in (42, None, "名" * 101):
            response = await self.client.post("/api/extract", json={"target": "雨声", "author": author})
            assert response.status == 400
