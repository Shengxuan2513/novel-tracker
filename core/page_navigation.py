"""Chapter labels, explicit navigation controls and page identity checks."""

import re
from typing import Optional
from urllib.parse import urldefrag, urljoin, urlsplit

from core.catalog_quality import BOOK_IN_TITLE, identity, known_author
from core.exceptions import BookIdentityConflict, NetworkProbeError
from core.parser import CHAPTER_NUMBER_PATTERN


_CHAPTER = re.compile(
    rf"第\s*{CHAPTER_NUMBER_PATTERN}\s*[章节節回集卷篇]"
    r"|Chapter\s*\d+|^\d+(?:[.、]|\s+)"
    r"|^(?:序章|楔子|引子|前言|尾[声聲]|番外|[终終]章|大[结結]局|完本感言|完[结結]感言|后记|後記)", re.I
)
_CHAPTER_NAV = re.compile(r"([上下])一?章(?:[：:].*)?")
_PAGE_NAV = re.compile(
    r"(?:(?:请|請)?(?:点击|點擊)?(?:下一?[页頁]|[后後]一[页頁])(?:[继繼][续續][阅閱][读讀])?|nextpage|next)", re.I
)
_PREVIOUS = re.compile(r"(?:上一?[页頁]|前一[页頁]|prev(?:ious)?(?:page)?)", re.I)


def chapter_label(text: str) -> bool:
    """Match a candidate chapter link, including numeric and special titles."""
    return bool(text and len(text) <= 60 and _CHAPTER.search(text) and not chapter_navigation(text))


def control_label(text: str) -> str:
    return re.sub(r"\s+", "", text).strip("【】[]<>«»‹›→←《》")


def chapter_navigation(text: str) -> bool:
    return bool(_CHAPTER_NAV.fullmatch(control_label(text)))


def catalog_control(text: str) -> bool:
    """Recognize non-chapter links included in a site's catalog container."""
    label = control_label(text)
    return bool(chapter_navigation(label) or _PAGE_NAV.fullmatch(label) or _PREVIOUS.fullmatch(label)
                or re.fullmatch(r"(?:返回|查看|回到)?(?:[首末尾][页頁]|目[录錄]|章[节節]目[录錄]|全部章[节節])"
                                r"|加入[书書]架|开始阅读|下一本|上一本|更多章[节節]|第?\d+[页頁]", label))


def navigation_url(node, current_url: str) -> Optional[str]:
    """Disabled controls mark the end. Broken active links are not an ending."""
    if (node.get("aria-disabled") == "true" or node.has_attr("disabled")
            or "disabled" in node.get("class", [])):
        return None
    href = node.get("href", "").strip()
    try:
        target = urldefrag(urljoin(current_url, href))[0]
        parsed = urlsplit(target)
    except ValueError as error:
        raise NetworkProbeError("后续页面链接格式无效。") from error
    if (not href or href.startswith("#") or not parsed.hostname
            or parsed.scheme not in ("http", "https")):
        raise NetworkProbeError("后续页面缺少有效链接，无法确认完整性。")
    return target


def check_origin(initial: str, target: str) -> None:
    if urlsplit(initial).hostname != urlsplit(target).hostname:
        raise NetworkProbeError("后续页面指向其他站点，已停止获取。")


def next_link(soup, current_url: str, kind: str) -> Optional[str]:
    """Distinguish the next catalog page, continuation page and next chapter."""
    for node in soup.find_all(["a", "link"]):
        label = control_label(node.get("aria-label") or node.get_text(strip=True))
        if kind == "previous":
            if not _PREVIOUS.fullmatch(label):
                if ("prev" not in node.get("rel", []) or chapter_navigation(label)
                        or chapter_label(label)):
                    continue
        elif kind == "chapter":
            match = _CHAPTER_NAV.fullmatch(label)
            if not match or match[1] != "下":
                continue
        elif kind == "page" and label.lower() == "next":
            continue
        elif not _PAGE_NAV.fullmatch(label):
            # A generic rel=next in a reader can point to the next *chapter*.
            if kind != "catalog" or "next" not in node.get("rel", []):
                continue
            if chapter_navigation(label) or chapter_label(label):
                continue
        target = navigation_url(node, current_url)
        if target:
            check_origin(current_url, target)
            return target
    return None


def chapter_identity(soup) -> dict:
    """Use only book-specific evidence. An h1 usually names the chapter."""
    result = {}
    for key, pattern in (("title", r"^og:(?:novel:)?book_name$"),
                         ("author", r"^og:(?:novel:)?author$")):
        node = soup.find("meta", property=re.compile(pattern, re.I), content=True)
        if node:
            result[key] = node["content"].strip()
    if not result.get("title") and soup.title:
        found = BOOK_IN_TITLE.search(soup.title.get_text(strip=True))
        if found:
            result["title"] = found[1]
    return result


def merge_identity(expected: dict, page: dict) -> None:
    """Reject contradictory metadata, allowing a page to omit unknown fields."""
    additions = {}
    for field, normalize, label in (("title", identity, "书名"), ("author", known_author, "作者")):
        previous, candidate = normalize(expected.get(field)), normalize(page.get(field))
        if not candidate or candidate in ("未知小说", "未命名小说"):
            continue
        if previous and previous not in ("未知小说", "未命名小说") and previous != candidate:
            raise BookIdentityConflict(f"后续页面的{label}与当前书籍不一致，已停止获取。")
        if not previous or previous in ("未知小说", "未命名小说"):
            additions[field] = page[field]
    expected.update(additions)
