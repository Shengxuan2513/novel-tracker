"""Opt-in CLI updates. Only existing dedicated editions are eligible."""
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from core._update_checks import output_paths
from core.catalog_quality import identity, known_author, matches_book
from core.export_guard import export_metadata
from core.incremental_updater import IncrementalNovelUpdater
from core.library_files import is_library_file, iter_library_files
from core.parser import SPECIAL_CHAPTERS
from core.paths import downloads_dir
from core.safe_publish import file_state


def _verify_paths(path):
    for candidate in map(Path, output_paths(path)):
        if os.path.lexists(candidate) and (
            not is_library_file(candidate) or candidate.stat().st_nlink != 1
        ):
            raise ValueError("同名文件不是独立的普通文件，已取消续更。")
    if not path.is_file():
        raise ValueError("本地文件已移走，已取消续更。")


def _verify_exports(path, name, expected, local):
    # Manual updates accept ordinary books. Unattended updates require a
    # recognized export with its own metadata, never just a matching filename.
    headings = [chapter.title for chapter in local.values()]
    for candidate in map(Path, output_paths(path)):
        if candidate.exists():
            try:
                title, author, count, original = export_metadata(candidate)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                if candidate.suffix == ".txt" and candidate.with_suffix(".epub").is_file():
                    raise ValueError(
                        f"无法核实 {candidate.name} 的导出标识，原文件未修改。"
                        "旧版从 EPUB 续更时可能遗漏 TXT 文件头。无新章时手动续更不会补写文件头。"
                        "请先核对两个版本，将 TXT 移到书库外备份，保留同名 EPUB，"
                        "有新章时再续更以重建 TXT。也可另选目录重新导出。"
                    ) from error
                raise ValueError(f"无法核实 {candidate.name} 的导出格式，请使用手动续更。") from error
            if (not matches_book({"title": title, "author": author}, name, expected)
                    or count != len(headings) or original != headings):
                raise ValueError(f"无法核实 {candidate.name} 的书名、作者或原有章目。")


async def _verified_catalog(updater, book, title, author):
    # A saved directory is a hint, never proof of identity. Check the actual
    # metadata on every pass, without re-downloading sample chapters each time.
    engine = updater.universal_engine
    url = book.get("catalog_url")
    if not url:
        cached = engine.source_cache.get(title, author=author) or {}
        if cached.get("status") == "healthy":
            url = cached.get("catalog_url")
    if url:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("已保存的目录网址无效。")
        meta, rows = await updater.catalog_extractor.discover_catalog(url)
    else:
        async def log(message):
            print(message)

        meta, rows, url = await engine.select_catalog(title, author, log)
    if not rows or not url or not matches_book(meta, title, author):
        raise ValueError("无法核实目录、书名和作者，已取消续更。")
    return url, rows


class AutoUpdates:
    """Index one snapshot of the library per check, never derive a path from input."""

    def __init__(self, tracker, books, library_dir=None):
        self.tracker = tracker
        self.directory = Path(library_dir or downloads_dir()).expanduser().resolve()
        self._names = Counter(identity(b["book_name"]) for b in books)
        self._files = defaultdict(list)
        for path in iter_library_files(self.directory):
            match = re.fullmatch(r"《(.+)》", path.stem)
            if match and path.suffix.lower() in (".txt", ".epub"):
                self._files[identity(match[1])].append(path)

    async def sync(self, book):
        """Return tracker arguments and local status, or None for notification only."""
        name, expected = book["book_name"], book.get("author")
        key = identity(name)
        files = self._files.get(key)
        if not files:
            return None
        if (self._names[key] != 1 or len({p.stem for p in files}) != 1
                or any(p.suffix not in (".txt", ".epub") for p in files)):
            raise ValueError("书架或本地存在同名歧义，请核对书名和小写扩展名。")
        if not known_author(expected):
            raise ValueError("书架缺少作者，请先用 follow 书名 --author 作者 核实。")
        path = next((p for p in files if p.suffix == ".txt"), files[0])
        _verify_paths(path)

        def guard(title, author):
            _verify_paths(path)
            if not matches_book({"title": title, "author": author}, name, expected):
                raise ValueError("本地文件与书架的书名或作者不符，已取消续更。")
            current = self.tracker.get_book(name)
            if (not current or current.get("follow_id") != book.get("follow_id")
                    or known_author(current.get("author")) != known_author(expected)):
                raise ValueError("关注记录已更改，已取消续更。")

        print(f"  自动续更 {path.name}（写入 TXT 和 EPUB，旧版本保留 .bak）")
        updater = IncrementalNovelUpdater(output_dir=str(self.directory))
        progress = {}

        async def catalog(title, author, local):
            _verify_exports(path, name, expected, local)
            url, rows = await _verified_catalog(updater, book, title, author)
            numbered = [row for row in rows if row[3] > 0 and row[3] not in SPECIAL_CHAPTERS.values()]
            if not any(row[3] in local for row in numbered):
                raise ValueError("目录与本地没有重合章节，已取消续更。")
            _, heading, chapter_url, number = max(numbered, key=lambda row: row[3])
            if number < max(max(local), book.get("last_known_chapter_num", 0)):
                raise ValueError("目录落后于本地或书架进度，已取消续更。")
            progress.update(new_chapter_title=heading, new_chapter_num=number,
                            new_chapter_url=chapter_url, source_name=urlsplit(url).hostname,
                            catalog_url=url)
            return url, rows

        before = file_state(path)
        complete = await updater.update_book(path, guard=guard, catalog_provider=catalog)
        status = "updated" if before != file_state(path) else "current"
        return progress, status if complete else "incomplete"
