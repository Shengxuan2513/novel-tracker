"""Chapter title parsing and Chinese numeral conversion."""

import re
from typing import Optional, Tuple

# Keep catalog links, local headings and page checks on the same digit set.
CHAPTER_NUMBER_PATTERN = r"[0-9０-９〇零一二两兩三四五六七八九十百千万萬]+"
NUMBERED_CHAPTER_PATTERN = rf"第\s*{CHAPTER_NUMBER_PATTERN}\s*[章节節回集篇]"
_NUMERAL = re.compile(CHAPTER_NUMBER_PATTERN)

CHINESE_NUM_MAP = {
    '零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '兩': 2, '三': 3, '四': 4,
    '五': 5, '六': 6, '七': 7, '八': 8, '九': 9,
    '十': 10, '百': 100, '千': 1000, '万': 10000, '萬': 10000,
}


def chinese_to_int(cn_num_str: str) -> Optional[int]:
    """Parse the leading numeral, including digit strings like 一〇二 and units like 兩百."""
    match = _NUMERAL.match((cn_num_str or "").strip())
    if not match:
        return None
    # Accumulate adjacent digits before applying a unit. Otherwise both
    # 一零一 and 二零一 would collapse to 1, and 一〇〇 could become zero.
    total = section = digits = 0
    for char in match[0]:
        value = int(char) if char.isdecimal() else CHINESE_NUM_MAP[char]
        if value < 10:
            digits = digits * 10 + value
        elif value < 10000:
            section += (digits or 1) * value
            digits = 0
        else:
            total += (section + digits or 1) * 10000
            section = digits = 0
        # Chapter numbers are stored as floats. Avoid rounding two different
        # oversized labels to the same identity or parsing huge digit strings.
        if total + section + digits >= 2**53:
            return None
    return total + section + digits


CHAPTER_PATTERNS = [
    # A chapter inside a volume takes precedence over the volume number.
    # Within a subtitle the next mention of another chapter is just prose.
    re.compile(rf'第\s*({CHAPTER_NUMBER_PATTERN})\s*[章节節回篇]'),
    re.compile(rf'第\s*({CHAPTER_NUMBER_PATTERN})\s*集'),
    re.compile(r'Chapter\s*([0-9０-９]+)', re.IGNORECASE),
    re.compile(r'^\s*([0-9０-９]+)[.．、\s\-_]'),
    re.compile(rf'第\s*({CHAPTER_NUMBER_PATTERN})\s*卷'),
    re.compile(r'^\s*([0-9０-９]{1,5})\b'),
]

SPECIAL_CHAPTERS = {
    '终章': 999998,
    '終章': 999998,
    '大结局': 999999,
    '大結局': 999999,
    '完本感言': 1000000,
    '完结感言': 1000000,
    '完結感言': 1000000,
    '后记': 999990,
    '後記': 999990,
    '番外': 999900,
    '序章': 0,
    '楔子': 0,
    '引子': 0,
    '前言': 0,
}


def extract_chapter_number(title: str) -> Tuple[float, str]:
    """Return a comparable ordinal and the original, trimmed chapter title."""
    clean_title = (title or "").strip()
    for pattern in CHAPTER_PATTERNS:
        match = pattern.search(clean_title)
        if match:
            number = chinese_to_int(match[1])
            if number is not None:
                return float(number), clean_title

    for key, value in SPECIAL_CHAPTERS.items():
        if key in clean_title:
            return float(value), clean_title
    return 0.0, clean_title
