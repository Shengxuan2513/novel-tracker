"""Reader-confirmed local relay imports must never truncate or mix books."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase

from core.book_document import parse_document
from core.relay_server import RelayServer
from core.safe_publish import ConcurrentBookChange


API = "/api/relay"
BODY = "风穿过半开的窗户。屋里没人，书却安安静静地摊在桌面上。" * 12


def entry(number=1, **changes):
    payload = {"book_title": "夜雨", "author": "云", "chapter_title": f"第{number}章 夜",
               "text": f"此刻是第 {number} 天。\n{BODY}"}
    payload.update(changes)
    return payload


class TestRelay(AioHTTPTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root / "《夜雨》（浏览器接力）.txt"
        server = RelayServer(output_dir=self.root)
        app = server.create_app()

        async def close(app):
            self.temp.cleanup()

        app.on_cleanup.append(close)
        return app

    async def post(self, payload, expected=200):
        response = await self.client.post(API, json=payload)
        result = await response.json()
        self.assertEqual(response.status, expected, result)
        self.assertEqual(result["status"], "success" if expected == 200 else "error")
        self.assertTrue(result["message"])
        return result

    async def test_full_book_and_backups_untouched(self):
        original = self.root / "《夜雨》.txt"
        backup = self.root / "《夜雨》.txt.bak"
        for file in (original, backup):
            file.write_bytes(b"full book")
        result = await self.post(entry())
        self.assertEqual(result["saved_txt"], self.path.name)
        self.assertEqual(result["character_count"], len("".join(entry()["text"].split())))
        self.assertEqual(result["chapter_count"], 1)
        self.assertFalse(result["duplicate"])
        self.assertIn(BODY, self.path.read_text(encoding="utf-8"))
        for file in (original, backup):
            self.assertEqual(file.read_bytes(), b"full book")

    async def test_idempotent_after_restart(self):
        await self.post(entry())
        original = self.path.read_bytes()
        another = RelayServer(output_dir=self.root)
        duplicate = another._receive(entry(text="第1章 夜\n" + entry()["text"], book_title="《夜雨》"))
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(Path(str(self.path) + ".bak").exists())

    async def test_out_of_order_and_duplicate_requests(self):
        requests = [self.post(entry(i)) for i in (3, 2, 1, 1, 1)]
        results = await asyncio.gather(*requests)
        self.assertEqual(sum(result["duplicate"] for result in results), 2)
        _, chapters = parse_document(self.path.read_text(encoding="utf-8"))
        self.assertEqual([chapter.number for chapter in chapters], [1, 2, 3])
        self.assertTrue(Path(str(self.path) + ".bak").exists())

    async def test_author_title_and_body_conflicts(self):
        await self.post(entry())
        before = self.path.read_bytes()
        for changes in ({"author": "云二"}, {"author": ""}, {"chapter_title": "第1章 早晨"},
                        {"text": entry()["text"].replace("第 1 天", "第1天")},
                        {"text": BODY + "异文"}, {"chapter_title": "第2章 夜"}):
            await self.post(entry(**changes), 409)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(Path(str(self.path) + ".bak").exists())

    async def test_malformed_or_unowned_file_protected(self):
        for data in ("第1章\n缺少接力文件头", "用户自写内容", "第1章\n第1章"):
            self.path.write_text(data, encoding="utf-8")
            await self.post(entry(), 409)
            self.assertEqual(self.path.read_text(encoding="utf-8"), data)

    async def test_filename_collision_is_not_a_book_match(self):
        response = await self.post(entry(book_title="夜:雨"))
        self.assertEqual(response["saved_txt"], "《夜_雨》（浏览器接力）.txt")
        await self.post(entry(2, book_title="夜?雨"), 409)

    async def test_rejected_content_cannot_fall_back_to_unclean_text(self):
        for text in ("太短", "【暂缺】", f"{BODY}\n请购买后阅读", f"{BODY}\n第2章 另一个标题\n{BODY}"):
            await self.post(entry(text=text), 422)
        self.assertFalse(self.path.exists())

    async def test_numbered_lists_round_trip_without_creating_chapters(self):
        body = entry()["text"] + "\n1、许愿。\n2、还愿。\n第二章里，他说起这段往事。"
        await self.post(entry(text=body))
        self.assertTrue((await self.post(entry(text=body)))["duplicate"])
        await self.post(entry(2))
        _, chapters = parse_document(self.path.read_text(encoding="utf8"))
        self.assertEqual([c.number for c in chapters], [1, 2])
        self.assertIn("1、许愿。", chapters[0].body)
        self.assertIn("2、还愿。", chapters[0].body)

    async def test_ambiguous_numeric_import_cannot_disappear_after_merge(self):
        await self.post(entry(text=entry()["text"] + "\n1、许愿。\n2、还愿。"))
        before = self.path.read_bytes()
        await self.post(entry(2, chapter_title="2、其他章节"), 422)
        await self.post(entry(2, text=entry(2)["text"] + "\n3、其他章节\n" + BODY), 422)
        self.assertEqual(self.path.read_bytes(), before)

    async def test_legacy_html_is_processed_locally(self):
        payload = {"book_title": "夜雨", "chapter_title": "第1章", "html": f"<article><p>{BODY}</p></article>",
                   "url": "https://books.test/book?private=query"}
        await self.post(payload)
        saved = self.path.read_text(encoding="utf-8")
        self.assertIn(BODY, saved)
        self.assertNotIn("private", saved)
        payload["html"] += '<a href="/2">下一页</a>'
        await self.post(payload, 422)
        self.assertEqual(self.path.read_text(encoding="utf-8"), saved)

    async def test_wrong_legacy_page_cannot_override_confirmed_details(self):
        for tag in ('<title>《其他书》</title>', '<h1>第2章</h1>',
                    '<meta property="og:novel:author" content="其他人">',
                    '<a aria-label="下一页" href="/page/2">→</a>'):
            await self.post(entry(text="", html=tag + f"<article>{BODY}</article>"), 422)
        self.assertFalse(self.path.exists())

    async def test_malformed_input_is_rejected_before_io(self):
        for payload in ([], {}, entry(text=1), entry(book_title="\n"), entry(html=[]), entry(url={}),
                        entry(book_title="雨" * 80), entry(author="甲\t乙"), entry(text="\ud800"),
                        entry(book_title="未知小说"), entry(author="甲\n第2章"), entry(chapter_title="章节")):
            await self.post(payload, 400)
        response = await self.client.post(API, data="{", headers={"Content-Type": "application/json"})
        self.assertEqual(response.status, 400)
        await self.post(entry(text="a" * (1024 * 1024)), 413)
        self.assertFalse(self.path.exists())

    async def test_only_local_json_clients_can_submit(self):
        with self.assertRaises(ValueError):
            RelayServer(host="0.0.0.0", output_dir=self.root)
        ping = await self.client.get("/api/ping")
        data = await ping.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["relay_protocol"], 2)
        self.assertNotIn("Access-Control-Allow-Origin", ping.headers)
        response = await self.client.post(API, json=entry(), headers={"Host": "example.org"})
        self.assertEqual(response.status, 403)
        response = await self.client.post(API, data="{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(response.status, 415)
        self.assertFalse(self.path.exists())

    async def test_publication_errors_keep_previous_revision(self):
        await self.post(entry())
        before = self.path.read_bytes()
        for error, status in ((ConcurrentBookChange("conflict"), 409), (OSError("failure"), 500)):
            with patch("core.relay_server.publish_outputs", side_effect=error):
                await self.post(entry(2), status)
            self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
