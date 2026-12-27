"""
Universal Heuristic Content Extractor.
Extracts main novel chapter text from heterogeneous HTML pages without hardcoded XPath/CSS selectors.
Uses trafilatura as primary engine with DOM text-density fallback.
"""

import re
from typing import Optional
from bs4 import BeautifulSoup
import trafilatura


_ESCAPED_AMP = re.compile(r"&(?:amp|#0*38|#x0*26);", re.I)


# Recall-oriented extraction can include a long sidebar, especially when the
# story ends with just one sentence. Remove explicit page furniture before
# either reader ranks blocks by length. Match structural labels, never prose.
_PERIPHERAL = (
    "aside, nav, footer, .sidebar, #sidebar, .advertisement, .ad, .comment, .comments, "
    ".recommend, #recommend, .recommendations, .related-books, #related-books"
)
_STORY = "article, #content, #chaptercontent, .chapter-content"


def _without_sidebars(html):
    soup = BeautifulSoup(html, "html.parser")
    sidebars = soup.select(_PERIPHERAL)
    # Some sites use a list as the wrapper for the entire chapter.
    # Only discard a book/chapter list separate from an identifiable story.
    lists = soup.select(".book-list, .chapter-list")
    if lists:
        stories = soup.select(_STORY)
        if len(stories) == 1:
            story = stories[0]
            for node in lists:
                if node is not story and node not in story.parents and story not in node.parents:
                    sidebars.append(node)
    if not sidebars:
        return html
    for node in sidebars:
        if node.parent is not None:
            node.decompose()
    return str(soup)


class HeuristicExtractor:
    def __init__(self):
        pass

    def extract_article_text(self, html_content: str, url: Optional[str] = None) -> str:
        """
        Heuristically extract the main story text from an arbitrary HTML document.
        """
        if not html_content or not html_content.strip():
            return ""

        try:
            html_content = _without_sidebars(html_content)
        except Exception:
            # The other parser may still be able to read malformed markup.
            pass

        # Engine 1: Trafilatura (State of the art web text extraction)
        try:
            # Its TXT serializer unescapes the already parsed text again.
            # For escaped ampersands, read the structured output instead so
            # prose like "&amp;lt;" in the HTML stays the literal text "&lt;".
            structured = bool(_ESCAPED_AMP.search(html_content))
            extracted_text = trafilatura.extract(
                # The underlying HTML parser recognizes the lowercase alias.
                html_content.replace("&AMP;", "&amp;") if structured else html_content,
                url=url,
                include_comments=False,
                include_tables=False,
                include_images=False,
                include_links=False,
                output_format="xml" if structured else "txt",
                favor_recall=True
            )
            if structured and extracted_text:
                main = BeautifulSoup(extracted_text, "xml").find("main")
                extracted_text = main.get_text("\n", strip=True) if main else ""
            if extracted_text and len(extracted_text.strip()) > 200:
                return extracted_text.strip()
        except Exception:
            pass

        # Engine 2: DOM Text-Density / Paragraph Cluster Fallback
        return self._dom_density_fallback(html_content)

    def _dom_density_fallback(self, html_content: str) -> str:
        """
        Fallback parser: Cleans non-content elements and selects the highest text-density node.
        """
        try:
            soup = BeautifulSoup(html_content, "html.parser")

            # Remove noise tags
            for tag in soup([
                "script", "style", "iframe", "header", "footer", "nav",
                "aside", "noscript", "svg", "button", "input", "form"
            ]):
                tag.decompose()

            # Remove known comment / ad class containers
            for noisy in soup.select(".comment, .comments, .sidebar, .ad, .advertisement, .nav, .header, .footer"):
                noisy.decompose()

            # Search candidates: divs / articles with high paragraph counts
            candidate_blocks = []
            for container in soup.find_all(["div", "article", "section", "main"]):
                p_tags = container.find_all("p", recursive=False)
                if len(p_tags) >= 3:
                    text_len = sum(len(p.get_text(strip=True)) for p in p_tags)
                    candidate_blocks.append((text_len, "\n\n".join(p.get_text(strip=True) for p in p_tags if p.get_text(strip=True))))
                else:
                    # Check direct text length
                    direct_text = container.get_text("\n", strip=True)
                    if len(direct_text) > 300:
                        candidate_blocks.append((len(direct_text), direct_text))

            if candidate_blocks:
                candidate_blocks.sort(key=lambda x: x[0], reverse=True)
                return candidate_blocks[0][1]

            # Short continuation pages must keep even a one-character ending.
            # Ignore the document title and navigation outside the story.
            bodies = soup.select(_STORY)
            if len(bodies) == 1:
                body = bodies[0]
                for br in body.find_all("br"):
                    br.replace_with("\n")
                for paragraph in body.find_all("p"):
                    paragraph.insert_after("\n")
                return body.get_text().strip()

            # Last resort: all p tags on page
            all_p = [p.get_text(strip=True) for p in soup.find_all("p") if len(p.get_text(strip=True)) > 10]
            if all_p:
                return "\n\n".join(all_p)

            return soup.get_text("\n", strip=True)
        except Exception:
            return ""
