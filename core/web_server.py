"""
Web Dashboard and Visual GUI for NovelTracker 2.0.
Provides an interactive, modern Web UI for novel search, universal extraction,
bookshelf management, real-time progress monitoring, and EPUB/TXT downloads.
"""

import asyncio
import os
from pathlib import Path
import urllib.parse
from datetime import datetime
from typing import Optional
from aiohttp import web

from core.tracker import BookAuthorConflict, NovelTracker
from core.json_store import InvalidRecordFile
from core.extraction_jobs import ExtractionQueue, result_status
from core.parser import SPECIAL_CHAPTERS
from core.catalog_quality import known_author, matches_book
from core.library_files import iter_library_files, is_library_file
from core.versioned_download import file_version
from sources.manager import SourceManager
from sources.matching import AmbiguousBook, progress_candidate
from core.notifier import NotificationConfigError, NotificationDeliveryError, Notifier
from core.universal_engine import UniversalNovelExtractor
from core.source_cache import SourceCache
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.official_probe import OfficialProgressProber


_DASHBOARD = Path(__file__).with_name("dashboard")


class WebApp:
    def __init__(self, host: str = "127.0.0.1", port: int = 5000, output_dir: Optional[str] = None):
        self.host = host
        self.port = port
        from core.paths import downloads_dir
        self.output_dir = output_dir or downloads_dir()
        self.tracker = NovelTracker()
        self.sources_manager = SourceManager()
        self.source_cache = SourceCache()
        self.catalog_extractor = HeuristicCatalogExtractor()
        self.official_prober = OfficialProgressProber()
        self.notifier = Notifier(lazy=True)
        os.makedirs(self.output_dir, exist_ok=True)
        self.queue = ExtractionQueue(
            lambda: UniversalNovelExtractor(output_dir=self.output_dir, concurrency=12), self.output_dir)


    async def handle_index(self, request: web.Request) -> web.Response:
        return web.FileResponse(_DASHBOARD / "index.html", headers={"Cache-Control": "no-cache"})

    async def handle_asset(self, request):
        name = request.match_info["asset"]
        if name not in {"app.js", "style.css"}:
            raise web.HTTPNotFound()
        return web.FileResponse(_DASHBOARD / name, headers={"Cache-Control": "no-cache"})

    async def handle_relay_script(self, request):
        script = _DASHBOARD / "novel_relay.user.js"
        if not script.is_file():
            script = _DASHBOARD.parents[1] / "scripts" / script.name
        if not script.is_file():
            raise web.HTTPNotFound(text="接力脚本未安装。")
        return web.FileResponse(script, headers={"Content-Type": "application/javascript; charset=utf-8"})

    async def handle_get_bookshelf(self, request: web.Request) -> web.Response:
        books = self.tracker.get_all()
        formatted_books = []
        for b in books:
            formatted_books.append({
                "name": b.get("book_name", ""),
                "author": b.get("author", "未知"),
                "official_chapter": b.get("official_chapter", ""),
                "official_source": b.get("official_source", ""),
                "official_url": b.get("official_url", ""),
                "official_time": b.get("official_time", ""),
                "crawlable_chapter": b.get("crawlable_chapter", b.get("last_known_chapter", "暂无数据")),
                "crawlable_source": b.get("crawlable_source", b.get("source_name", "全网聚合")),
                "last_known_chapter_title": b.get("last_known_chapter", "暂无数据"),
                "source_name": b.get("source_name", "全网聚合"),
                "gap_chapters": (b.get("gap_chapters", 0)
                                 if b.get("official_chapter_num", 0) >= b.get("crawlable_chapter_num", 0) > 0
                                 else None),
                "last_checked": b.get("last_checked_at", "尚未检查")
            })
        return web.json_response({"books": formatted_books})

    async def _available_chapter(self, name, author):
        cached = self.source_cache.get(name, author=author) or {}
        if cached.get("catalog_url"):
            try:
                meta, rows = await self.catalog_extractor.discover_catalog(cached["catalog_url"])
            except Exception:
                rows = []
            expected_author = author if known_author(author) else cached.get("author")
            numbered = [r for r in rows if r[3] > 0 and r[3] not in SPECIAL_CHAPTERS.values()]
            if numbered and matches_book(meta, name, expected_author):
                _, title, url, number = max(numbered, key=lambda r: r[3])
                return meta.get("author", "未知"), {
                    "crawlable_chapter": title, "crawlable_chapter_num": number,
                    "crawlable_source": cached.get("source_name", "全网聚合"),
                    "catalog_url": cached["catalog_url"], "url": url,
                }

        best, results = await self.sources_manager.search_novel(name)
        best = progress_candidate(name, author, best, results)
        if not best:
            return "未知", {}
        found = getattr(best, "author", "")
        return found or "未知", {
            "crawlable_chapter": best.latest_chapter_title,
            "crawlable_chapter_num": best.latest_chapter_num,
            "crawlable_source": best.source_name, "url": best.latest_chapter_url,
        }

    async def _book_progress(self, name, author=""):
        (found, progress), official = await asyncio.gather(
            self._available_chapter(name, author), self.official_prober.probe(name, author=author))
        expected = known_author(author) or known_author(found)
        official_author = known_author(official.get("official_author"))
        if (official.get("official_chapter") not in ("", None, "暂无官方数据")
                and (expected == official_author or (not expected and not progress))):
            progress.update(
                official_chapter=official["official_chapter"],
                official_chapter_num=official.get("official_num", 0.0),
                official_source=official.get("official_source", ""),
                official_url=official.get("official_url", ""),
                official_time=official.get("official_time", ""),
            )
            if official_author and not progress.get("crawlable_chapter"):
                found = official["official_author"]
        return found, progress

    async def handle_add_bookshelf(self, request: web.Request) -> web.Response:
        data = await self._json_object(request)
        name = self._book_name(data)
        author = data.get("author", "")
        if not isinstance(author, str) or len(author) > 100 or (author.strip() and not known_author(author)):
            raise web.HTTPBadRequest(text="请提供可核实的作者名（最多 100 个字符）。")
        previous = self.tracker.get_book(name) or {}
        current = known_author(previous.get("author"))
        if current and known_author(author) and current != known_author(author):
            raise BookAuthorConflict("书架中已有不同作者的同名书，原记录未修改。")
        author, progress = await self._book_progress(name, author.strip() or previous.get("author", ""))
        if not progress.get("crawlable_chapter") and not progress.get("official_chapter"):
            if current:
                raise BookAuthorConflict("未找到可核实书架作者的章节信息，原记录未修改。")
            return web.json_response(
                {"status": "error", "message": "未找到该书的章节信息，请核对书名和作者后重试。"}, status=422)
        self.tracker.add_book(
            book_name=name, author=author, latest_chapter_url=progress.pop("url", ""), **progress)
        return web.json_response({"status": "success"})

    async def handle_remove_bookshelf(self, request: web.Request) -> web.Response:
        name = self._book_name(await self._json_object(request))
        self.tracker.remove_book(name)
        return web.json_response({"status": "success"})

    async def handle_check_bookshelf(self, request: web.Request) -> web.Response:
        try:
            notifier = self.notifier.for_check()
        except NotificationConfigError as error:
            return web.json_response({"status": "error", "message": str(error)}, status=409)
        books = self.tracker.get_all()
        updates, unavailable = 0, []
        notification_failures = []
        for book in books:
            name = book["book_name"]
            try:
                _, progress = await self._book_progress(name, book.get("author"))
            except Exception:
                unavailable.append(name)
                continue
            if not progress:
                unavailable.append(name)
                continue
            url = progress.pop("url", "")
            is_new, old_title = self.tracker.check_and_update(
                book_name=name, expected_follow_id=book.get("follow_id", ""),
                new_chapter_url=url, **progress)
            if is_new:
                updates += 1
                # Desktop and webhook notifiers perform blocking I/O.
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None, notifier.notify_update, name, progress["crawlable_chapter"],
                        old_title, url, progress.get("crawlable_source"))
                except NotificationDeliveryError as error:
                    notification_failures.append({"name": name, "channels": error.failures})
        return web.json_response({"status": "success", "updates": updates, "unavailable": unavailable,
                                  "notification_failures": notification_failures})

    async def handle_list_files(self, request: web.Request) -> web.Response:
        file_list = []
        for path in iter_library_files(self.output_dir):
            try:
                stat = path.stat()
            except OSError:
                continue
            size = stat.st_size
            file_list.append({
                "name": path.name,
                "ext": path.suffix[1:].lower(),
                "size_bytes": size,
                "size_formatted": f"{size / 1024**2:.2f} MB" if size >= 1024**2 else f"{size / 1024:.1f} KB",
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "mtime_ns": stat.st_mtime_ns,
            })
        file_list.sort(key=lambda entry: (-entry["mtime_ns"], entry["name"]))
        return web.json_response({"files": file_list})

    async def handle_download_file(self, request: web.Request) -> web.Response:
        from core.versioned_download import snapshot_file, StaleDownload

        # aiohttp has decoded the parameter once; literal percent names stay literal.
        filename = request.match_info["filename"]
        if filename in (".", "..") or any(char in filename for char in ("/", "\\", "\x00")):
            return web.Response(status=404, text="File Not Found")
        root = os.path.realpath(self.output_dir)
        if not is_library_file(Path(root) / filename):
            raise web.HTTPNotFound()
        filepath = os.path.realpath(os.path.join(root, filename))
        try:
            inside = os.path.commonpath([root, filepath]) == root
        except ValueError:
            inside = False
        if not inside:
            return web.Response(status=404, text="File Not Found")
        version = request.match_info.get("version")
        if version is None:
            return web.FileResponse(filepath, chunk_size=512 * 1024)
        try:
            snapshot = await asyncio.get_running_loop().run_in_executor(None, snapshot_file, filepath, version)
        except (FileNotFoundError, IsADirectoryError):
            return web.Response(status=404, text="File Not Found")
        except StaleDownload:
            try:
                latest_version = file_version(os.stat(filepath))
            except FileNotFoundError:
                return web.Response(status=404, text="File Not Found")
            latest = f"/api/download/version/{latest_version}/{urllib.parse.quote(filename, safe='')}"
            return web.Response(status=410, text="书籍已更新，请刷新外部书库或更新目录。", headers={
                "Cache-Control": "no-store", "X-NovelTracker-Latest-URL": latest,
            })
        return web.FileResponse(snapshot, chunk_size=512 * 1024, headers={"Cache-Control": "no-cache"})

    @staticmethod
    async def _json_object(request):
        try:
            value = await request.json()
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="请求内容不是有效 JSON。")
        if not isinstance(value, dict):
            raise web.HTTPBadRequest(text="请求内容必须是对象。")
        return value

    @staticmethod
    def _book_name(data):
        value = data.get("name")
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise web.HTTPBadRequest(text="请输入有效书名（最多 200 个字符）。")
        return value.strip()

    async def _extract_arguments(self, request):
        data = await self._json_object(request)
        target = data.get("target", "")
        author = data.get("author", "")
        if not isinstance(author, str) or len(author) > 100:
            raise web.HTTPBadRequest(text="作者应为不超过 100 字的文本。")
        refresh = data.get("refresh_chapters", False)
        if type(refresh) is not bool:
            raise web.HTTPBadRequest(text="重新获取正文应为布尔值。")
        formats = data.get("formats", ["epub", "txt"])
        start = data.get("start", 1)
        limit = data.get("limit")
        if not isinstance(target, str) or not target.strip() or len(target) > 2048:
            raise web.HTTPBadRequest(text="请输入书名或有效小说网址。")
        if not isinstance(formats, list) or not formats or any(fmt not in ("txt", "epub", "json") for fmt in formats):
            raise web.HTTPBadRequest(text="请至少选择一种有效导出格式。")
        if type(start) is not int or start < 1 or (limit is not None and (type(limit) is not int or limit < 1)):
            raise web.HTTPBadRequest(text="起始章节和章节数量必须是正整数。")
        return {
            "input_target": target.strip(), "author": author.strip(), "refresh_chapters": refresh,
            "formats": sorted(set(formats)), "start_chapter": start,
            "limit_chapters": limit, "custom_output_dir": self.output_dir,
        }

    def _job(self, request):
        job = self.queue.jobs.get(request.match_info["id"])
        if job is None:
            raise web.HTTPNotFound(text="任务记录已过期或服务已重启。")
        return job

    async def handle_jobs(self, request):
        return web.json_response(
            {"jobs": [job.snapshot() for job in reversed(list(self.queue.jobs.values()))]},
            headers={"Cache-Control": "no-store"})

    async def handle_job(self, request):
        return web.json_response(self._job(request).snapshot(True), headers={"Cache-Control": "no-store"})

    async def handle_submit(self, request):
        if "id" in request.match_info:
            arguments = self._job(request).arguments
        else:
            arguments = await self._extract_arguments(request)
        try:
            job = self.queue.submit(arguments)
        except RuntimeError as error:
            return web.json_response({"status": "error", "message": str(error)}, status=429)
        return web.json_response(job.snapshot(), status=202)

    async def handle_cancel(self, request):
        job = self._job(request)
        await self.queue.cancel(job)
        return web.json_response(job.snapshot())

    async def handle_extract_stream(self, request: web.Request) -> web.StreamResponse:
        arguments = await self._extract_arguments(request)
        formats = arguments["formats"]
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no"
            }
        )
        await resp.prepare(request)

        connected = True
        async def stream_print(msg: str):
            nonlocal connected
            if connected:
                try:
                    message = msg.replace(str(Path(self.output_dir).resolve()) + os.sep, "")
                    await resp.write(f"{message}\n".encode("utf-8"))
                except (ConnectionResetError, RuntimeError):
                    connected = False

        await stream_print(f"导出格式 {', '.join(formats).upper()}")

        try:
            extractor = UniversalNovelExtractor(output_dir=self.output_dir, concurrency=12)
            results = await extractor.extract(**arguments, log_callback=stream_print)
            status = result_status(results)
            if status == "failed":
                await stream_print("\n❌ 提取失败：未生成有效文件，请核对书名或尝试目录页网址。")
            elif status == "partial":
                await stream_print("\n⚠️ 部分完成：请查看上方的中断或缺章提示。")
            else:
                await stream_print("\n✅ 提取完成，文件已保存。")
        except Exception as e:
            await stream_print(f"\n❌ 提取失败: {e}")

        if connected:
            try:
                await resp.write_eof()
            except ConnectionResetError:
                pass
        return resp

    async def handle_opds(self, request: web.Request) -> web.Response:
        from core.legado_bridge import LegadoBridge
        bridge = LegadoBridge(downloads_dir=self.output_dir)
        host_url = f"{request.scheme}://{request.host}"
        feed_xml = await asyncio.get_running_loop().run_in_executor(None, bridge.generate_opds_feed, host_url)
        return web.Response(text=feed_xml, content_type="application/atom+xml", charset="utf-8")

    async def handle_legado_sources(self, request: web.Request) -> web.Response:
        from core.legado_bridge import LegadoBridge
        bridge = LegadoBridge()
        sources = bridge.generate_legado_book_sources()
        return web.json_response(sources)

    async def handle_legado_apk(self, request: web.Request) -> web.Response:
        base_dir = os.path.dirname(os.path.dirname(__file__))
        fixed = request.path == "/legado-fixed.apk"
        apk_path = os.path.join(base_dir, "client", "legado-epubfix-arm64.apk" if fixed else "legado-3.26-arm64.apk")
        if os.path.exists(apk_path):
            return web.FileResponse(apk_path, chunk_size=512 * 1024)
        if fixed:
            return web.Response(status=404, text="修复版 APK 未安装，请从配套客户端 Release 下载到 client/legado-epubfix-arm64.apk。")
        upstream_url = "https://github.com/huajideshutiao/legado/releases/download/3.26.100113/legado-3.26.100113-huaji-arm64-v8a-release.apk"
        raise web.HTTPFound(upstream_url)

    async def handle_legado_info(self, request: web.Request) -> web.Response:
        from core.legado_bridge import get_local_ip
        requested_host = urllib.parse.urlsplit("//" + request.host).hostname
        if requested_host in ("localhost", "127.0.0.1", "::1"):
            lan_ip = get_local_ip()
            host_url = f"http://{lan_ip}:{self.port}"
        else:
            lan_ip = requested_host
            host_url = f"{request.scheme}://{request.host}"
        base_dir = os.path.dirname(os.path.dirname(__file__))
        apk_path = os.path.join(base_dir, "client", "legado-3.26-arm64.apk")
        return web.json_response({
            "service": "novel-tracker",
            "lan_ip": lan_ip,
            "port": self.port,
            "lan_enabled": self.host not in ("127.0.0.1", "localhost", "::1"),
            "fixed_apk_exists": os.path.isfile(os.path.join(base_dir, "client", "legado-epubfix-arm64.apk")),
            "webdav_url": f"{host_url}/webdav",
            "opds_url": f"{host_url}/opds",
            "sources_url": f"{host_url}/api/legado/sources.json",
            "apk_url": f"{host_url}/legado.apk",
            "apk_exists": os.path.exists(apk_path)
        })

    async def handle_webdav(self, request: web.Request) -> web.Response:
        """Handle WebDAV protocol (PROPFIND, OPTIONS) for Legado 远程书籍."""
        from xml.sax.saxutils import escape
        from datetime import timezone
        method = request.method.upper()
        if method == "OPTIONS":
            return web.Response(
                status=200,
                headers={
                    "DAV": "1, 2",
                    "Allow": "OPTIONS, GET, HEAD, PROPFIND",
                    "MS-Author-Via": "DAV"
                }
            )

        if method == "PROPFIND":
            req_path = request.path
            responses = []

            # Collection root
            responses.append(f"""  <D:response>
    <D:href>{req_path}</D:href>
    <D:propstat>
      <D:prop>
        <D:resourcetype><D:collection/></D:resourcetype>
        <D:displayname>NovelTracker</D:displayname>
      </D:prop>
      <D:status>HTTP/1.1 200 OK</D:status>
    </D:propstat>
  </D:response>""")

            if request.headers.get("Depth") != "0":
                for path in sorted(iter_library_files(self.output_dir)):
                    fname = path.name
                    if path.suffix.lower() in (".epub", ".txt"):
                        try:
                            stat = path.stat()
                        except OSError:
                            continue
                        size = stat.st_size
                        mtime = datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
                        is_epub = fname.lower().endswith(".epub")
                        ctype = "application/epub+zip" if is_epub else "text/plain"
                        quoted_name = urllib.parse.quote(fname)

                        responses.append(f"""  <D:response>
    <D:href>/api/download/version/{file_version(stat)}/{quoted_name}</D:href>
    <D:propstat>
      <D:prop>
        <D:displayname>{escape(fname)}</D:displayname>
        <D:getcontentlength>{size}</D:getcontentlength>
        <D:getlastmodified>{mtime}</D:getlastmodified>
        <D:resourcetype/>
        <D:getcontenttype>{ctype}</D:getcontenttype>
      </D:prop>
      <D:status>HTTP/1.1 200 OK</D:status>
    </D:propstat>
  </D:response>""")

            xml_content = f"""<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
{chr(10).join(responses)}
</D:multistatus>"""
            return web.Response(
                status=207,
                text=xml_content,
                content_type="application/xml",
                charset="utf-8",
                headers={"DAV": "1, 2"}
            )

        return web.Response(status=405, text="Method Not Allowed")

    def create_app(self):
        """Use the same routes and error handling for tests and the running server."""
        @web.middleware
        async def record_errors(request, handler):
            try:
                return await handler(request)
            except (InvalidRecordFile, BookAuthorConflict, AmbiguousBook) as error:
                return web.json_response({"status": "error", "message": str(error)}, status=409)

        app = web.Application(middlewares=[record_errors])
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/assets/{asset}", self.handle_asset)
        app.router.add_get("/scripts/novel_relay.user.js", self.handle_relay_script)
        app.router.add_get("/api/bookshelf", self.handle_get_bookshelf)
        app.router.add_post("/api/bookshelf/add", self.handle_add_bookshelf)
        app.router.add_post("/api/bookshelf/remove", self.handle_remove_bookshelf)
        app.router.add_post("/api/bookshelf/check", self.handle_check_bookshelf)
        app.router.add_get("/api/files", self.handle_list_files)
        app.router.add_get("/api/download/{filename}", self.handle_download_file)
        app.router.add_get("/api/download/version/{version}/{filename}", self.handle_download_file)
        app.router.add_post("/api/extract", self.handle_extract_stream)
        app.router.add_get("/api/jobs", self.handle_jobs)
        app.router.add_post("/api/jobs", self.handle_submit)
        app.router.add_get("/api/jobs/{id}", self.handle_job)
        app.router.add_post("/api/jobs/{id}/cancel", self.handle_cancel)
        app.router.add_post("/api/jobs/{id}/retry", self.handle_submit)

        async def shutdown(_):
            await self.queue.close()

        app.on_shutdown.append(shutdown)

        # Legado (阅读 3.0) Integration Endpoints (OPDS + WebDAV)
        app.router.add_get("/opds", self.handle_opds)
        app.router.add_get("/api/legado/sources.json", self.handle_legado_sources)
        app.router.add_get("/api/legado/info", self.handle_legado_info)
        app.router.add_get("/legado.apk", self.handle_legado_apk)
        app.router.add_get("/legado-fixed.apk", self.handle_legado_apk)

        # WebDAV Support for Legado 3.0 "远程书籍"
        for p in ["/", "/opds", "/webdav", "/webdav/", "/downloads", "/downloads/"]:
            app.router.add_route("PROPFIND", p, self.handle_webdav)
            app.router.add_route("OPTIONS", p, self.handle_webdav)
        app.router.add_get("/webdav", self.handle_webdav)
        app.router.add_get("/webdav/", self.handle_webdav)
        app.router.add_get("/downloads/{filename}", self.handle_download_file)

        return app

    def start(self, auto_open: bool = True):
        app = self.create_app()

        def listening(message):
            local_url = f"http://127.0.0.1:{self.port}"
            from core.legado_bridge import get_local_ip
            lan_ip = get_local_ip()

            print("=" * 65)
            print("[+] NovelTracker 2.0 Web Dashboard started")
            print(f"[*] Local access: {local_url}")
            print(f"[*] Storage path: {os.path.abspath(self.output_dir)}")
            print("-" * 65)
            if self.host in ("127.0.0.1", "localhost", "::1"):
                print("[*] 当前仅限本机访问。手机接入请在可信局域网运行 legado。")
            else:
                print(f"[*] OPDS: http://{lan_ip}:{self.port}/opds")
                print(f"[*] WebDAV: http://{lan_ip}:{self.port}/webdav")
            print("Press Ctrl+C to stop.")
            print("=" * 65 + "\n")

            if auto_open:
                import webbrowser
                try:
                    webbrowser.open(local_url)
                except Exception:
                    pass

        try:
            web.run_app(app, host=self.host, port=self.port, print=listening)
        except OSError as error:
            print(f"❌ 无法监听 {self.host}:{self.port}，请检查端口是否被占用或更换端口。详情：{error}")
            raise SystemExit(1)



if __name__ == "__main__":
    app = WebApp()
    app.start()
