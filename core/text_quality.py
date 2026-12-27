"""Shared evidence of invalid chapter text, separate from short-chapter warnings."""
import re


# Widthless layout marks should not contribute to a chapter's length.
_INVISIBLE = re.compile(r"[\s\u200b\u2060\ufeff]+")
_FAILURE = re.compile(
    r"【(?:暂缺|抓取异常|本章《[^\r\n]*?》抓取异常(?:或分页不完整)?，暂缺)】"
    r"|[（(](?:该章节获取失败|全网源站暂未获取到本章完整正文|抓取异常)[）)]"
)
_BLOCKING_LINE = re.compile(
    r"(?:微信扫码(?:登录|解锁|阅读|开通(?:付费)?会员)|开通付费会员(?:后阅读|继续阅读)?|"
    r"请购买后阅读|本网站使用安全服务防护恶意自动程序|Just a moment\.\.\.)[。！!…]*"
    r"|【剩余字数[^】]*请前往[^】]*阅读】", re.I
)
_DICTIONARY_ENTRY = re.compile(r"\d+[.、]\s*(?:无|未|沉|漫|副词|同|名词|动词|形容词)[：:]")


def compact_text(body: str) -> str:
    """Normalize layout for comparison without changing the saved text."""
    return _INVISIBLE.sub("", body or "")


def visible_length(body: str) -> int:
    """Count non-whitespace text after extraction, excluding indentation."""
    return len(compact_text(body))


def is_placeholder(body: str) -> bool:
    """Match explicit failure records, including old download and gap markers."""
    return bool(body) and (body.strip() in {"暂缺", "抓取异常"} or bool(_FAILURE.search(body)))


def is_invalid_body(body: str) -> bool:
    """Recognize empty content and strong page-template evidence, independent of length."""
    if not visible_length(body) or is_placeholder(body):
        return True
    dictionary_header = False
    dictionary_entry = False
    for line in body.splitlines():
        line = line.strip()
        if _BLOCKING_LINE.fullmatch(line):
            return True
        if line in {"汉语词典", "在线词典"}:
            dictionary_header = True
        if _DICTIONARY_ENTRY.match(line):
            dictionary_entry = True
    return dictionary_header and dictionary_entry
