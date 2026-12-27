"""Offline queue lifecycle and cancellation with real aiohttp routes."""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest.mock import AsyncMock, patch

import httpx
from aiohttp.test_utils import AioHTTPTestCase

from core.extraction_jobs import ExtractionQueue, result_status
from core.universal_engine import UniversalNovelExtractor
from core.url_classifier import InputType
from core.web_server import WebApp


class TestJobs(AioHTTPTestCase):
    async def get_application(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"NOVEL_TRACKER_DATA_DIR": temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.webapp = WebApp()
        self.entered = asyncio.Event()
        self.resume = asyncio.Event()
        self.done = []
        self.webapp.queue = ExtractionQueue(lambda: self, temp.name, capacity=2, history=2)
        return self.webapp.create_app()

    async def extract(self, input_target, log_callback, **kw):
        self.entered.set()
        await log_callback("正在获取 " + input_target)
        if input_target == "慢任务":
            await self.resume.wait()
        if input_target == "错误":
            raise ValueError("模拟异常")
        self.done.append(input_target)
        return {"txt": "《雨声》（未完整）.txt" if input_target == "残章" else "《雨声》.txt"}

    async def submit(self, title):
        response = await self.client.post("/api/jobs", json={"target": title})
        assert response.status == 202
        return "/api/jobs/" + (await response.json())["id"]

    async def finished(self, url):
        for _ in range(20):
            response = await self.client.get(url)
            data = await response.json()
            if data["state"] not in ("running", "queued", "cancelling"):
                return data
            await asyncio.sleep(0.01)
        raise AssertionError("job did not finish")

    async def test_duplicate_and_queue_limit(self):
        first = await self.submit("慢任务")
        await asyncio.wait_for(self.entered.wait(), timeout=2)
        assert first == await self.submit("慢任务")
        second = await self.submit("另一本")
        assert (await (await self.client.get(second)).json())["state"] == "queued"
        assert (await self.client.post("/api/jobs", json={"target": "超限"})).status == 429
        self.resume.set()
        assert (await self.finished(second))["state"] == "completed"
        assert self.done == ["慢任务", "另一本"]

    async def test_job_download_is_bound_to_the_published_version(self):
        directory = Path(self.webapp.output_dir)
        output = directory / "example.txt"
        output.write_bytes(b"original")
        self.webapp.queue = ExtractionQueue(
            lambda: SimpleNamespace(extract=AsyncMock(return_value={"txt": str(output)})),
            directory)
        url = await self.submit("雨声")
        job = await self.finished(url)
        version = job["versions"]["example.txt"]
        link = "/api/download/version/" + version + "/example.txt"
        assert await (await self.client.get(link)).read() == b"original"
        output.write_bytes(b"new")
        assert (await self.client.get(link)).status == 410
        detail = await (await self.client.get(url)).json()
        assert detail["versions"] == job["versions"]

    async def test_explicit_refresh_is_distinct_and_survives_retry(self):
        args = {"target": "慢任务", "refresh_chapters": True}
        invalid = await self.client.post("/api/jobs", json=dict(args, refresh_chapters="false"))
        assert invalid.status == 400
        normal = await self.submit("慢任务")
        refresh = await self.client.post("/api/jobs", json=args)
        refresh_id = (await refresh.json())["id"]
        assert normal != "/api/jobs/" + refresh_id
        assert self.webapp.queue.jobs[refresh_id].arguments["refresh_chapters"] is True
        self.resume.set()
        await self.finished("/api/jobs/" + refresh_id)
        retry = await self.client.post("/api/jobs/" + refresh_id + "/retry")
        job = self.webapp.queue.jobs[(await retry.json())["id"]]
        assert job.arguments["refresh_chapters"] is True

    async def test_cancel_queued_and_running_then_retry(self):
        first = await self.submit("慢任务")
        second = await self.submit("另一本")
        for url in (second, first):
            result = await self.client.post(url + "/cancel")
            assert (await result.json())["state"] == "cancelled"
            assert (await self.finished(url))["state"] == "cancelled"
        assert not self.done
        response = await self.client.post(second + "/retry")
        retry = "/api/jobs/" + (await response.json())["id"]
        assert (await self.finished(retry))["state"] == "completed"
        assert self.done == ["另一本"]
        assert (await self.client.get(first)).status == 404

    async def test_failures_release_queue_and_logs_survive_reload(self):
        failed = await self.finished(await self.submit("错误"))
        assert failed["state"] == "failed"
        assert "模拟异常" in failed["messages"][-1]
        partial = await self.finished(await self.submit("残章"))
        assert partial["state"] == "partial"
        assert partial["files"] == ["《雨声》（未完整）.txt"]
        jobs = (await (await self.client.get("/api/jobs")).json())["jobs"]
        assert [row["state"] for row in jobs] == ["partial", "failed"]
        assert all("messages" not in item for item in jobs)

    async def test_validation_and_shutdown(self):
        for payload in ([], {"target": " "}, {"target": "书", "formats": ["bad"]}):
            assert (await self.client.post("/api/jobs", json=payload)).status == 400
        url = await self.submit("慢任务")
        await self.webapp.queue.close()
        assert (await self.finished(url))["state"] == "cancelled"

    async def test_cancelling_actual_engine_drains_pending_chapters(self):
        engine = UniversalNovelExtractor()
        engine.classifier.classify = AsyncMock(return_value=(InputType.CATALOG_PAGE, {}))
        engine.catalog_extractor.discover_catalog = AsyncMock(return_value=(
            {"title": "雨声"}, [(n, f"第{n}章", "https://book.test/", n) for n in (1, 2, 3)]))
        self.webapp.queue.factory = lambda: engine
        pending = set()

        async def fetch(_, index, *args, **kwargs):
            pending.add(index)
            if len(pending) == 3:
                self.entered.set()
            try:
                await self.resume.wait()
            finally:
                pending.remove(index)

        engine.fetch_single_chapter = fetch
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
        with patch("httpx.AsyncClient", return_value=client):
            url = await self.submit("雨声")
            await asyncio.wait_for(self.entered.wait(), timeout=3)
            await self.client.post(url + "/cancel")
        assert not pending
        assert not list(Path(engine.output_dir).glob("*.txt"))


def test_markers_inside_title_do_not_change_status():
    assert result_status({"txt": "《（未完整）的旅途》.txt"}) == "completed"
