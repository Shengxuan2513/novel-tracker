"""
Rule-based Novel Content and Catalog Extractor.
Loads declarative JSON source rules from sources/rules/ to provide high-precision,
instant DOM extraction for known novel sites, complementing heuristic extractors.
"""

import json
import os
import re
import urllib.parse
from typing import Dict, List, Optional, Tuple
from bs4 import BeautifulSoup
from core.parser import extract_chapter_number
from core.page_navigation import catalog_control, chapter_label
from core.heuristic_extractor import HeuristicExtractor


def _select_body(soup, selector):
    # A CSS selector list returns matches in document order. Built-in rules
    # instead list simple IDs/classes from most specific to least specific.
    # Keep complex custom selectors intact (e.g. :is(...) or [attr="a,b"]).
    choices = selector.split(",")
    if not all(re.fullmatch(r"[.#][\w-]+", choice.strip()) for choice in choices):
        return soup.select_one(selector)
    for choice in choices:
        body = soup.select_one(choice.strip())
        if body is not None:
            return body
    return None


_RELATED = re.compile(r"(?:^|[-_ ])(?:recommend(?:ed|ations?)?|related|sidebar|ranking|hotlist)(?:$|[-_ ])", re.I)


def _peripheral(node):
    for parent in node.parents:
        if parent.name in ("aside", "header", "footer"):
            return True
        labels = [parent.get("id", ""), *parent.get("class", [])]
        if any(_RELATED.search(value) for value in labels):
            return True
    return False


class RuleBasedExtractor:
    def __init__(self, rules_dir: Optional[str] = None):
        if rules_dir is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            self.rules_dir = os.path.join(base_dir, "sources", "rules")
        else:
            self.rules_dir = rules_dir

        self.rules: List[dict] = []
        self.domain_map: Dict[str, dict] = {}
        self.load_rules()

    def load_rules(self) -> None:
        """Load all JSON source rules from rules directory."""
        self.rules = []
        self.domain_map = {}
        if not os.path.exists(self.rules_dir):
            return

        for filename in os.listdir(self.rules_dir):
            if filename.endswith(".json"):
                path = os.path.join(self.rules_dir, filename)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        rule = json.load(f)
                        self.rules.append(rule)
                        domains = rule.get("domains", [])
                        for d in domains:
                            self.domain_map[d.lower()] = rule
                except Exception:
                    pass

    def get_rule_for_url(self, url: str) -> Optional[dict]:
        """Find matching rule based on URL host."""
        if not url:
            return None
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        # A mobile/site-specific rule takes precedence over its parent domain.
        while host:
            if host in self.domain_map:
                return self.domain_map[host]
            host = host.partition(".")[2]
        return None

    def extract_catalog(self, html: str, base_url: str) -> List[Tuple[int, str, str, float]]:
        """
        Extract chapter catalog using matched rule.
        Returns: [(index, title, full_url, chapter_num), ...]
        """
        return self.catalog_rows(BeautifulSoup(html, "html.parser"), base_url)

    def catalog_rows(self, soup, base_url, *, include_generic=False, start_idx=1):
        """Augment numbered links in DOM order without losing other volumes."""
        rule = self.get_rule_for_url(base_url) or {}
        catalog = rule.get("catalog", {})
        selector = catalog.get("list_selector")
        if not selector and not include_generic:
            return []
        selected = {id(node) for node in soup.select(selector)} if selector else set()
        source_host = urllib.parse.urlsplit(base_url).hostname
        rows, nav_rows = [], []
        seen = set()
        for node in soup.find_all("a"):
            matched = id(node) in selected
            if not matched and not include_generic:
                continue
            title = node.get_text(strip=True)
            numbered = chapter_label(title)
            if (not title or len(title) > 120 or not (numbered or matched)
                    or catalog_control(title) or _peripheral(node)):
                continue
            attr = catalog.get("url_attr", "href") if matched else "href"
            href = (node.get(attr) or "").strip()
            if not href or href.startswith("#"):
                continue
            try:
                url = urllib.parse.urldefrag(urllib.parse.urljoin(base_url, href))[0]
                parsed = urllib.parse.urlsplit(url)
                if (parsed.scheme not in ("http", "https") or not parsed.hostname
                        or parsed.hostname != source_host or url == base_url or url in seen):
                    continue
            except ValueError:
                continue
            if not matched and node.find_parent("nav"):
                nav_rows.append((title, url, matched, numbered))
                continue
            seen.add(url)
            rows.append((title, url, matched, numbered))

        if not rows:
            for item in nav_rows:
                if item[1] not in seen:
                    rows.append(item)
                    seen.add(item[1])

        # One link in a broad rule can just be the book's detail page. Use
        # unnumbered titles only when at least two distinct rule links agree.
        allow_plain = sum(matched for _, _, matched, _ in rows) >= 2
        result = []
        for title, url, matched, numbered in rows:
            if numbered or (matched and allow_plain):
                number, _ = extract_chapter_number(title)
                result.append((start_idx + len(result), title, url, number))
        return result

    def extract_content(self, html: str, url: str = "") -> Optional[str]:
        """Keep the original minimum length for standalone rule callers."""
        text = self.extract_page_content(html, url)
        return text if text is not None and len(text) >= 50 else None

    def extract_page_content(self, html: str, url: str = "") -> Optional[str]:
        """Return the matched page text, including an empty string, or None for no match."""
        rule = self.get_rule_for_url(url)
        if not rule or "content" not in rule:
            return None

        cont_rule = rule["content"]
        body_sel = cont_rule.get("body_selector")
        if not body_sel:
            return None

        soup = BeautifulSoup(html, "html.parser")

        # 1. Remove noise elements
        for noise_sel in cont_rule.get("remove_selectors", []):
            for el in soup.select(noise_sel):
                el.decompose()

        # 2. Extract body
        body = _select_body(soup, body_sel)
        if not body:
            return None

        # Convert breaks before flattening paragraphs. Inline emphasis must
        # remain attached to its sentence, including inside a paragraph.
        for br in body.find_all("br"):
            br.replace_with("\n")
        for paragraph in body.find_all(["p", "div", "section", "blockquote", "li", "h1", "h2"]):
            paragraph.insert_before("\n")
            paragraph.insert_after("\n")

        raw_text = body.get_text()

        # 3. Clean specific regex noise patterns defined in rule
        for pat in cont_rule.get("clean_regexes", []):
            raw_text = re.sub(pat, "", raw_text, flags=re.IGNORECASE)

        # Whole-line promotions must not eat quoted text or a story's use of
        # a URL. Keep clean_regexes for existing custom rules and inline tails.
        ads = [re.compile(pattern, re.I) for pattern in cont_rule.get("clean_line_regexes", [])]
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        lines = [line for line in lines if not any(ad.fullmatch(line) for ad in ads)]
        return "\n\n".join(lines)


class DualTrackExtractor:
    """
    Dual-track Extractor combining RuleBasedExtractor (Priority 1)
    and HeuristicExtractor (Priority 2 Fallback).
    """
    def __init__(self, rules_dir: Optional[str] = None):
        self.rule_extractor = RuleBasedExtractor(rules_dir=rules_dir)
        self.heuristic_extractor = HeuristicExtractor()

    def extract_article_text(self, html_content: str, url: Optional[str] = None) -> str:
        """
        Extracts clean text using rule if available, else falls back to heuristic DOM analysis.
        """
        if url:
            # The last page may be just one sentence. Validate length after
            # joining pages, and let the pipeline reject empty or blocked bodies
            # instead of treating unrelated sidebar text as a replacement.
            rule_text = self.rule_extractor.extract_page_content(html_content, url=url)
            if rule_text is not None:
                return rule_text

        # Fallback to heuristic extraction
        return self.heuristic_extractor.extract_article_text(html_content, url=url)
