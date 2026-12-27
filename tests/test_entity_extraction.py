"""HTML entities in literary examples should be decoded exactly once."""
from html import escape
from unittest.mock import patch

import pytest

from core.heuristic_extractor import HeuristicExtractor


PROSE = "山路边的溪流还带着初春的寒意，伞下的两个人安静地看着水面。" * 15


def page(example):
    return (f"<html><body><article><p>{PROSE}</p><p>{example}</p></article>"
            "<script>不要保存脚本</script></body></html>")


@pytest.mark.parametrize("example", [
    "他写道：旧信已经收到了。",
    "他说：“3 < 5，7 > 4，A&B 也不例外。”",
    "纸上写着 &amp;、&lt;、&gt;、&copy;、&#20320; 和 &#x597D;。",
    "原文逐字是 &lt;em&gt;、<em>、&amp;lt; 和 </em>。",
])
def test_text_round_trips_through_the_primary_extractor(example):
    extractor = HeuristicExtractor()
    with patch.object(extractor, "_dom_density_fallback", return_value="") as fallback:
        text = extractor.extract_article_text(page(escape(example)))
    fallback.assert_not_called()
    assert PROSE in text
    assert example in text
    assert "不要保存脚本" not in text


@pytest.mark.parametrize("amp", ["&amp;", "&AMP;", "&#38;", "&#038;", "&#x26;", "&#X026;"])
def test_numeric_ampersands_and_real_html_structure(amp):
    example = f"她<em>读</em>出{amp}copy;。<br>下一行是&copy;。"
    lines = HeuristicExtractor().extract_article_text(page(example)).splitlines()
    assert "她读出&copy;。" in lines
    assert "下一行是©。" in lines


def test_dom_fallback_receives_the_original_html():
    example = "文字包括 &lt;、A&B 和 1 < 2。"
    with patch("core.heuristic_extractor.trafilatura.extract", return_value=None):
        text = HeuristicExtractor().extract_article_text(page(escape(example)))
    assert example in text
