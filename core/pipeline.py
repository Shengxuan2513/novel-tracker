"""Conservative, paragraph-based cleanup of extracted chapter text."""

import re
from typing import Optional

from core.content_fingerprint import ContentFingerprintValidator
from core.exceptions import DataIncompleteError
from core.text_quality import is_invalid_body, visible_length


# Match entire lines. In particular, a domain, site name, or an incidental
# "未完待续" in dialog must not remove the rest of a sentence.
NOISE_PATTERNS = [
    re.compile(r"(?:请记住本书首发域名|最新章节更新|最新网址|请收藏本站)[：:\s]*(?:https?://)?[a-zA-Z0-9.-]+(?:/\S*)?"),
    re.compile(r"天才一秒记住.{0,30}(?:网站|域名|本站地址)[：:\s]*\S*"),
    re.compile(r"(?:手机版|移动端|手机用户请)?(?:访问|阅读|浏览)[：:\s]*(?:https?://)?[\w.-]+\.[a-zA-Z]+(?:/\S*)?"),
    re.compile(r"点击下一页继续阅读[。！!…>»]*"),
    re.compile(r"[\(（]?\s*(?:本章完|未完待续)\s*[\)）]?"),
    re.compile(r"(?:https?://|www\.)[a-zA-Z0-9.:%/?&_=#+~-]+", re.I),
    re.compile(r"(?:上一章\s*)?(?:返回)?目录\s*(?:下一章)?"),
    re.compile(r"(?:上一章|下一章|上一页|下一页|下页)[>»›→]*"),
    re.compile(r"[-=_]{3,}"),
]

SIDEBAR_COMPONENT_PATTERNS = [
    re.compile(r"同类热门书|同类书籍最近更新|最新上架|相关推荐|热评讨论|版权信息|作家主页|更多推荐|书籍简介"),
    re.compile(r"(?:更新时间|最新章节|热度|版权|品牌|更新至|小说推荐阅读|小说推荐|热门推荐)[：:].*"),
    re.compile(r"\d+(\.\d+)?万字\s*[|\-—]\s*(?:连载|完结)"),
    re.compile(r"(?:仙侠|都市|玄幻|武侠|历史|科幻|网游)(?:连载|完结)\d+(\.\d+)?万字"),
    re.compile(r"本书数字版权由.*制作发行.*"),
    re.compile(r"已读到\d+%|想法、划线、书签|点评此书|プライバシー|規約|Cookie", re.I),
]

STANDALONE_PROMO_PATTERNS = [
    re.compile(r"(?:求(?:月票|推荐票?|点赞|追读|收藏|订阅|精华)[!！。~～，,]*)+"),
    re.compile(r"(?:书友群|官方群|交流群|QQ群|读者群)[：:\s]*\d+"),
    re.compile(r"感谢.{1,60}(?:打赏|盟主)[!！。~～，,]*"),
]

_LINE_FILTERS = NOISE_PATTERNS + SIDEBAR_COMPONENT_PATTERNS + STANDALONE_PROMO_PATTERNS
_NUMBER_ONLY = re.compile(r"第[0-9零〇一二两三四五六七八九十百千万]+[章节回集卷篇]|Chapter\d+", re.I)


def _same_heading(line: str, title: str) -> bool:
    candidate = "".join(line.split())
    expected = "".join(title.split())
    if candidate == expected:
        return True
    number = _NUMBER_ONLY.match(expected)
    return number is not None and candidate == number.group()


class RegexCleaningPipeline:
    def __init__(self, min_char_length: int = 400, validator: Optional[ContentFingerprintValidator] = None):
        self.min_char_length = min_char_length
        self.validator = validator or ContentFingerprintValidator(min_char_length=1)

    def clean_text(self, raw_text: str, chapter_title: str = "", source_url: str = "") -> str:
        """Preserve prose and discard only redundant headings or known UI lines."""
        if is_invalid_body(raw_text):
            raise DataIncompleteError(chapter_title, source_url, visible_length(raw_text),
                                      "页面为空或包含异常正文标记")

        paragraphs = []
        heading_removed = False
        for line in raw_text.splitlines():
            line = line.strip()
            if not line or any(rule.fullmatch(line) for rule in _LINE_FILTERS):
                continue
            if not paragraphs and not heading_removed and chapter_title and _same_heading(line, chapter_title):
                heading_removed = True
                continue
            paragraphs.append(line)

        clean_body = "\n\n".join("    " + p for p in paragraphs)
        char_count = visible_length(clean_body)
        if char_count < self.min_char_length:
            raise DataIncompleteError(
                chapter_title, source_url, char_count,
                f"Character count ({char_count}) is below minimum threshold ({self.min_char_length})"
            )

        # Do not record rejected short texts in the cross-chapter duplicate counter.
        self.validator.validate_and_record(chapter_title, clean_body, source_url)
        return clean_body
