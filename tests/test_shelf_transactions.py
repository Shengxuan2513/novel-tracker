"""Regression coverage for simultaneous web and CLI access to shared JSON state."""

import json
import multiprocessing
from pathlib import Path
from unittest.mock import patch

import pytest

from core.json_store import InvalidRecordFile
from core.safe_publish import ConcurrentBookChange
from core.source_cache import SourceCache
from core.tracker import BookAuthorConflict, NovelTracker


def _follow_concurrently(path, worker, ready):
    # All instances start with exactly the same stale snapshot.
    shelf = NovelTracker(path)
    ready.wait(timeout=20)
    for index in range(4):
        shelf.add_book(f"书{worker}-{index}")


def _read_concurrently(path, ready):
    shelf = NovelTracker(path)
    ready.wait(timeout=20)
    for _ in range(100):
        assert all(book["book_name"].startswith("书") for book in shelf.get_all())


def test_processes_preserve_each_others_additions(tmp_path):
    path = tmp_path / "watchlist.json"
    context = multiprocessing.get_context("spawn")
    ready = context.Barrier(4)
    processes = [context.Process(target=_follow_concurrently, args=(path, i, ready)) for i in range(3)]
    processes.append(context.Process(target=_read_concurrently, args=(path, ready)))
    for process in processes:
        process.start()
    try:
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
    assert set(NovelTracker(path).data) == {f"书{i}-{j}" for i in range(3) for j in range(4)}


def test_long_lived_reader_and_cli_see_all_changes(tmp_path):
    path = tmp_path / "watchlist.json"
    web, cli = NovelTracker(path), NovelTracker(path)
    cli.add_book("甲")
    web.add_book("乙")
    assert [b["book_name"] for b in cli.get_all()] == ["甲", "乙"]
    assert cli.remove_book("乙")
    assert web.get_book("乙") is None
    assert not web.remove_book("乙")
    assert web.get_book("甲")["book_name"] == "甲"


def test_late_check_cannot_resurrect_unfollowed_book(tmp_path):
    path = tmp_path / "watchlist.json"
    web = NovelTracker(path)
    web.add_book("甲", latest_chapter="第1章", latest_chapter_num=1)
    cli = NovelTracker(path)
    assert cli.remove_book("甲")
    assert web.check_and_update("甲", "第2章", 2) == (False, None)
    assert web.get_all() == []


def test_conflict_recomputes_notification_from_new_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "watchlist.json"
    reader = NovelTracker(path)
    reader.add_book("雨声", latest_chapter="第1章", latest_chapter_num=1)
    publisher = NovelTracker(path)
    original_write = reader._write

    def during_write(records, expected):
        monkeypatch.setattr(reader, "_write", original_write)
        assert publisher.check_and_update("雨声", "第3章", 3) == (True, "第1章")
        original_write(records, expected)

    monkeypatch.setattr(reader, "_write", during_write)
    assert reader.check_and_update("雨声", "第2章", 2) == (False, "第3章")
    assert reader.get_book("雨声")["last_known_chapter_num"] == 3


def test_refollow_does_not_lose_metadata_or_progress(tmp_path):
    path = tmp_path / "watchlist.json"
    tracker = NovelTracker(path)
    previous = tracker.add_book(
        "雨声", "作者", "第12章", 12, "https://novel.test/12", "主站",
        official_chapter="第14章", official_chapter_num=14, official_source="首发",
        catalog_url="https://novel.test/catalog",
    )
    tracker.add_book("雨声")
    tracker.add_book("雨声", author="未知", latest_chapter="第11章", latest_chapter_num=11,
                     catalog_url="https://old.test/catalog")
    tracker.check_and_update("雨声", official_chapter="暂无官方数据", official_source="官方首发站")
    tracker.check_and_update("雨声", official_chapter="第5章", official_chapter_num=5)
    fresh = NovelTracker(path).get_book("雨声")
    for key in previous:
        if key != "last_checked_at":
            assert previous[key] == fresh[key], key
    assert fresh["gap_chapters"] == 2
    assert tracker.check_and_update("雨声", "第13章", 13) == (True, "第12章")
    assert tracker.get_book("雨声")["gap_chapters"] == 1


def test_unknown_official_progress_remains_unknown(tmp_path):
    tracker = NovelTracker(tmp_path / "watchlist.json")
    entry = tracker.add_book("甲", latest_chapter="第2章", latest_chapter_num=2)
    assert entry["official_chapter"] == ""
    assert entry["official_chapter_num"] == 0
    assert tracker.check_and_update("甲", "", 4) == (False, "第2章")
    assert tracker.get_book("甲")["last_known_chapter_num"] == 2


def test_same_title_different_author_is_not_overwritten(tmp_path):
    tracker = NovelTracker(tmp_path / "watchlist.json")
    original = tracker.add_book("雨声", author="甲")
    with pytest.raises(BookAuthorConflict):
        tracker.add_book("雨声", author="乙", latest_chapter="第100章", latest_chapter_num=100)
    assert tracker.get_book("雨声") == original


def test_stale_explicit_save_requires_reload(tmp_path):
    path = tmp_path / "watchlist.json"
    first, second = NovelTracker(path), NovelTracker(path)
    first.add_book("甲")
    second.data["乙"] = {"book_name": "乙"}
    with pytest.raises(ConcurrentBookChange):
        second.save()
    second.load()
    assert set(second.data) == {"甲"}
    second.data["甲"]["note"] = "读到第3章"
    second.save()
    assert first.get_book("甲")["note"] == "读到第3章"


def test_legacy_book_retains_custom_fields(tmp_path):
    path = tmp_path / "watchlist.json"
    path.write_text(json.dumps({"雨声": {
        "book_name": "雨声", "last_known_chapter": "第3章", "last_known_chapter_num": 3,
        "personal_notes": ["保留我"]
    }}), encoding="utf-8-sig")
    tracker = NovelTracker(path)
    assert tracker.check_and_update("雨声", "第4章", 4) == (True, "第3章")
    assert tracker.get_book("雨声")["personal_notes"] == ["保留我"]


@pytest.mark.parametrize("raw", [b'{', b'null', b'{"bad": 42}', b'{"a": {}, "a": {}}', b'', b'\xff'])
def test_broken_watchlist_never_replaces_good_backup(tmp_path, raw):
    path = tmp_path / "watchlist.json"
    backup = Path(str(path) + ".bak")
    path.write_bytes(raw)
    backup.write_bytes(b'{"A":{"book_name":"A"}}')
    tracker = NovelTracker(path)
    for operation in (tracker.get_all, tracker.save, lambda: tracker.add_book("乙")):
        with pytest.raises(InvalidRecordFile, match="bak"):
            operation()
    assert path.read_bytes() == raw
    assert backup.read_bytes() == b'{"A":{"book_name":"A"}}'
    path.write_bytes(backup.read_bytes())
    assert tracker.get_book("A")["book_name"] == "A"


def test_damaged_optional_cache_is_ignored_but_not_replaced(tmp_path):
    path = tmp_path / "cache.json"
    path.write_bytes(b'{"invalid":')
    with pytest.warns(RuntimeWarning, match="cache.json"):
        cache = SourceCache(path)
        assert cache.get("甲") is None
        cache.set("甲", "https://novel.test/", 1, "第1章")
        assert not cache.get_all()
    assert path.read_bytes() == b'{"invalid":'


def test_cache_add_and_remove_stay_visible_across_instances(tmp_path):
    path = tmp_path / "cache.json"
    web, worker = SourceCache(path), SourceCache(path)
    first = worker.set("《甲》", "https://novel.test/A", 12, "第12章")
    web.set("乙", "https://novel.test/B", 5, "第5章")
    assert web.get("甲") == first
    assert worker.remove("乙")
    assert web.get_all() == {"甲": first}


@pytest.mark.parametrize("store", [NovelTracker, SourceCache])
def test_publish_failure_retains_original_in_memory_and_on_disk(tmp_path, store):
    path = tmp_path / "state.json"
    instance = store(path)

    def add(name):
        if store is NovelTracker:
            instance.add_book(name)
        else:
            instance.set(name, "https://novel.test/", 5, "第5章")

    add("甲")
    original = path.read_bytes()
    with patch("core.safe_publish.os.replace", side_effect=OSError("disk full")):
        if store is SourceCache:
            with pytest.warns(RuntimeWarning, match="disk full"):
                add("乙")
        else:
            with pytest.raises(OSError, match="disk full"):
                add("乙")
    assert path.read_bytes() == original
    assert set(instance.data) == {"甲"}
    assert not list(tmp_path.glob(".novel-stage-*"))


def test_refollow_blocks_older_probe_for_different_author(tmp_path):
    path = tmp_path / "watchlist.json"
    slow_check = NovelTracker(path)
    first = slow_check.add_book("同名", author="甲", latest_chapter="第8章", latest_chapter_num=8)
    other = NovelTracker(path)
    other.remove_book("同名")
    second = other.add_book("同名", author="乙", latest_chapter="第1章", latest_chapter_num=1)
    assert first["follow_id"] != second["follow_id"]
    assert slow_check.check_and_update(
        "同名", "第9章", 9, expected_follow_id=first["follow_id"]
    ) == (False, None)
    assert slow_check.get_book("同名") == second


def test_cache_resists_author_collision_and_late_old_directory(tmp_path):
    cache = SourceCache(tmp_path / "cache.json")
    first = cache.set("同名", "https://novel.test/A", 20, "第20章", author="甲")
    cache.set("同名", "https://novel.test/B", 25, "第25章", author="乙")
    cache.set("同名", "https://novel.test/C", 10, "第10章", author="甲")
    assert cache.get("同名", author="乙") is None
    assert cache.get("同名", author="甲") == first


def test_unreadable_optional_cache_is_a_miss(tmp_path):
    path = tmp_path / "cache.json"
    path.mkdir()
    with pytest.warns(RuntimeWarning, match="cache.json"):
        cache = SourceCache(path)
        assert cache.get("甲") is None
        cache.set("甲", "https://novel.test/A", 1)
    assert path.is_dir()


def test_special_titles_do_not_block_real_updates(tmp_path):
    tracker = NovelTracker(tmp_path / "watchlist.json")
    tracker.add_book("雨声", latest_chapter="第10章", latest_chapter_num=10)
    assert tracker.check_and_update("雨声", "终章", 999998) == (False, "第10章")
    assert tracker.check_and_update("雨声", "第11章", 11) == (True, "第10章")


def test_old_special_chapter_and_fabricated_official_progress_can_recover(tmp_path):
    path = tmp_path / "watchlist.json"
    path.write_text(json.dumps({"雨声": {
        "book_name": "雨声", "last_known_chapter": "终章", "last_known_chapter_num": 999998,
        "official_source": "官方首发站", "official_url": "", "official_time": "正版连载中",
        "official_chapter": "终章", "official_chapter_num": 999998
    }}), encoding="utf-8")
    raw = path.read_bytes()
    tracker = NovelTracker(path)
    assert tracker.get_book("雨声")["official_chapter"] == ""
    assert path.read_bytes() == raw
    tracker.check_and_update("雨声", "第12章", 12, official_chapter="第15章", official_chapter_num=15)
    assert tracker.get_book("雨声")["gap_chapters"] == 3


@pytest.mark.parametrize("number", ["NaN", "1e999"])
def test_invalid_cache_number_does_not_break_publication(tmp_path, number):
    path = tmp_path / "cache.json"
    raw = ('{"a":{"success_rate":' + number + '}}').encode()
    path.write_bytes(raw)
    with pytest.warns(RuntimeWarning, match="cache.json"):
        SourceCache(path).set("甲", "https://novel.test/a", 12, "第12章")
    assert path.read_bytes() == raw


def test_late_cache_of_same_size_cannot_reduce_latest_chapter(tmp_path):
    cache = SourceCache(tmp_path / "cache.json")
    latest = cache.set("雨声", "https://novel.test/a", 20, "第25章")
    cache.set("雨声", "https://novel.test/b", 20, "第20章")
    assert cache.get("雨声") == latest
