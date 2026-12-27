"""Offline regression coverage for text rejection, cleanup and page stitching."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from bs4 import BeautifulSoup

from core.book_document import defective, parse_document, read_book, render_document
from core.chapter_fetcher import fetch_complete_chapter
from core.chapter_storage import ChapterStorage
from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import DataIncompleteError
from core.formatters import EpubFormatter
from core.pipeline import RegexCleaningPipeline
from core.rule_extractor import RuleBasedExtractor
from core.text_quality import is_failure_record, is_invalid_body, is_placeholder, visible_length


PARAGRAPH = "河水越过矮墙，裹着枯叶向桥下奔去。他撑起伞，朝屋檐下的那扇门望了一眼。"
PROSE = (
    "屋里没人，仓库的药材暂缺。她翻开汉语词典，沉没。淹没。\n"
    "老者：“你想报仇”\n"
    "他解释，微信扫码和开通付费会员是两回事。\n"
    "他说：“系统提示抓取异常，清除 Cookie 后恢复了。”\n"
    "感谢你送我回家。\n"
    "“未完待续”是他们的暗号。他按下回车，页面跳到 https://example.org/ 后又返回。"
)


def test_prose_survives_fetch_audit_and_cache(tmp_path):
    cleaned = RegexCleaningPipeline(min_char_length=50).clean_text(PROSE)
    assert [line.strip() for line in cleaned.splitlines() if line.strip()] == PROSE.splitlines()
    assert not defective(cleaned, threshold=50)
    storage = ChapterStorage(tmp_path)
    storage.save_chapter("雨", 1, "第1章", cleaned)
    assert storage.get_cached_indices("雨", min_chars=50) == {1}
    assert storage.get_chapter("雨", 1)["char_count"] == visible_length(PROSE)


def test_heading_only_removed_once_at_start():
    title = "第9章 夜雨"
    cleaned = RegexCleaningPipeline(min_char_length=1).clean_text(
        "第9章  夜雨\n夜雨\n第10章 书里写着这样的标题\n第9章 夜雨\n夜", title)
    assert [p.strip() for p in cleaned.split("\n\n")] == ["夜雨", "第10章 书里写着这样的标题", title, "夜"]


def test_short_chapter_is_not_an_explicit_failure():
    text = "清晨。"
    assert defective(text, threshold=100)
    assert not is_invalid_body(text)
    assert not is_placeholder(text)
    assert not defective(text, threshold=3)
    assert RegexCleaningPipeline(min_char_length=3).clean_text(text).strip() == text


MARKERS = [
    "【暂缺】", "【抓取异常】", "【本章《第1章 测试》抓取异常，暂缺】",
    "【本章《第1章 《夜雨》》抓取异常或分页不完整，暂缺】",
    "(抓取异常)", "（抓取异常）", "(该章节获取失败)", "（该章节获取失败）",
    "(全网源站暂未获取到本章完整正文)", "（全网源站暂未获取到本章完整正文）",
]


@pytest.mark.parametrize("body", MARKERS + ["暂缺", "抓取异常"])
def test_explicit_failures_are_never_complete(body):
    assert is_placeholder(f"\n　 {body}\r\n")
    assert is_failure_record(body)
    assert defective(body, threshold=1)
    with pytest.raises(DataIncompleteError):
        RegexCleaningPipeline(min_char_length=1).clean_text(body)


@pytest.mark.parametrize("marker", MARKERS)
def test_quoted_failure_is_prose(marker):
    text = PARAGRAPH * 12 + f"她在原稿上写下“{marker}”，合上笔记。"
    assert not is_placeholder(text)
    assert not is_failure_record(text)
    assert not defective(text)
    assert ChapterStorage.valid({"title": "第1章", "complete": True, "content": text})
    assert RegexCleaningPipeline().clean_text(text).strip() == text


@pytest.mark.parametrize("marker", MARKERS)
def test_incomplete_cache_is_retried_without_discarding_the_original(marker):
    for body in (PARAGRAPH * 12 + marker, marker + PARAGRAPH * 12 + marker,
                 f"{PARAGRAPH}\r\n  {marker}\r\n{PARAGRAPH * 12}"):
        assert defective(body)
        assert not is_placeholder(body)
        assert not is_failure_record(body)
        assert not ChapterStorage.valid({"title": "第1章", "complete": True, "content": body})


@pytest.mark.parametrize("record", [
    "", "  \u200b \n", "【暂缺】\n(抓取异常)", "请购买后阅读", "汉语词典\n1.无：没有。",
])
def test_only_pure_failure_records_can_be_replaced_without_preserving_text(record):
    assert is_invalid_body(record)
    assert is_failure_record(record)
    assert not is_failure_record(record + "\n" + PARAGRAPH)
    assert not is_failure_record(PARAGRAPH + "\n" + record)


@pytest.mark.parametrize("template", [
    "微信扫码开通付费会员", "已读到0%\n请购买后阅读", "汉语词典\n1.无：没有。",
    "【剩余字数123请前往客户端阅读】", "Just a moment...",
])
def test_unavailable_or_dictionary_page_is_not_a_story(template):
    assert is_invalid_body(template)
    assert not is_placeholder(template)
    with pytest.raises(DataIncompleteError):
        RegexCleaningPipeline(min_char_length=1).clean_text(template)


def test_line_breaks_and_indentation_cannot_inflate_a_short_chapter():
    text = " \u3000\u200b\u2060\ufeff \n\n" * 100 + "真\n\n文"
    assert visible_length(text) == 2
    assert defective(text, threshold=3)
    assert not ChapterStorage.valid({"title": "第1章", "complete": True, "content": text}, min_chars=3)
    with pytest.raises(DataIncompleteError) as error:
        RegexCleaningPipeline(min_char_length=3).clean_text(text)
    assert error.value.content_length == 2


def test_retries_do_not_consume_duplicate_budget():
    validator = ContentFingerprintValidator(max_duplicate_allowed=2, min_char_length=1)
    for index in range(4):
        validator.validate_and_record("第 1 章", PARAGRAPH, f"https://book.test/{index}")
    validator.validate_and_record("第2章", PARAGRAPH)
    with pytest.raises(DataIncompleteError, match="重复"):
        validator.validate_and_record("第3章", "  " + PARAGRAPH + "\n")
    validator.validate_and_record("第1章", PARAGRAPH)


def test_common_phrases_and_identical_sampled_excerpts_do_not_make_full_duplicates():
    validator = ContentFingerprintValidator(max_duplicate_allowed=1, min_char_length=1)
    ending = "那家广告公司已经关门了。" * 100
    validator.validate_and_record("第1章", "风过桥。" + ending)
    validator.validate_and_record("第2章", "雨过桥。" + ending)


def test_rejected_short_text_does_not_occupy_duplicate_budget():
    pipeline = RegexCleaningPipeline(min_char_length=100)
    for number in range(3):
        with pytest.raises(DataIncompleteError):
            pipeline.clean_text(PARAGRAPH, f"第{number}章")
    pipeline.min_char_length = 1
    assert pipeline.clean_text(PARAGRAPH, "第4章").strip() == PARAGRAPH


def test_rule_preserves_inline_breaks_and_mentions_but_strips_footer():
    html = (
        '<div id="txtcontent"><p>满满的<em>一箱</em>铜钱。<br>第二行。</p>'
        '<p>他提到69书吧的最新网址时，已经快要离开。</p>'
        f'<p>{PARAGRAPH}69书吧最新网址</p>'
        '<p>请记住本书首发域名：www.example.org</p><p>最新网址：https://example.org/new</p></div>'
    )
    text = RuleBasedExtractor().extract_content(html, "https://www.69shu.me/2")
    assert text.split("\n\n") == [
        "满满的一箱铜钱。", "第二行。", "他提到69书吧的最新网址时，已经快要离开。", PARAGRAPH]


def test_specific_domain_has_priority():
    extractor = RuleBasedExtractor()
    extractor.domain_map = {"test": {"id": 1}, "novel.test": {"id": 2}}
    assert extractor.get_rule_for_url("https://m.novel.test:9000/book") == {"id": 2}


def test_document_roundtrip_preserves_initial_indentation():
    text = "《雨》\n\n第1章\n\n    第一行。\n\n第2章\n\n　　第二行。\n"
    assert render_document(*parse_document(text)) == text


def test_author_is_read_only_from_the_header(tmp_path):
    path = tmp_path / "《雨》.txt"
    path.write_text("第1章\n这本书的作者叫小风。\n作者：另一人", encoding="utf-8")
    assert read_book(path)[:2] == ("雨", "未知")
    path.write_text("作者：小雨\n第1章\n作者：另一人", encoding="utf-8")
    assert read_book(path)[:2] == ("雨", "小雨")


def test_epub_creator_takes_priority_over_story_mentions(tmp_path):
    path = tmp_path / "《雨》.epub"
    EpubFormatter.export(str(path), {"title": "雨", "author": "小雨"}, [(1, "第1章", "作者：另一个人")])
    assert read_book(path)[:2] == ("雨", "小雨")


def fetch_two_pages(first, second, urls=("/1.html", "/1_2.html"), heading=True, min_chars=1):
    def respond(request):
        is_first = request.url.raw_path.decode() == urls[0]
        title = "<h1>第1章</h1>" if is_first or heading else ""
        link = f'<a href="{urls[1]}">下一页</a>' if is_first else ""
        return httpx.Response(200, text=f"{title}<article>{first if is_first else second}</article>{link}")

    extractor = SimpleNamespace(extract_article_text=lambda html, url:
                                BeautifulSoup(html, "html.parser").article.get_text())
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await fetch_complete_chapter(client, "https://book.test" + urls[0],
                                                "第1章", extractor, min_chars=min_chars)
    return asyncio.run(run())


def test_trim_long_overlap_only_at_page_boundary():
    bridge = PARAGRAPH + "桥下响起一声悠长的叹息。"
    text = fetch_two_pages("开头。\n" + bridge, bridge + "\n他回过头去。")
    assert text.count(bridge) == 1
    assert "他回过头去。" in text
    with pytest.raises(DataIncompleteError, match="字数不足"):
        fetch_two_pages("开头。" + bridge, bridge + "结尾。", min_chars=visible_length(bridge) + 7)


def test_keep_short_repetitions():
    text = fetch_two_pages(PARAGRAPH + "快跑！", "快跑！" + PARAGRAPH)
    assert text.count("快跑！") == 2


def test_ignore_only_whitespace_when_detecting_duplicate_pages():
    with pytest.raises(DataIncompleteError, match="重复"):
        fetch_two_pages(PARAGRAPH, PARAGRAPH.replace("，", "，\n"))


def test_an_unheaded_page_may_change_page_but_not_chapter_query():
    first = "/read?id=5"
    assert "尾声" in fetch_two_pages(PARAGRAPH, "尾声", (first, "/read?id=5&page=2"), heading=False)
    with pytest.raises(DataIncompleteError, match="无法确认"):
        fetch_two_pages(PARAGRAPH, "其他章节", (first, "/read?id=6&page=2"), heading=False)
