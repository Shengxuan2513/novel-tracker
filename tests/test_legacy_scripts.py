"""Legacy maintenance commands must share the CLI safety and exit codes."""
import asyncio
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import cli
from core.formatters import TxtFormatter


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def entry(name):
    with patch.object(sys, "path", list(sys.path)):
        return runpy.run_path(str(SCRIPTS / f"{name}.py"))


@pytest.mark.parametrize("name", ["gap_filler", "book_health_auditor", "incremental_updater"])
def test_legacy_file_argument_is_mandatory(name):
    with patch.object(sys, "argv", [name]), patch.object(cli, "cmd_audit") as audit, \
            patch.object(cli, "cmd_update_file") as update:
        with pytest.raises(SystemExit) as exc:
            entry(name)["main"]()
        assert exc.value.code == 2
        audit.assert_not_called()
        update.assert_not_called()


@pytest.mark.parametrize("name,extra,threshold", [
    ("gap_filler", [], 300), ("book_health_auditor", ["--fix", "-t", "456"], 456),
])
def test_repair_reports_incomplete_result(name, extra, threshold):
    url = "https://catalog.test/book"
    report = {"repaired": 0, "remaining": 1}
    with patch.object(sys, "argv", [name, "书.txt", "-s", url] + extra), \
            patch("core.book_health_auditor.NovelHealthAuditor") as factory:
        worker = factory.return_value
        worker.repair_file = AsyncMock(return_value=report)
        with pytest.raises(SystemExit) as exc:
            entry(name)["main"]()
        assert exc.value.code == 2
        factory.assert_called_once_with(min_char_threshold=threshold)
        worker.repair_file.assert_awaited_once_with("书.txt", source_url=url)


def test_update_script_reports_failure_and_honors_limit():
    with patch.object(sys, "argv", ["update", "书.txt", "-c", "2"]), \
            patch("core.incremental_updater.IncrementalNovelUpdater") as factory:
        factory.return_value.update_book = AsyncMock(return_value=False)
        with pytest.raises(SystemExit) as exc:
            entry("incremental_updater")["main"]()
        assert exc.value.code == 2
        factory.assert_called_once_with(concurrency=2)


def test_legacy_gap_repair_verifies_local_title_before_fetch(tmp_path):
    path = tmp_path / "《山雨》.txt"
    TxtFormatter.export(path, {"title": "山雨", "author": "甲"}, [
        (1, "第1章", "雨声" * 240), (2, "第2章", "【暂缺】")])
    original = path.read_bytes()
    filler = entry("gap_filler")["NovelGapFiller"]
    _, items = filler(str(path)).identify_failed_chapters()
    assert [item["title"] for item in items] == ["第2章"]
    with patch("core.book_health_auditor.IncrementalNovelUpdater") as factory:
        with pytest.raises(ValueError, match="书名"):
            asyncio.run(filler(str(path), novel_name="他书").run_repair())
        factory.assert_not_called()
    assert path.read_bytes() == original
