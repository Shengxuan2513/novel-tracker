"""An unchanged re-export should not use up the last known-good backup."""
from pathlib import Path
import shutil
import zipfile

import pytest

from core.formatters import EpubFormatter, JsonFormatter, TxtFormatter
from core.safe_publish import ConcurrentBookChange, capture_states, publish_outputs


@pytest.mark.parametrize("suffix,formatter", [
    ("txt", TxtFormatter), ("json", JsonFormatter), ("epub", EpubFormatter),
])
def test_unchanged_output_preserves_backup_and_file_version(tmp_path, suffix, formatter):
    book = tmp_path / ("book." + suffix)
    backup = tmp_path / ("book." + suffix + ".bak")
    meta = {"title": "山雨", "author": "甲"}
    first = [(1, "第1章", "雪夜" * 300)]
    second = [(1, "第1章", "风雪" * 300)]
    formatter.export(str(book), meta, first)
    original = book.read_bytes()
    formatter.export(str(book), meta, second)
    updated = book.read_bytes()
    assert original != updated and backup.read_bytes() == original
    state = capture_states([book, backup])
    formatter.export(str(book), meta, second)
    assert capture_states([book, backup]) == state
    assert book.read_bytes() == updated and backup.read_bytes() == original
    formatter.export(str(book), dict(meta, author="乙"), second)
    assert backup.read_bytes() == updated
    assert book.read_bytes() != updated


def test_mixed_batch_only_publishes_files_that_changed(tmp_path):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(b"same")
    b.write_bytes(b"old")
    expected = capture_states([a, b])
    with publish_outputs([a, b], expected=expected) as staged:
        Path(staged[str(a)]).write_bytes(b"same")
        Path(staged[str(b)]).write_bytes(b"new")
    assert capture_states([a])[str(a)] == expected[str(a)]
    assert not (tmp_path / "a.txt.bak").exists()
    assert (tmp_path / "b.txt.bak").read_bytes() == b"old"
    assert b.read_bytes() == b"new"


def test_valid_epub_can_replace_broken_archive_with_backup(tmp_path):
    path = tmp_path / "old.epub"
    path.write_bytes(b"invalid")
    EpubFormatter.export(str(path), {"title": "山雨"}, [(1, "第1章", "夜色")])
    assert zipfile.is_zipfile(path)
    assert (tmp_path / "old.epub.bak").read_bytes() == b"invalid"


def test_manual_edit_during_backup_is_not_published_over(tmp_path, monkeypatch):
    book = tmp_path / "book.txt"
    book.write_bytes(b"original")
    previous = tmp_path / "book.txt.bak"
    previous.write_bytes(b"previous edition")
    copy = shutil.copyfile

    def edit_during_copy(source, destination):
        copy(source, destination)
        if source == book:
            book.write_bytes(b"saved by external editor")

    monkeypatch.setattr(shutil, "copyfile", edit_during_copy)
    with pytest.raises(ConcurrentBookChange):
        with publish_outputs([book], expected=capture_states([book])) as staged:
            Path(staged[str(book)]).write_bytes(b"replacement")
    assert book.read_bytes() == b"saved by external editor"
    assert previous.read_bytes() == b"previous edition"
    assert not list(tmp_path.glob(".novel-stage-*"))
