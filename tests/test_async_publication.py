"""An export must not silently finish in the background after cancellation."""
import asyncio
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from core.chapter_storage import ChapterStorage
from core.safe_publish import capture_states, publish_async


def test_cache_miss_creates_no_chapter_tree(tmp_path):
    storage = ChapterStorage(tmp_path)
    assert storage.get_chapter("试验", 42, "张") is None
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("phase", ["format", "commit"])
def test_cancel_waits_for_staged_cleanup_or_returns_committed_version(tmp_path, phase):
    async def check():
        paths = [str(tmp_path / filename) for filename in ("book.txt", "other.txt")]
        for path in paths:
            Path(path).write_text("original")
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        resume = threading.Event()
        replace = os.replace
        event_thread = threading.get_ident()

        def pause():
            assert threading.get_ident() != event_thread
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)

        def write(staged):
            for path in paths:
                Path(staged[path]).write_text("new")
            if phase == "format":
                pause()

        def move(src, dst):
            if phase == "commit" and str(dst) == paths[1]:
                pause()
            replace(src, dst)

        with patch("core.safe_publish.os.replace", side_effect=move):
            task = asyncio.create_task(publish_async(paths, capture_states(paths), write))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
            finally:
                resume.set()
            if phase == "format":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
        for path in paths:
            backup = Path(path + ".bak")
            if phase == "format":
                assert Path(path).read_text() == "original"
                assert not backup.exists()
            else:
                assert Path(path).read_text() == "new"
                assert backup.read_text() == "original"
        assert not list(tmp_path.glob(".novel-stage-*"))

    asyncio.run(check())


def test_async_export_propagates_write_error_without_publishing(tmp_path):
    path = str(tmp_path / "book.txt")

    def fail(staged):
        Path(staged[path]).write_text("partial")
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        asyncio.run(publish_async([path], capture_states([path]), fail))
    assert not list(tmp_path.iterdir())
