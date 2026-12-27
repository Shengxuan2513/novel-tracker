"""
Legado (阅读 3.0) Integration Bridge for NovelTracker.
Enables bidirectional synergy between NovelTracker and Legado:
1. OPDS Catalog Feed: Exposes local downloads as an OPDS standard book repository for 1-tap wireless sync.
2. BookSource Exporter: Generates Legado-compatible JSON book sources from verified scrapers.
3. APK Host & Distribution: Manages local Legado arm64 builds for mobile sideloading.
"""

import hashlib
import json
from pathlib import Path
import re
import socket
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import datetime, timezone
from functools import lru_cache
from typing import List, Optional
from xml.sax.saxutils import escape, quoteattr

from core.book_document import HEADING
from core.catalog_quality import BOOK_IN_TITLE
from core.formatters import EpubFormatter
from core.library_files import iter_library_files
from core.safe_publish import capture_states, publish_outputs
from core.versioned_download import file_version
from core.paths import downloads_dir as default_downloads_dir


def get_local_ip() -> str:
    """
    Detect primary physical LAN IP of the host machine.
    Filters out virtual network cards (Mihomo, Clash TUN, WSL, Tailscale, Docker, APIPA 169.254, loopback 127).
    """
    virtual_keywords = ['mihomo', 'clash', 'tun', 'tap', 'vethernet', 'wsl', 'tailscale', 'loopback', 'pseudo', 'vmware', 'virtual']
    candidates = []

    # 1. Try psutil if available (most reliable for Windows adapter names)
    try:
        import psutil
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        for nic, addr_list in addrs.items():
            if nic in stats and not stats[nic].isup:
                continue
            is_virtual = any(k in nic.lower() for k in virtual_keywords)
            for a in addr_list:
                if a.family == socket.AF_INET:
                    ip = a.address
                    if ip.startswith(('127.', '169.254.', '198.18.', '198.19.')):
                        continue
                    score = 0
                    if not is_virtual:
                        score += 100
                    if any(w in nic.lower() for w in ['wlan', 'wi-fi', '无线', 'ethernet', '以太网']):
                        score += 50
                    if ip.startswith(('192.168.', '10.')):
                        score += 30
                    candidates.append((score, ip))
    except Exception:
        pass

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    # 2. Try socket.gethostbyname_ex
    try:
        _, _, ip_list = socket.gethostbyname_ex(socket.gethostname())
        valid_ips = [
            ip for ip in ip_list
            if not ip.startswith(('127.', '169.254.', '198.18.', '198.19.'))
        ]
        for ip in valid_ips:
            if ip.startswith(('192.168.', '10.')):
                return ip
        if valid_ips:
            return valid_ips[0]
    except Exception:
        pass

    # 3. Fallback to UDP routing socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        if not ip.startswith(('127.', '169.254.', '198.18.', '198.19.')):
            return ip
    except Exception:
        pass
    finally:
        s.close()

    return '127.0.0.1'


_AUTHOR = re.compile(r"^[ \t　]*作[ \t　]*者(?:[ \t　]*[：:]|[ \t　]+)([^\r\n]+)$", re.M)
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _epub_metadata(path):
    """Read only the package metadata. Never load the spine or chapter bodies."""
    with zipfile.ZipFile(path) as archive:
        with archive.open("META-INF/container.xml") as file:
            container = ET.fromstring(file.read(256 * 1024))
        root = container.find(".//{*}rootfile")
        if root is None:
            return "", False
        author, partial = "", False
        with archive.open(root.attrib["full-path"]) as package:
            # Stop when metadata ends, even for a manifest with thousands of items.
            for _, node in ET.iterparse(package):
                if node.tag == "{http://purl.org/dc/elements/1.1/}creator" and node.text and not author:
                    author = node.text.strip()
                if (node.tag == "{http://purl.org/dc/elements/1.1/}description"
                        and node.text == EpubFormatter.INCOMPLETE_DESCRIPTION):
                    partial = True
                if node.tag.rsplit("}", 1)[-1] == "metadata":
                    break
    return author, partial


@lru_cache(maxsize=8192)
def _metadata(path, version, inode, changed):
    """Key only metadata by file identity. URLs must use the current request host."""
    partial = path.stem.endswith("（未完整）")
    if path.suffix.lower() == ".epub":
        try:
            author, marked = _epub_metadata(path)
            partial = partial or marked
        except (zipfile.BadZipFile, LookupError, ET.ParseError, RuntimeError, ValueError, zlib.error):
            # Keep the rest of the catalog usable if one ebook lacks valid metadata.
            author = ""
    else:
        with path.open("r", encoding="utf-8-sig", errors="replace") as file:
            head = file.read(4096)
        first = HEADING.search(head)
        header = head[:first.start()] if first else head
        match = _AUTHOR.search(header)
        author = match.group(1).strip() if match else ""
        partial = partial or "【未完整，含暂缺章节】" in header
    latest = path.lstat()
    if (file_version(latest), latest.st_ino, latest.st_ctime_ns) != (version, inode, changed):
        # A concurrent publish replaced this file during discovery. Do not cache
        # the new author against an old URL or emit a mixed-version entry.
        raise OSError("Book changed during metadata lookup")
    return _INVALID_XML.sub("", author) or "未知", partial


def _opds_entry(path, host):
    info = path.lstat()
    version = file_version(info)
    author, partial = _metadata(path, version, info.st_ino, info.st_ctime_ns)
    mtime = datetime.fromtimestamp(info.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wrapped = BOOK_IN_TITLE.match(path.stem)
    title = (wrapped[1] + path.stem[wrapped.end():] if wrapped else path.stem).strip()
    mime = "application/epub+zip" if path.suffix.lower() == ".epub" else "text/plain"
    encoded = urllib.parse.quote(path.name, safe="")
    url = f"{host}/api/download/version/{version}/{encoded}"
    book_id = hashlib.md5(path.name.encode("utf-8")).hexdigest()
    label = "未完整" if partial else "本地书籍"
    return f"""  <entry>
    <title>{escape(title)}</title>
    <id>urn:novel-tracker:book:{book_id}</id>
    <author>
      <name>{escape(author)}</name>
    </author>
    <updated>{mtime}</updated>
    <summary>NovelTracker {label} ({info.st_size / (1024 * 1024):.2f} MB)</summary>
    <link rel="http://opds-spec.org/acquisition" href={quoteattr(url)} type="{mime}"/>
  </entry>"""


class LegadoBridge:
    def __init__(self, downloads_dir: Optional[str] = None, client_dir: str = "client"):
        self.downloads_dir = downloads_dir or default_downloads_dir()
        self.client_dir = client_dir

    def generate_opds_feed(self, host_url: str) -> str:
        """Generate the Atom feed from readable, published TXT and EPUB files."""
        host = host_url.rstrip("/")
        feed_url = quoteattr(f"{host}/opds")
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        entries = []
        for path in sorted(iter_library_files(self.downloads_dir)):
            if path.suffix.lower() not in (".epub", ".txt"):
                continue
            try:
                entries.append(_opds_entry(path.absolute(), host))
            except (OSError, OverflowError, ValueError):
                # A file may be renamed or removed while the directory is scanned.
                continue

        return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opds="http://opds-spec.org/2010/catalog">
  <id>urn:uuid:novel-tracker-opds-catalog</id>
  <title>NovelTracker 本地私有书库 (Legado专属)</title>
  <updated>{now_str}</updated>
  <author>
    <name>NovelTracker</name>
  </author>
  <link rel="self" href={feed_url} type="application/atom+xml;profile=opds-catalog;kind=navigation"/>
  <link rel="start" href={feed_url} type="application/atom+xml;profile=opds-catalog;kind=navigation"/>
{chr(10).join(entries)}
</feed>"""

    def export_sources(self, destination):
        """Only create new source lists or reuse the exact same exported content."""
        path = Path(destination).expanduser()
        if path.is_symlink() or path.name.casefold() in {"config.json", "watchlist.json", "source_cache.json"}:
            raise ValueError("该路径是配置、书架、缓存或链接，请改用新的书源文件名。")
        path = path.resolve()
        sources = self.generate_legado_book_sources()
        content = json.dumps(sources, ensure_ascii=False, indent=2).encode("utf-8")
        expected = capture_states([path])
        if expected[str(path)] is not None:
            if (path.is_file() and path.stat().st_size == len(content)
                    and path.read_bytes() == content):
                return len(sources)
            raise ValueError("目标文件已存在且内容不同，请指定新的书源文件名。")
        with publish_outputs([path], expected=expected) as staged:
            Path(staged[str(path)]).write_bytes(content)
        return len(sources)

    def generate_legado_book_sources(self) -> List[dict]:
        """
        Converts NovelTracker's top verified scrapers into Legado 3.0 standard BookSource format.
        """
        sources = [
            {
                "bookSourceName": "NovelTracker - 飘天文学 (优质极速源)",
                "bookSourceUrl": "https://www.piaotia.com",
                "bookSourceType": 0,
                "enabled": True,
                "enabledExplore": True,
                "weight": 100,
                "customOrder": 1,
                "header": "{\"User-Agent\": \"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0\"}",
                "searchUrl": "/modules/article/search.php?searchtype=articlename&searchkey={{key}}",
                "ruleSearch": {
                  "bookList": "tr:has(td.odd)",
                  "name": "td:nth-child(1) a@text",
                  "author": "td:nth-child(3)@text",
                  "bookUrl": "td:nth-child(1) a@href",
                  "latestChapter": "td:nth-child(2) a@text"
                },
                "ruleToc": {
                  "chapterList": "div.centent li a",
                  "chapterName": "text",
                  "chapterUrl": "href"
                },
                "ruleContent": {
                  "content": "div#content@textNodes"
                }
            },
            {
                "bookSourceName": "NovelTracker - 速读谷 (稳定多页源)",
                "bookSourceUrl": "https://www.sudugu.cc",
                "bookSourceType": 0,
                "enabled": True,
                "enabledExplore": True,
                "weight": 95,
                "customOrder": 2,
                "header": "{\"User-Agent\": \"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0\"}",
                "searchUrl": "/search.html?searchtype=all&searchkey={{key}}",
                "ruleSearch": {
                  "bookList": ".book-item, li:has(a.book-name)",
                  "name": "a.book-name@text",
                  "author": "span.author@text",
                  "bookUrl": "a.book-name@href"
                },
                "ruleToc": {
                  "chapterList": "#chapterlist a, .chapter-list a",
                  "chapterName": "text",
                  "chapterUrl": "href"
                },
                "ruleContent": {
                  "content": "#content@textNodes",
                  "nextContentUrl": "a:contains(下一页)@href"
                }
            }
        ]
        return sources
