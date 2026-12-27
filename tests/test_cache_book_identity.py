"""Overlapping titles must not silently share chapters or destroy old caches."""
import json
from pathlib import Path

from core.chapter_storage import ChapterStorage


def test_nested_brackets_are_part_of_the_title(tmp_path):
    storage = ChapterStorage(tmp_path)
    for title, text in (("我在《春秋》里", "第一本"), ("我在春秋里", "第二本")):
        storage.save_chapter(title, 1, "第1章", text, author="甲")
    assert storage.get_chapter("《我在《春秋》里》", 1, "甲")["content"] == "第一本"
    assert storage.get_chapter("《我在春秋里》", 1, "甲")["content"] == "第二本"
    assert storage.get_chapter("我在《春秋》里", 1, "甲")["book_name"] == "我在《春秋》里"


def test_old_plain_cache_remains_readable_but_not_for_a_nested_title(tmp_path):
    storage = ChapterStorage(tmp_path)
    directory = tmp_path / "我在春秋里_c9d757b9" / "chapters"
    directory.mkdir(parents=True)
    path = directory / "00001.json"
    row = {"index": 1, "author": "甲", "title": "第1章", "content": "旧缓存", "complete": True}
    path.write_text(json.dumps(row), encoding="utf-8")
    before = path.read_bytes()
    assert storage.get_chapter("《我在春秋里》", 1, "甲") == row
    assert storage.get_chapter("我在《春秋》里", 1, "甲") is None
    assert path.read_bytes() == before


def test_wrong_title_in_a_copied_cache_row_is_ignored(tmp_path):
    storage = ChapterStorage(tmp_path)
    folder = Path(storage.get_chapters_dir("山外", "甲"))
    path = folder / "00001.json"
    row = {"book_name": "山里", "author": "甲", "index": 1, "title": "第1章",
           "content": "雨过天晴。" * 40, "complete": True}
    path.write_text(json.dumps(row), encoding="utf-8")
    assert storage.get_chapter("山外", 1, "甲") is None
    assert storage.get_cached_indices("山外", "甲") == set()
    assert path.exists()
