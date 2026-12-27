"""The standalone source export must not overwrite library or configuration files."""
import json
from pathlib import Path

import pytest

from core.legado_bridge import LegadoBridge
from core.safe_publish import capture_states


@pytest.mark.parametrize("filename", ["watchlist.json", "CONFIG.json", "source_cache.json", "notes.txt", "edit.json"])
def test_source_export_rejects_existing_unrelated_files(tmp_path, filename):
    target = tmp_path / filename
    target.write_bytes(b"{}")
    with pytest.raises(ValueError):
        LegadoBridge().export_sources(target)
    assert target.read_bytes() == b"{}"
    assert not list(tmp_path.glob("*.bak"))


def test_source_export_cannot_initialize_shelf_as_a_list(tmp_path):
    path = tmp_path / "watchlist.json"
    with pytest.raises(ValueError):
        LegadoBridge().export_sources(path)
    assert not path.exists()


def test_source_export_creates_new_file_and_reuses_identical_list(tmp_path):
    path = tmp_path / "subdir" / "书源.json"
    bridge = LegadoBridge()
    sources = bridge.generate_legado_book_sources()
    assert bridge.export_sources(path) == len(sources)
    assert json.loads(path.read_text(encoding="utf8")) == sources
    saved = capture_states([path])
    assert bridge.export_sources(str(path)) == len(sources)
    assert saved == capture_states([path])
    assert not Path(str(path) + ".bak").exists()


def test_cli_source_export_does_not_touch_network_or_other_processes(tmp_path, monkeypatch):
    import cli

    def unexpected(*args):
        pytest.fail("Export should only write the requested JSON")

    monkeypatch.setattr("core.legado_bridge.get_local_ip", unexpected)
    monkeypatch.setattr(cli, "stop_service", unexpected)
    path = tmp_path / "sources.json"
    cli.main(["legado", "-s", str(path)])
    assert json.loads(path.read_text(encoding="utf8")) == LegadoBridge().generate_legado_book_sources()
    for arguments in (["--stop", "--restart"], ["--restart", "-s"], ["--info", "--stop"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["reader", *arguments])
        assert exc.value.code == 2
