"""End-to-end checks using only local HTTP fixtures and a temporary bookshelf."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

import cli
from core.web_server import WebApp
from sources import SourceManager
from sources.matching import mentions_book


@pytest.mark.parametrize("heading", [
    "《雨声》 第十三章", "《雨 声》", "雨声最新章节", "雨声_全文阅读", "雨声（甲）", "雨声 第13章", "雨声第十三章",
])
def test_typical_headlines(heading):
    assert mentions_book("《雨声》", heading)


@pytest.mark.parametrize("heading", ["《雨声续传》", "听雨声", "雨声续传最新章节", "《雨声》《雨声续传》"])
def test_other_titles_and_anthologies(heading):
    assert not mentions_book("雨声", heading, "推荐雨声 第999章")


def results(rows):
    """Exercise the production selectors for Baidu, Sogou, Bing and DuckDuckGo."""
    items = []
    for i, (title, author, chapter) in enumerate(rows):
        heading = f'<a href="https://fixture.test/{i}">《{title}》 第{chapter}章</a>'
        credit = f"作者：{author}" if author else ""
        items.append(f"""
        <li class="result rb b_algo result__body">
          <h2 class="result__title">{heading}</h2><h3>{heading}</h3>
          <p class="result__snippet b_snippet">{credit}</p>
        </li>""")
    return '<meta charset="utf-8"><ul id="b_results" class="results">' + "".join(items) + "</ul>"


@pytest.fixture
def shelf(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path))
    app = WebApp()
    app.notifier.notify_update = notify = Mock()
    monkeypatch.setattr(cli, "Notifier", lambda: SimpleNamespace(notify_update=notify))
    case = SimpleNamespace(app=app, tracker=app.tracker, notify=notify, rows=[], official=[])
    client = httpx.AsyncClient

    def fixture(request):
        if request.url.host == "m.qidian.com":
            return httpx.Response(200, text='<a href="/chapter/999/">《雨声续传》</a>')
        if request.url.host == "html.duckduckgo.com" and request.method == "GET":
            return httpx.Response(200, text=results(case.official))
        return httpx.Response(200, text=results(case.rows))

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(fixture), **kw))
    return case


def test_all_providers_reject_sequel_and_keep_authors_separate(shelf):
    shelf.rows = [("雨声续传", "甲", 999), ("雨声", "乙", 13), ("雨声", "甲", 13), ("雨声", "甲", 13)]
    _, hits = asyncio.run(SourceManager().search_novel("雨声"))
    assert len(hits) == 8
    assert {row.latest_chapter_num for row in hits} == {13}
    for author in ("甲", "乙"):
        assert len({row.source_name for row in hits if row.author == author}) == 4


def test_cli_follow_requires_author_and_check_keeps_correct_progress(shelf):
    shelf.rows = [("雨声续传", "", 999), ("雨声", "乙", 25), ("雨声", "甲", 13)]
    with pytest.raises(ValueError, match="--author"):
        asyncio.run(cli.cmd_follow("雨声"))
    assert not shelf.tracker.get_all()
    asyncio.run(cli.cmd_follow("雨声", "甲"))
    assert shelf.tracker.get_book("雨声")["last_known_chapter_num"] == 13
    shelf.rows.extend([("雨声", "", 998), ("雨声", "甲", 14)])
    assert asyncio.run(cli.cmd_check()) == 0
    assert shelf.tracker.get_book("雨声")["last_known_chapter_num"] == 14
    assert shelf.notify.call_args.kwargs["new_chapter"] == "第14章"
    shelf.rows = [("雨声", "", 999)]
    assert asyncio.run(cli.cmd_check()) == 2
    assert shelf.tracker.get_book("雨声")["last_known_chapter_num"] == 14
    shelf.notify.assert_called_once()


def test_official_only_follow_retains_verified_author(shelf):
    async def exercise():
        async with TestClient(TestServer(shelf.app.create_app())) as client:
            shelf.official = [("雨声", "乙", 998), ("雨声", "甲", 15)]
            add = "/api/bookshelf/add"
            assert (await client.post(add, json={"name": "雨声"})).status == 422
            assert not shelf.tracker.get_all()
            assert (await client.post(add, json={"name": "雨声", "author": "甲"})).status == 200
            book = shelf.tracker.get_book("雨声")
            assert book["author"] == "甲" and book["official_chapter_num"] == 15
            assert book["last_known_chapter_num"] == 0
            shelf.notify.assert_not_called()

    asyncio.run(exercise())


def test_web_author_choice_applies_to_add_recheck_and_official_feed(shelf):
    async def exercise():
        async with TestClient(TestServer(shelf.app.create_app())) as client:
            shelf.rows = [("雨声", "乙", 25), ("雨声", "甲", 13)]
            shelf.official = [("雨声续传", "甲", 999), ("雨声", "乙", 998)]
            add = "/api/bookshelf/add"
            check = "/api/bookshelf/check"
            assert (await client.post(add, json={"name": "雨声"})).status == 409
            assert (await client.post(add, json={"name": "雨声", "author": 1})).status == 400
            assert not shelf.tracker.get_all()
            assert (await client.post(add, json={"name": "雨声", "author": "甲"})).status == 200
            book = shelf.tracker.get_book("雨声")
            assert book["author"] == "甲" and book["last_known_chapter_num"] == 13
            assert not book["official_chapter"]

            shelf.rows = [("雨声续传", "", 999), ("雨声", "甲", 13)]
            response = await client.post(check, json={})
            assert (await response.json())["updates"] == 0
            assert shelf.tracker.get_book("雨声")["last_known_chapter_num"] == 13
            shelf.notify.assert_not_called()

            shelf.rows = [("雨声", "", 999), ("雨声", "乙", 25)]
            response = await client.post(check, json={})
            assert (await response.json())["unavailable"] == ["雨声"]
            shelf.rows.append(("雨声", "甲", 14))
            shelf.official = [("雨声", "甲", 15)]
            response = await client.post(check, json={})
            assert (await response.json())["updates"] == 1
            book = shelf.tracker.get_book("雨声")
            assert book["last_known_chapter_num"] == 14
            assert book["official_chapter_num"] == 15
            shelf.notify.assert_called_once()

    asyncio.run(exercise())
