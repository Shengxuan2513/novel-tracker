"""Offline notification and CLI failure handling, with no outgoing calls."""
import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

from aiohttp.test_utils import TestClient, TestServer
import httpx
import pytest

import cli
from core.notifier import NotificationDeliveryError, Notifier
from core.tracker import NovelTracker
from core.web_server import WebApp
from sources import NovelSearchResult, SourceManager


HOOK = "https://notify.test/private-key"
CONFIG = {"custom_webhook_url": HOOK, "enable_desktop_notification": False}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    directory = tmp_path / "数据 [隔离] #"
    directory.mkdir()
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(directory))
    monkeypatch.chdir(tmp_path)
    post = Mock(return_value=httpx.Response(503, text="private-key"))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(Notifier, "_send_desktop_notification",
                        lambda *_: pytest.fail("Unexpected desktop notification"))
    hit = NovelSearchResult.create("长河", "江岸", "第2章", "https://book.test/2", "", "", "目录", "book.test")
    search = AsyncMock(return_value=(hit, [hit]))
    monkeypatch.setattr(SourceManager, "search_novel", search)
    tracker = NovelTracker()
    tracker.add_book("长河", "江岸", "第1章", 1)
    return directory / "config.json", tracker, post, search


@pytest.mark.parametrize("raw", [
    "{", "[]", "null", '{"enable_desktop_notification":"false"}', '{"enable_desktop_notification":0}',
    '{"pushplus_token": 42}', '{"serverchan_sendkey":null}', '{"custom_webhook_url":"private-key"}',
    '{"custom_webhook_url":"https://user:private-key@notify.test/"}',
    '{"custom_webhook_url":"https://notify.test:99999/"}',
    '{"enable_desktop_notification":false,"enable_desktop_notification":true}', '{"ignored":NaN}',
])
def test_bad_config_stops_before_progress_or_external_work(isolated, raw, monkeypatch, capsys):
    path, tracker, post, search = isolated
    path.write_text(raw, encoding="utf-8")
    before = Path(tracker.storage_path).read_bytes()
    monkeypatch.setattr(sys, "argv", ["novel-tracker", "check"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    text = capsys.readouterr().out
    assert "config.json" in text and "private-key" not in text
    assert Path(tracker.storage_path).read_bytes() == before
    assert path.read_text(encoding="utf-8") == raw
    post.assert_not_called()
    search.assert_not_awaited()


def test_bom_and_http_failure_are_reported_without_retries(isolated, capsys, monkeypatch):
    path, tracker, post, _ = isolated
    path.write_text(json.dumps(CONFIG), encoding="utf-8-sig")
    monkeypatch.setattr(sys, "argv", ["novel-tracker", "check"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
    assert tracker.get_book("长河")["last_known_chapter_num"] == 2
    text = capsys.readouterr().out
    assert "进度已保存，通知未送达" in text and "HTTP 503" in text
    assert "private-key" not in text and "notify.test" not in text
    cli.main()
    post.assert_called_once()


def test_config_reread_without_web_restart_and_no_secret_in_response(isolated):
    path, tracker, post, search = isolated
    path.write_text("[]", encoding="utf-8")

    async def exercise():
        app = WebApp()
        app.official_prober.probe = AsyncMock(return_value={})
        async with TestClient(TestServer(app.create_app())) as client:
            assert (await client.get("/api/files")).status == 200
            response = await client.post("/api/bookshelf/check", json={})
            assert response.status == 409 and "config.json" in await response.text()
            assert tracker.get_book("长河")["last_known_chapter_num"] == 1
            search.assert_not_awaited()
            path.write_text(json.dumps(CONFIG), encoding="utf-8-sig")
            response = await client.post("/api/bookshelf/check", json={})
            assert response.status == 200
            data = await response.json()
            assert data["updates"] == 1 and data["unavailable"] == []
            assert data["notification_failures"] == [{"name": "长河", "channels": ["Webhook（HTTP 503）"]}]
            assert "private-key" not in await response.text()
            assert tracker.get_book("长河")["last_known_chapter_num"] == 2
            response = await client.post("/api/bookshelf/check", json={})
            assert not (await response.json())["notification_failures"]
            post.assert_called_once()

    asyncio.run(exercise())


def test_independent_channels_do_not_disclose_remote_errors(isolated, capsys):
    path, _, post, _ = isolated
    path.write_text(json.dumps(dict(CONFIG, pushplus_token="private-token", serverchan_sendkey="private-sendkey")))
    post.side_effect = [httpx.Response(200, json={"code": 401, "msg": "private-token"}),
                        httpx.ConnectError("connection to private-sendkey failed"), httpx.Response(204)]
    with pytest.raises(NotificationDeliveryError) as error:
        Notifier().notify_update("长河", "第2章")
    assert post.call_count == 3
    assert "PushPlus" in str(error.value) and "Server酱" in str(error.value)
    assert "Webhook" not in str(error.value)
    assert "private-" not in (capsys.readouterr().out + str(error.value))


def test_sample_credentials_do_not_enable_remote_push(isolated):
    path, _, post, _ = isolated
    path.write_text(json.dumps({"pushplus_token": "YOUR_PUSHPLUS_TOKEN",
                                "serverchan_sendkey": "YOUR_SERVERCHAN_SENDKEY",
                                "enable_desktop_notification": False}))
    Notifier().notify_update("长河", "第2章")
    post.assert_not_called()


def test_successful_channel_responses_are_accepted(isolated):
    path, _, post, _ = isolated
    path.write_text(json.dumps(dict(CONFIG, pushplus_token="test", serverchan_sendkey="test")))
    post.side_effect = [httpx.Response(200, json={"code": 200}),
                        httpx.Response(200, json={"code": 0}), httpx.Response(204)]
    assert asyncio.run(cli.cmd_check()) == 0
    assert post.call_count == 3


def test_desktop_exception_is_safe_and_does_not_block_webhook(isolated, monkeypatch):
    path, _, post, _ = isolated
    path.write_text(json.dumps({"custom_webhook_url": HOOK}))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(Notifier, "_send_desktop_notification", Mock(side_effect=OSError("private-key")))
    post.return_value = httpx.Response(204)
    with pytest.raises(NotificationDeliveryError) as error:
        Notifier().notify_update("长河", "第2章")
    assert error.value.failures == ["桌面通知"]
    post.assert_called_once()


def test_unfollow_matches_only_a_unique_spelling(isolated):
    _, tracker, _, _ = isolated
    with pytest.raises(SystemExit) as error:
        cli.cmd_unfollow("长 河")
    assert error.value.code != 0
    cli.cmd_unfollow("《长河》")
    assert tracker.get_all() == []
    tracker.add_book("《长河》")
    tracker.add_book("长河")
    with pytest.raises(ValueError, match="同名"):
        cli.cmd_unfollow("《长河》")
    assert len(tracker.get_all()) == 2
    assert tracker.remove_book("长河")
    cli.cmd_unfollow("长河")
    assert tracker.get_all() == []


def test_empty_search_is_not_successful(isolated, monkeypatch):
    _, _, _, search = isolated
    search.return_value = (None, [])
    monkeypatch.setattr(sys, "argv", ["novel-tracker", "search", "不存在"])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2
