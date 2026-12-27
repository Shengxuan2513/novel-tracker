"""
Notification module for novel updates.
Supports Terminal Highlights, Windows Toast / System notifications, and Webhooks.
"""

from copy import copy
from html import escape
import json
import os
import sys
from typing import Optional
from urllib.parse import quote
from core.paths import data_dir
import httpx


class NotificationConfigError(ValueError):
    """A configured channel is invalid. Never substitute another channel."""


class NotificationDeliveryError(RuntimeError):
    """Only public channel names and safe diagnostics may reach the CLI or Web."""

    def __init__(self, failures):
        self.failures = failures
        super().__init__("、".join(failures))


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("重复的配置项")
    return fields


def _invalid_constant(value):
    raise ValueError("无效的 JSON 数值")


class Notifier:
    def __init__(self, config_path: Optional[str] = None, *, lazy=False):
        if config_path is None:
            base_dir = data_dir()
            self.config_path = os.path.join(base_dir, "config.json")
        else:
            self.config_path = config_path
            
        self.config = None if lazy else self.load_config()

    def for_check(self):
        """Use one consistent snapshot for this check, even on a long-running Web server."""
        if self.config is not None:
            return self
        snapshot = copy(self)
        snapshot.config = self.load_config()
        return snapshot

    def load_config(self) -> dict:
        try:
            with open(self.config_path, "r", encoding="utf-8-sig") as file:
                config = json.load(file, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
        except FileNotFoundError:
            if os.path.lexists(self.config_path):
                raise NotificationConfigError("无法读取 config.json，请检查文件链接。") from None
            config = {}
        except (OSError, ValueError, RecursionError):
            raise NotificationConfigError("无法读取 config.json，请检查文件权限及 UTF-8 JSON 格式。") from None
        if not isinstance(config, dict):
            raise NotificationConfigError("config.json 必须是 JSON 对象。")
        if not isinstance(config.setdefault("enable_desktop_notification", True), bool):
            raise NotificationConfigError("config.json 中 enable_desktop_notification 必须为 true 或 false。")
        for field in ("pushplus_token", "serverchan_sendkey", "custom_webhook_url"):
            value = config.get(field, "")
            if not isinstance(value, str):
                raise NotificationConfigError(f"config.json 中 {field} 必须是字符串。")
            value = value.strip()
            if value == "YOUR_" + field.upper():
                value = ""
            if any(char.isspace() or not char.isprintable() for char in value):
                raise NotificationConfigError(f"config.json 中 {field} 含无效字符。")
            config[field] = value
        if config["custom_webhook_url"]:
            try:
                url = httpx.URL(config["custom_webhook_url"])
                if (url.scheme not in ("http", "https") or not url.host or url.userinfo
                        or (url.port is not None and not 0 < url.port <= 65535)):
                    raise ValueError
            except (ValueError, httpx.InvalidURL):
                raise NotificationConfigError("config.json 中 custom_webhook_url 需要有效的 HTTP(S) 地址。") from None
        return config

    def notify_update(
        self,
        book_name: str,
        new_chapter: str,
        old_chapter: Optional[str] = None,
        chapter_url: str = "",
        source_name: str = ""
    ) -> None:
        """
        Send notification through enabled channels.
        """
        if self.config is None:
            return self.for_check().notify_update(book_name, new_chapter, old_chapter, chapter_url, source_name)
        title = f"📖 《{book_name}》更新啦！"
        message = f"最新章节：{new_chapter}"
        if old_chapter:
            message += f"\n上一章节：{old_chapter}"
        if source_name:
            message += f"\n更新来源：{source_name}"
        if chapter_url:
            message += f"\n阅读链接：{chapter_url}"

        # 1. Console display
        print("\n" + "=" * 55)
        print(f" 🔥 【小说更新通知】 {title}")
        print("-" * 55)
        print(f" 📚 书名: 《{book_name}》")
        print(f" 🆕 最新: {new_chapter}")
        if old_chapter:
            print(f" 📜 原先: {old_chapter}")
        if source_name:
            print(f" 🌐 来源: {source_name}")
        if chapter_url:
            print(f" 🔗 链接: {chapter_url}")
        print("=" * 55 + "\n")

        failures = []
        if self.config.get("enable_desktop_notification", True) and sys.platform == "win32":
            try:
                self._send_desktop_notification(title, f"{new_chapter}\n来源: {source_name}")
            except Exception:
                failures.append("桌面通知")
        # Try each configured channel once. HTTP exception messages and
        # response bodies can contain credentials, so never echo either.
        for channel, send, success in (
            ("PushPlus", self._send_pushplus, 200),
            ("Server酱", self._send_serverchan, 0),
            ("Webhook", self._send_custom_webhook, None),
        ):
            try:
                response = send(title, message)
                if response is None:
                    continue
                if not 200 <= response.status_code < 300:
                    failures.append(f"{channel}（HTTP {response.status_code}）")
                elif success is not None and str(response.json().get("code")) != str(success):
                    failures.append(f"{channel}（服务未确认）")
            except Exception:
                failures.append(f"{channel}（请求或响应异常）")
        if failures:
            raise NotificationDeliveryError(failures)

    def _send_desktop_notification(self, title: str, message: str) -> None:
        """Send Windows notification via PowerShell if on Windows."""
        import subprocess
        # Keep user and remote text out of the PowerShell program.
        ps_script = """
        $ErrorActionPreference = 'Stop'
        [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
        $template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
        $textNodes = $template.GetElementsByTagName("text")
        $textNodes.Item(0).AppendChild($template.CreateTextNode($env:NOVEL_TOAST_TITLE)) > $null
        $textNodes.Item(1).AppendChild($template.CreateTextNode($env:NOVEL_TOAST_MESSAGE)) > $null
        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("NovelTracker")
        $notification = [Windows.UI.Notifications.ToastNotification]::new($template)
        $notifier.Show($notification)
        """
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            env=dict(os.environ, NOVEL_TOAST_TITLE=title, NOVEL_TOAST_MESSAGE=message),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=5,
        )

    def _send_pushplus(self, title: str, content: str) -> Optional[httpx.Response]:
        token = self.config.get("pushplus_token", "").strip()
        if not token:
            return
        data = {"token": token, "title": title, "content": escape(content).replace("\n", "<br/>"),
                "template": "html"}
        return httpx.post("https://www.pushplus.plus/send", json=data, timeout=5.0)

    def _send_serverchan(self, title: str, desp: str) -> Optional[httpx.Response]:
        sendkey = self.config.get("serverchan_sendkey", "").strip()
        if not sendkey:
            return
        url = f"https://sctapi.ftqq.com/{quote(sendkey, safe='')}.send"
        return httpx.post(url, data={"title": title, "desp": desp}, timeout=5.0)

    def _send_custom_webhook(self, title: str, content: str) -> Optional[httpx.Response]:
        url = self.config.get("custom_webhook_url", "").strip()
        if not url:
            return
        return httpx.post(url, json={"title": title, "text": content}, timeout=5.0)
