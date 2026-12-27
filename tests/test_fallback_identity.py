"""Search results are untrusted until their book and whole chapter are verified."""
import asyncio
from collections import Counter
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import SourceExhaustedError
from core.extraction_jobs import result_status
from core.fallback_router import FallbackRouter
from core.formatters import TxtFormatter
from core.universal_engine import UniversalNovelExtractor


def page(heading, marker, *, book="长河入海", author="江岸", link=""):
    meta = (f'<meta property="og:novel:book_name" content="{book}">'
            f'<meta property="og:novel:author" content="{author}">')
    text = "".join(f"<p>{marker}。第{i}天，少年沿着河岸一路走到桥下，直到树丛中的鸟群再次起飞。</p>"
                   for i in range(20))
    return (f'<html><head>{meta}</head><body><h1>{heading}</h1>'
            f'<article>{text}</article>{link}</body></html>')


@pytest.mark.parametrize("recover", [False, True])
def test_unrelated_article_cannot_overwrite_a_verified_book_or_enter_cache(tmp_path, monkeypatch, recover):
    monkeypatch.setenv("NOVEL_TRACKER_DATA_DIR", str(tmp_path / "data"))
    engine = UniversalNovelExtractor(output_dir=str(tmp_path))
    old = tmp_path / "《长河入海》.txt"
    rows = [(i, f"第{i}章 归途", "原文。" * 200) for i in range(1, 6)]
    TxtFormatter.export(str(old), {"title": "长河入海", "author": "江岸"}, rows)
    original = old.read_bytes()
    hits = Counter()

    def respond(request):
        host, path = request.url.host, request.url.path
        hits[host, path] += 1
        if host == "www.baidu.com":
            urls = ["https://catalog.test/list"]
            if request.url.params.get("rn") == "10":
                urls = ["https://mirror.test/article", "https://mirror.test/other"]
                if recover:
                    urls.append("https://mirror.test/right")
            html = "".join(f'<div class="result"><h3><a href="{url}">长河入海</a></h3></div>'
                           for url in urls)
        elif host == "catalog.test":
            if path == "/list":
                html = '<h1>长河入海</h1><p>作者：江岸</p>' + "".join(
                    f'<a href="/{i}">{title}</a>' for i, title, _ in rows)
            elif path == "/2":
                return httpx.Response(404)
            else:
                html = page(f"第{path[1:]}章 归途", "原文" + path)
        elif host == "mirror.test":
            if path == "/article":
                html = page("市民办事指南", "无关资讯", book="", author="")
            elif path == "/other":
                html = page("第2章 归途", "另一作者", author="其他")
            else:
                html = page("第二章 归途", "第二章恢复成功")
        else:
            html = ""
        return httpx.Response(200, text=html)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    output = asyncio.run(engine.extract("长河入海", author="江岸", formats=["txt", "json"]))
    data = json.loads(Path(output["json"]).read_text(encoding="utf-8"))
    assert data["complete"] is recover
    assert result_status(output) == ("completed" if recover else "partial")
    for path in output.values():
        text = Path(path).read_text(encoding="utf-8")
        assert "无关资讯" not in text and "另一作者" not in text
    cached = engine.storage.get_chapter("长河入海", 2, "江岸")
    if recover:
        assert "第二章恢复成功" in old.read_text(encoding="utf-8")
        assert cached["url"] == "https://mirror.test/right"
        assert all(hits["mirror.test", path] == 1 for path in ("/article", "/other", "/right"))
        assert Path(str(old) + ".bak").read_bytes() == original
    else:
        assert cached is None and engine.source_cache.get("长河入海") is None
        assert old.read_bytes() == original and "暂缺" in data["chapters"][1]["paragraphs"][0]


def test_pagination_and_duplicates_are_checked_before_choosing_a_mirror():
    pages = {
        "/wrong": page("第2章 归途", "同名章", book="长河入海续传"),
        "/anonymous": page("第2章 归途", "无法核实", author=""),
        "/other": page("第2章 他乡", "不同章节"),
        "/unmarked": page("作者访谈", "不是章节"),
        "/broken": page("第2章 归途", "不完整", link='<a href="/missing">下一页</a>'),
        "/duplicate": page("第2章 归途", "重复正文"),
        "/ok": page("第2章 归途（1/2）", "上半章", link='<a href="/part2">下一页</a>'),
        "/part2": page("第2章 归途（2/2）", "下半章"),
    }
    hits = []

    def respond(request):
        path = request.url.path
        hits.append(path)
        if path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, text=pages[path])

    class Validator(ContentFingerprintValidator):
        def validate_and_record(self, chapter_title, text, source_url=""):
            if "重复正文" in text:
                from core.exceptions import DataIncompleteError
                raise DataIncompleteError(chapter_title, source_url, len(text), "重复正文")
            super().validate_and_record(chapter_title, text, source_url)

    async def run():
        router = FallbackRouter()
        urls = ["https://mirror.test" + path for path in pages if path != "/part2"]
        router.search_candidates = AsyncMock(return_value=urls)
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(SourceExhaustedError) as error:
                await router.fallback_route("长河入海", "第2章 归途", 2, author="江岸", client=client)
            assert error.value.attempted_sources == urls[:2]
            hits.clear()
            body, url = await router.fallback_route("长河入海", "第2章 归途", author="江岸",
                                                    client=client, validator=Validator())
            assert url == urls[-1] and "上半章" in body and "下半章" in body
            assert not client.is_closed
            assert hits == ["/wrong", "/anonymous", "/other", "/unmarked", "/broken", "/missing",
                            "/duplicate", "/ok", "/part2"]

    asyncio.run(run())
