"""Receive a reader-confirmed chapter locally without changing full-book exports."""
import asyncio
import ipaddress
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from bs4 import BeautifulSoup

from core.book_document import HEADING, Chapter, parse_document, render_document
from core.chapter_storage import chapter_identity
from core.exceptions import DataIncompleteError, NetworkProbeError
from core.heuristic_extractor import HeuristicExtractor
from core.page_navigation import chapter_identity as page_identity, merge_identity, next_link
from core.paths import downloads_dir
from core.pipeline import RegexCleaningPipeline
from core.safe_publish import ConcurrentBookChange, capture_states, publish_outputs
from core.text_quality import visible_length


class RelayError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _field(payload, key, limit=None):
    value = payload.get(key, "")
    if not isinstance(value, str):
        raise RelayError(400, f"{key} 必须为字符串。")
    value = value.strip()
    if re.search(r"[\x00\ud800-\udfff\ufffe\uffff]", value) or (
        limit and (len(value) > limit or len(value.splitlines()) > 1 or re.search(r"[\x00-\x1f\x7f]", value))
    ):
        raise RelayError(400, f"{key} 长度或格式不正确。")
    return value


def _metadata(payload):
    title = _field(payload, "book_title", 80)
    if title.startswith("《") and title.endswith("》"):
        title = title[1:-1].strip()
    heading = _field(payload, "chapter_title", 160)
    author = _field(payload, "author", 80) or "未知"
    if title in ("", "未知小说", "未命名小说"):
        raise RelayError(400, "请填写准确的书名。")
    if not HEADING.fullmatch(heading):
        raise RelayError(400, "请核对章号，例如第1章、第一章或 Chapter 1。")
    return title, author, heading


def _chapter(heading, body):
    if HEADING.search(body):
        # Apply the same list-versus-chapter rules as a later file import.
        try:
            _, parsed = parse_document(f"{heading}\n\n{body}")
        except ValueError as error:
            raise RelayError(422, "无法确认正文只含一章，请核对章节标题。") from error
        if len(parsed) != 1:
            raise RelayError(422, "正文中还有章节标题，请只提交一章正文。")
    number, _ = chapter_identity(heading)
    return Chapter(int(number), heading, body)


def _paragraphs(text):
    # Ignore indentation and blank lines but keep genuine edits within sentences.
    return [line.strip() for line in text.splitlines() if line.strip()]


def _error(status, message):
    return web.json_response({"status": "error", "message": message}, status=status)


def _local_request(request):
    try:
        host = urlsplit("//" + request.host).hostname
        return host in ("localhost", "127.0.0.1", "::1") and ipaddress.ip_address(request.remote).is_loopback
    except ValueError:
        return False


class RelayServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 8765, output_dir=None):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("接力仅支持本机回环地址。")
        self.host = host
        self.port = port
        self.output_dir = output_dir or downloads_dir()
        self._root = Path(self.output_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()

    async def handle_ping(self, request: web.Request) -> web.Response:
        if not _local_request(request):
            return _error(403, "仅允许本机访问。")
        return web.json_response({
            "status": "ok", "service": "NovelTracker Relay Server", "port": self.port,
            "relay_protocol": 2,
        }, headers={"Cache-Control": "no-store"})

    def _receive(self, payload):
        title, author, heading = _metadata(payload)
        text = _field(payload, "text")
        html = _field(payload, "html")
        source_url = _field(payload, "url", 4096)
        if not text and not html:
            raise RelayError(400, "缺少正文，请选择章节文字。")
        # Legacy clients can supply HTML. Never fetch links or follow pagination.
        if not text:
            soup = BeautifulSoup(html, "html.parser")
            meta = {"title": title, "author": author}
            try:
                merge_identity(meta, page_identity(soup))
                if next_link(soup, source_url or "https://relay.invalid/", "page"):
                    raise RelayError(422, "页面显示仍有下一页，请合并整章后提交正文。")
            except NetworkProbeError as error:
                raise RelayError(422, "页面的书名、作者或分页信息不一致，请核对。") from error
            author = _field(meta, "author", 80)
            h1 = soup.find("h1")
            if h1:
                label = h1.get_text(strip=True)
                if HEADING.fullmatch(label) and chapter_identity(label)[0] != chapter_identity(heading)[0]:
                    raise RelayError(422, "页面的章号与提交的章号不一致，请核对。")
            text = HeuristicExtractor().extract_article_text(html, url=source_url or None)

        body = RegexCleaningPipeline(min_char_length=200).clean_text(text, chapter_title=heading)
        chapter = _chapter(heading, body)
        with self._write_lock:
            path, duplicate, count = self._store(title, author, chapter)
        return {
            "status": "success", "message": "该章已保存，无需重复写入。" if duplicate else "接力章节已保存。",
            "character_count": visible_length(body), "chapter_count": count,
            "duplicate": duplicate, "saved_txt": path.name,
        }

    def _store(self, title, author, incoming):
        safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).rstrip(". ")
        if not safe:
            raise RelayError(400, "请填写有效书名。")
        path = self._root / f"《{safe}》（浏览器接力）.txt"
        if len(path.name.encode("utf-8")) > 251:
            raise RelayError(400, "生成的文件名太长，请缩短书名。")
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RelayError(409, "接力路径不是普通文件，请先核对。")
        expected = capture_states([path])
        header = f"《{title}》\n作者：{author}\n【浏览器接力同步版】\n{'=' * 60}"
        chapters = []
        if path.exists():
            try:
                old_header, chapters = parse_document(path.read_text(encoding="utf-8-sig"))
            except ValueError as error:
                raise RelayError(409, "已有接力文件无法解析，请先核对，原文件未修改。") from error
            if old_header != header:
                raise RelayError(409, "书名、作者或文件标识与已有接力文件不符，请先核对。")
            normalized = _paragraphs(incoming.body)
            for previous in chapters:
                same_text = _paragraphs(previous.body) == normalized
                if previous.number == incoming.number:
                    if same_text and chapter_identity(previous.title) == chapter_identity(incoming.title):
                        return path, True, len(chapters)
                    raise RelayError(409, "同章已有不同标题或正文，原文件未修改。")
                if same_text:
                    raise RelayError(409, "其他章号下已有相同正文，请核对章节。")

        chapters.append(incoming)
        chapters.sort(key=lambda item: item.number)
        rendered = render_document(header, chapters)
        # A newly inserted numeric heading can be ambiguous next to an old
        # checklist. Never report success for a chapter that would disappear.
        try:
            _, parsed = parse_document(rendered)
        except ValueError as error:
            raise RelayError(422, "合并后的章目无法识别，原文件未修改。") from error
        if [c.title for c in parsed] != [c.title for c in chapters]:
            raise RelayError(422, "章节标题与正文清单混淆，请采用「第几章」格式，原文件未修改。")
        with publish_outputs([path], expected=expected) as staged:
            Path(staged[str(path)]).write_text(rendered, encoding="utf-8")
        return path, False, len(chapters)

    async def handle_relay(self, request: web.Request) -> web.Response:
        """Only accept local JSON clients. Ordinary cross-origin forms cannot write."""
        if not _local_request(request):
            return _error(403, "仅允许本机访问。")
        if request.content_type != "application/json":
            return _error(415, "请使用 application/json 提交正文。")
        try:
            payload = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return _error(413, "提交超过 1 MiB，请仅发送当前章节文字。")
        except (ValueError, LookupError, RecursionError):
            return _error(400, "无法解析 JSON。")
        if not isinstance(payload, dict):
            return _error(400, "需要 JSON 对象。")

        try:
            result = await asyncio.get_running_loop().run_in_executor(None, self._receive, payload)
        except RelayError as error:
            return _error(error.status, str(error))
        except DataIncompleteError:
            return _error(422, "清洗后少于 200 个有效字符或检测到异常页面，未保存。")
        except ConcurrentBookChange:
            return _error(409, "另一个任务正在修改接力文件，请稍后重试。")
        except (ValueError, OverflowError):
            return _error(422, "无法确认章节格式，未保存。")
        except OSError:
            return _error(500, "接力文件读写失败，请检查输出目录和剩余空间。")
        return web.json_response(result)

    def create_app(self):
        app = web.Application(client_max_size=1024 * 1024)
        app.router.add_post("/api/relay", self.handle_relay)
        app.router.add_get("/api/ping", self.handle_ping)
        return app

    def start(self):
        print(f"NovelTracker 浏览器接力服务 http://{self.host}:{self.port}")
        print(f"接力文件目录 {self._root}")
        print("请在浏览器中核对要保存的单章正文。按 Ctrl+C 停止服务。")
        web.run_app(self.create_app(), host=self.host, port=self.port)


if __name__ == "__main__":
    RelayServer().start()
