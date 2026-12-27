"""
Command Line Interface for Novel Latest Chapter Aggregator, Tracker, and Universal Extractor.
"""

import argparse
import asyncio
import os
import sys
import time
from datetime import datetime
from typing import Optional, List, Dict, Tuple

if sys.platform.startswith("win") and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

from sources import SourceManager
from sources.matching import AmbiguousBook, progress_candidate
from core.tracker import NovelTracker
from core.notifier import NotificationDeliveryError, Notifier
from core.downloader import NovelDownloader
from core.extraction_jobs import result_status
from core.universal_engine import UniversalNovelExtractor
from core.paths import downloads_dir
from core.catalog_quality import known_author
from core.service_process import find_pid_by_port, stop_service


def print_banner():
    banner = """
╔═════════════════════════════════════════════════════════════════╗
║            📚 全网小说最新章节聚合、监控与通用提取系统           ║
║            Universal Novel Tracker & Content Extractor          ║
╚═════════════════════════════════════════════════════════════════╝
    """
    print(banner)


async def cmd_search(novel_name: str):
    """Search for a novel across all sources and display results."""
    print(f"\n🔍 正在全网并发检索小说：《{novel_name}》...")
    start_time = time.time()
    
    manager = SourceManager()
    best_result, all_results = await manager.search_novel(novel_name)
    elapsed = time.time() - start_time
    
    if not all_results:
        print(f"\n❌ 未能找到《{novel_name}》的最新章节信息，请核对书名或稍后重试。")
        raise SystemExit(2)

    print(f"✅ 检索完成 (耗时 {elapsed:.2f} 秒，共获取 {len(all_results)} 条来源数据)\n")
    try:
        best_result = progress_candidate(novel_name, "", best_result, all_results) or best_result
    except AmbiguousBook:
        print("检索到不同作者的同名书，关注时请使用 --author 指定作者。")
        for row in all_results:
            print(f"  {row.author} · {row.latest_chapter_title} · {row.source_name}")
        return
    
    print("┌" + "─" * 68 + "┐")
    print(f"│ 🏆 【全网最新章节推荐】")
    print(f"│ 📖 小说名称: 《{best_result.book_name}》 (作者: {best_result.author})")
    print(f"│ 🆕 最新章节: {best_result.latest_chapter_title}")
    print(f"│ 🌐 数据来源: {best_result.source_name}")
    print(f"│ ⏱️ 更新时间: {best_result.update_time}")
    if best_result.latest_chapter_url:
        print(f"│ 🔗 快速链接: {best_result.latest_chapter_url}")
    print("└" + "─" * 68 + "┘\n")

    if len(all_results) > 1:
        print("📑 各源站最新抓取详情对比：")
        print(f"{'序号':<4} {'数据源':<14} {'最新章节':<32} {'更新时间':<12}")
        print("-" * 68)
        for idx, res in enumerate(all_results, 1):
            title_display = res.latest_chapter_title
            if len(title_display) > 28:
                title_display = title_display[:27] + "…"
            print(f"[{idx:<2}] {res.source_name:<14} {title_display:<32} {res.update_time:<12}")
        print("-" * 68 + "\n")


async def cmd_follow(novel_name: str, author: str = ""):
    """Search for novel and add it to watchlist."""
    if author and not known_author(author):
        raise ValueError("请提供可核实的作者名。")
    print(f"\n➕ 正在检索并关注小说：《{novel_name}》...")
    manager = SourceManager()
    best, all_res = await manager.search_novel(novel_name)
    tracker = NovelTracker()
    previous = tracker.get_book(novel_name) or {}
    try:
        best = progress_candidate(novel_name, author or previous.get("author"), best, all_res)
    except AmbiguousBook as error:
        raise ValueError(f"{error} 可使用 --author 作者名。") from error
    if best:
        tracker.add_book(
            book_name=novel_name,
            author=best.author,
            latest_chapter=best.latest_chapter_title,
            latest_chapter_num=best.latest_chapter_num,
            latest_chapter_url=best.latest_chapter_url,
            source_name=best.source_name
        )
        print(f"🎉 关注成功！已将《{novel_name}》加入追更书架。")
        print(f"   当前记录章节: {best.latest_chapter_title} (来源: {best.source_name})")
    else:
        tracker.add_book(book_name=novel_name, author=author)
        print(f"⚠️ 暂未搜索到即时章节，已将《{novel_name}》加入书架，后续将自动监控。")


def cmd_unfollow(novel_name: str):
    """Remove novel from watchlist."""
    tracker = NovelTracker()
    displayed = novel_name if novel_name.startswith("《") and novel_name.endswith("》") else f"《{novel_name}》"
    if tracker.remove_book(novel_name, allow_brackets=True):
        print(f"\n🗑️ 已将{displayed}从追更书架移除。")
    else:
        print(f"\n❌ 书架中未找到{displayed}。")
        raise SystemExit(2)


def cmd_list():
    """List all followed novels."""
    tracker = NovelTracker()
    books = tracker.get_all()
    
    print("\n📚 【追更书架列表】")
    if not books:
        print("  (书架空空如也，可以使用 `python cli.py follow <书名>` 添加小说)\n")
        return

    print("=" * 72)
    print(f"{'书名':<16} {'作者':<10} {'已知最新章节':<30} {'上次检查':<14}")
    print("-" * 72)
    for b in books:
        bname = f"《{b.get('book_name', '')}》"
        author = b.get('author', '未知')
        chapter = b.get('last_known_chapter', '暂无')
        if len(chapter) > 26:
            chapter = chapter[:25] + "…"
        checked = b.get('last_checked_at', '')
        if checked:
            checked = checked.split(" ")[-1]
        print(f"{bname:<16} {author:<10} {chapter:<30} {checked:<14}")
    print("=" * 72 + "\n")


async def cmd_check(auto_update=False, library_dir=None):
    """Check a shelf snapshot. A failed book should never stop the next one."""
    tracker = NovelTracker()
    notifier = Notifier()
    books = tracker.get_all()
    if not books:
        print("\n书架中暂无追更小说，请先使用 `python cli.py follow <书名>` 添加。\n")
        return 0

    print(f"\n⚡ 开始检查书架更新 (共 {len(books)} 本小说)...")
    manager = SourceManager()
    updates = None
    if auto_update:
        from core.auto_update import AutoUpdates
        updates = AutoUpdates(tracker, books, library_dir)
        print(f"已启用自动续更，书库目录为 {updates.directory}")

    update_count = failed = skipped = written = current = delivery_failures = 0
    for book in books:
        name = book["book_name"]
        print(f"🔎 正在检查: 《{name}》...")
        try:
            result = await updates.sync(book) if updates else None
            incomplete = False
            if result is not None:
                progress, status = result
                incomplete = status == "incomplete"
                written += status == "updated"
                current += status == "current"
            else:
                if updates:
                    print("  未找到专用 TXT 或 EPUB，本轮仅检查更新。")
                    skipped += 1
                best, results = await manager.search_novel(name)
                best = progress_candidate(name, book.get("author"), best, results)
                if not best:
                    raise ValueError("未找到书名、作者和章号可核实的搜索结果。")
                progress = dict(new_chapter_title=best.latest_chapter_title,
                                new_chapter_num=best.latest_chapter_num,
                                new_chapter_url=best.latest_chapter_url,
                                source_name=best.source_name)
            is_new, old_title = tracker.check_and_update(
                book_name=name, expected_follow_id=book.get("follow_id", ""), **progress)
            if is_new:
                update_count += 1
                try:
                    notifier.notify_update(
                        book_name=name, new_chapter=progress["new_chapter_title"],
                        old_chapter=old_title, chapter_url=progress["new_chapter_url"],
                        source_name=progress["source_name"])
                except NotificationDeliveryError as error:
                    delivery_failures += 1
                    print(f"  ⚠️ 《{name}》进度已保存，通知未送达。失败渠道为 {error}，不会自动重发。")
            else:
                print(f"  目录最新章节为 {progress['new_chapter_title']}")
            failed += incomplete
        except Exception as error:
            print(f"  ⚠️ 《{name}》检查未完成：{error}")
            failed += 1

    print(f"\n🏁 检查完成！共发现 {update_count} 本小说有更新，{failed} 本未完成。")
    if delivery_failures:
        print(f"另有 {delivery_failures} 本的通知未能全部送达，请核对通知配置。")
    if updates:
        print(f"本地续更完成 {written} 本，已是最新 {current} 本，仅检查 {skipped} 本。")
    return 2 if failed or delivery_failures else 0


async def cmd_download(novel_name: str, url: Optional[str], start: int, limit: Optional[int], output: str, concurrency: int):
    """Download novel chapters."""
    if not url:
        results = await UniversalNovelExtractor(output_dir=output, concurrency=concurrency).extract(
            novel_name, formats=["txt"], start_chapter=start, limit_chapters=limit)
        if result_status(results) != "completed":
            raise SystemExit(2)
        return
    downloader = NovelDownloader(output_dir=output, concurrency=concurrency)
    path = await downloader.download_novel(
        novel_name=novel_name,
        catalog_url=url,
        start_chapter=start,
        limit_chapters=limit
    )
    if not path or result_status({"txt": path}) != "completed":
        raise SystemExit(2)


async def cmd_extract(target: str, formats: str, start: int, limit: Optional[int], output: str,
                      concurrency: int, author: str = "", refresh_chapters: bool = False):
    """Extract novel from arbitrary URL or book title into TXT/EPUB/JSON."""
    format_list = [f.strip().lower() for f in formats.split(",") if f.strip()]
    extractor = UniversalNovelExtractor(output_dir=output, concurrency=concurrency)
    results = await extractor.extract(
        input_target=target,
        author=author,
        formats=format_list,
        start_chapter=start,
        limit_chapters=limit,
        custom_output_dir=output,
        refresh_chapters=refresh_chapters,
    )
    if result_status(results) != "completed":
        raise SystemExit(2)


async def cmd_update_file(file_path: str, source: Optional[str], concurrency: int):
    """Incrementally update a local novel file."""
    from core.incremental_updater import IncrementalNovelUpdater
    updater = IncrementalNovelUpdater(concurrency=concurrency)
    if not await updater.update_book(file_path, custom_source_url=source):
        raise SystemExit(2)


async def cmd_audit(file_path: str, fix: bool, source: Optional[str], threshold: int):
    """Audit local novel file for quality defects and optionally auto-repair."""
    from core.book_health_auditor import NovelHealthAuditor
    auditor = NovelHealthAuditor(min_char_threshold=threshold)
    if fix:
        report = await auditor.repair_file(file_path, source_url=source)
        if report["remaining"]:
            raise SystemExit(2)
    else:
        defects, bname, author, _ = auditor.audit_file(file_path)
        print(f"📖 书名: 《{bname}》 (作者: {author})")
        if defects:
            print(f"⚠️ 发现 {len(defects)} 处缺陷章节:")
            for d in defects:
                print(f"  - [{d['type']}] 第 {d['chapter_num']} 章 ({d['title']}): {d['reason']}")
            print(f"\n💡 提示：运行 `python cli.py audit \"{file_path}\" --fix` 即可一键自动修复！")
        else:
            print("✅ 已识别的章节未发现断号或明显正文异常。")


async def cmd_monitor(interval_minutes: int, auto_update=False, library_dir=None):
    """Run continuous monitoring loop."""
    print(f"\n🔄 进入自动后台监控模式，每 {interval_minutes} 分钟检查一次更新...")
    print("按 Ctrl+C 可随时退出监控。\n")
    
    while True:
        try:
            print(f"\n⏰ [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 触发定时更新检测...")
            if await cmd_check(auto_update=auto_update, library_dir=library_dir):
                print("部分书籍未完成，下轮继续重试。")
            print(f"💤 休眠等待下次检查 ({interval_minutes} 分钟后)...")
            await asyncio.sleep(interval_minutes * 60)
        except (KeyboardInterrupt, asyncio.CancelledError):
            print("\n👋 已退出监控模式。")
            break
        except Exception as e:
            print(f"⚠️ 监控循环异常: {e}，将在 1 分钟后重试...")
            await asyncio.sleep(60)


def cmd_legado(export_sources: Optional[str] = None, port: int = 5000, info_only: bool = False, stop: bool = False, restart: bool = False):
    """Display Legado integration guide and optionally export book sources or manage server."""
    import json
    import urllib.request
    from core.legado_bridge import LegadoBridge, get_local_ip

    if export_sources is not None:
        target_path = export_sources if export_sources.strip() else "legado_sources.json"
        count = LegadoBridge().export_sources(target_path)
        print(f"已导出 {count} 条书源到 {os.path.abspath(os.path.expanduser(target_path))}")
        return

    if stop or restart:
        try:
            stop_service(port)
        except RuntimeError as error:
            print(f"❌ {error}")
            raise SystemExit(1)
        if stop:
            return

    lan_ip = get_local_ip()

    opds_url = f"http://{lan_ip}:{port}/opds"
    sources_url = f"http://{lan_ip}:{port}/api/legado/sources.json"
    apk_url = f"http://{lan_ip}:{port}/legado.apk"
    base_dir = os.path.dirname(os.path.abspath(__file__))
    local_apk = os.path.join(base_dir, "client", "legado-3.26-arm64.apk")

    print("\n" + "=" * 65)
    print("【阅读 3.0 (Legado) 深度联动控制台】")
    print("=" * 65)
    print(f"[*] 探测到物理局域网 IP: {lan_ip}")
    print(f"[*] 服务监听端口       : {port}")
    print("-" * 65)
    print("1. [OPDS 无线书库] (手机连入同一 Wi-Fi 即可无线下载已爬小说)")
    print(f"   URL: {opds_url}")
    print("   操作: 打开阅读 App -> 书架右上角菜单 -> 添加外部书库 -> 输入上述 URL")
    print("-" * 65)
    print("2. [精选优质书源] (飘天文学 / 速读谷等多页抓取源)")
    print(f"   URL: {sources_url}")
    print("   操作: 打开阅读 App -> 我的 -> 书源管理 -> 右上角菜单 -> 网络导入")
    print("-" * 65)
    print("3. [Legado 3.26 arm64 安装包]")
    print(f"   手机下载: {apk_url}")
    if os.path.exists(local_apk):
        size_mb = os.path.getsize(local_apk) / (1024 * 1024)
        print(f"   本地文件: {local_apk} ({size_mb:.2f} MB)")
    else:
        print("   本地文件: 尚未就绪 (访问链接将重定向至第三方 GitHub Release)")
    print("=" * 65)

    if info_only:
        return

    # Check if web server is already running on this port
    is_running = False
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/legado/info")
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            if resp.status == 200:
                info = json.load(resp)
                is_running = info.get("service") == "novel-tracker"
                if is_running and info.get("lan_enabled") is False:
                    print("当前端口仅允许本机访问。请停止原服务，或用 legado --port 指定其他端口。")
                    raise SystemExit(1)
    except Exception:
        pass

    if is_running and not restart:
        pid = find_pid_by_port(port)
        pid_str = f" (PID: {pid})" if pid else ""
        print(f"\n[OK] Web 服务正在后台常驻运行中{pid_str} (端口: {port})")
        print("手机保持连接相同 Wi-Fi 即可直接访问上方所有链接。")
        print("提示: 若需在前台实时查看连接日志，可执行: python cli.py legado --restart")
        print("      若需停止后台常驻服务，可执行    : python cli.py legado --stop\n")
    else:
        if find_pid_by_port(port) is not None:
            print(f"❌ 端口 {port} 已被占用，请使用 --port 更换端口。")
            raise SystemExit(1)
        print(f"\n[*] 正在启动 Web 服务 (0.0.0.0:{port}) 并保持前台监听...")
        print(">>> 手机请打开浏览器或阅读 App 访问上述地址。按 Ctrl+C 可停止服务。<<<\n")
        from core.web_server import WebApp
        app = WebApp(host="0.0.0.0", port=port)
        app.start(auto_open=False)


def positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("请输入正整数。")
    if number < 1:
        raise argparse.ArgumentTypeError("数值必须大于零。")
    return number


def port_number(value):
    number = positive_int(value)
    if number > 65535:
        raise argparse.ArgumentTypeError("端口必须在 1 到 65535 之间。")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="全网小说最新章节聚合、监控与通用提取系统",
        formatter_class=argparse.RawTextHelpFormatter
    )
    subparsers = parser.add_subparsers(dest="command", help="支持的子命令")

    # search
    p_search = subparsers.add_parser("search", help="全网即时检索小说最新章节")
    p_search.add_argument("name", type=str, help="小说名称")

    # follow
    p_follow = subparsers.add_parser("follow", help="将小说添加到追更书架")
    p_follow.add_argument("name", type=str, help="小说名称")
    p_follow.add_argument("--author", default="", help="指定作者，防止同名书混淆")

    # unfollow
    p_unfollow = subparsers.add_parser("unfollow", help="从追更书架移除小说")
    p_unfollow.add_argument("name", type=str, help="小说名称")

    # list
    subparsers.add_parser("list", help="查看追更书架中的所有小说")

    # check
    p_check = subparsers.add_parser("check", allow_abbrev=False, help="立即检查书架所有小说的更新状态")

    # download
    p_download = subparsers.add_parser("download", help="下载小说章节到本地 TXT 文件")
    p_download.add_argument("name", type=str, help="小说名称")
    p_download.add_argument("-u", "--url", type=str, default=None, help="指定的目录/书籍页面 URL（可选）")
    p_download.add_argument("--start", type=positive_int, default=1, help="起始章节序号，默认 1")
    p_download.add_argument("--limit", type=positive_int, default=None, help="最多下载章节数（可选）")
    p_download.add_argument("-o", "--output", type=str, default=downloads_dir(), help="输出文件夹，默认固定数据目录下的 downloads")
    p_download.add_argument("-c", "--concurrency", type=positive_int, default=8, help="并发下载数，默认 8")

    # extract (Universal Extractor)
    p_extract = subparsers.add_parser("extract", help="通用小说提取器：输入任意小说 URL（详情/目录/单章）或书名，一键导出 TXT/EPUB/JSON")
    p_extract.add_argument("target", type=str, help="任意小说相关 URL（详情页/目录页/单章阅读页）或小说名称")
    p_extract.add_argument("--refresh-chapters", action="store_true", help="忽略章节缓存，重新获取所选范围的正文")
    p_extract.add_argument("--author", default="", help="仅使用可核实该作者的目录，适用于同名作品")
    p_extract.add_argument("-f", "--format", type=str, default="txt,epub", help="导出格式，逗号分隔，如 txt,epub,json 或 all，默认 txt,epub")
    p_extract.add_argument("--start", type=positive_int, default=1, help="起始章节序号，默认 1")
    p_extract.add_argument("--limit", type=positive_int, default=None, help="最多提取章节数（可选）")
    p_extract.add_argument("-o", "--output", type=str, default=downloads_dir(), help="输出文件夹，默认使用固定数据目录下的 downloads")
    p_extract.add_argument("-c", "--concurrency", type=positive_int, default=12, help="并发下载数，默认 12")

    # update-file (Incremental File Updater)
    p_update = subparsers.add_parser("update-file", aliases=["update"], help="本地小说文件智能增量续更：分析本地已有章节，仅抓取新章节追加并编译 EPUB")
    p_update.add_argument("file", type=str, help="本地小说文件路径（.txt 或 .epub）")
    p_update.add_argument("-s", "--source", type=str, default=None, help="指定的书源目录 URL（可选）")
    p_update.add_argument("-c", "--concurrency", type=positive_int, default=15, help="并发抓取数，默认 15")

    # audit (Book Health Auditor)
    p_audit = subparsers.add_parser("audit", aliases=["check-file"], help="本地小说文件健康体检与自愈：扫描空章、断号、词典污染与 VIP 卡片并可一键自动修复")
    p_audit.add_argument("file", type=str, help="本地小说文件路径（.txt 或 .epub）")
    p_audit.add_argument("--fix", action="store_true", help="自动联网抓取优质镜像进行原地自愈修复")
    p_audit.add_argument("-s", "--source", type=str, default=None, help="指定的书源目录 URL（可选）")
    p_audit.add_argument("-t", "--threshold", type=positive_int, default=350, help="章节字数过短下限阈值，默认 350")

    # relay (Browser Relay Server)
    p_relay = subparsers.add_parser("relay", help="启动本地浏览器接力服务，接收浏览器中手动确认的章节正文")
    p_relay.add_argument("--port", type=port_number, default=8765, help="监听端口，默认 8765")
    p_relay.add_argument("-o", "--output", type=str, default=downloads_dir(), help="输出文件夹，默认固定数据目录下的 downloads")

    # web (Web Dashboard GUI)
    p_web = subparsers.add_parser("web", help="启动可视化 Web 控制台界面（一键提取、书架管理与文件下载）")
    p_web.add_argument("--host", type=str, default="127.0.0.1", help="默认只监听本机。可信局域网共享可指定 0.0.0.0")
    p_web.add_argument("--port", type=port_number, default=5000, help="Web 监听端口，默认 5000")
    p_web.add_argument("--no-open", action="store_true", help="不自动打开默认浏览器")

    # monitor
    p_monitor = subparsers.add_parser("monitor", allow_abbrev=False, help="启动持续监控模式")
    p_monitor.add_argument("-i", "--interval", type=positive_int, default=15, help="检查间隔（分钟），默认 15 分钟")

    # legado (Legado 3.0 Integration)
    p_legado = subparsers.add_parser("legado", aliases=["reader"], help="阅读 3.0 (Legado) 深度联动：展示 OPDS 无线书库、网络书源与 APK 下载地址")
    p_legado.add_argument("-s", "--export-sources", nargs="?", const="legado_sources.json", default=None, help="导出 Legado 3.0 兼容书源 JSON 文件")
    p_legado.add_argument("--port", type=port_number, default=5000, help="Web 服务端口，默认 5000")
    p_legado.add_argument("--info", action="store_true", help="仅显示链接信息，不自动驻留启动 Web 服务")
    service_action = p_legado.add_mutually_exclusive_group()
    service_action.add_argument("--stop", action="store_true", help="停止当前运行中的后台服务进程")
    service_action.add_argument("--restart", action="store_true", help="重启服务并在前台窗口保持运行与输出日志")

    for command in (p_check, p_monitor):
        command.add_argument("--auto-update", action="store_true",
                             help="续更书库内已有的《书名》.txt / .epub，默认仅提醒")
        command.add_argument("--library-dir", metavar="DIR",
                             help="配合 --auto-update 选择已有专用书库，默认使用 downloads")

    args = parser.parse_args(argv)
    if (args.command in ("legado", "reader") and (args.stop or args.restart)
            and (args.info or args.export_sources is not None)):
        parser.error("停止或重启不能与仅查看、导出书源同时使用")
    if args.command in ("check", "monitor") and args.library_dir is not None:
        if not args.auto_update:
            parser.error("--library-dir 需要同时指定 --auto-update")
        args.library_dir = os.path.expanduser(args.library_dir)
        if not os.path.isdir(args.library_dir):
            parser.error("--library-dir 必须是已有目录")

    if not args.command:
        print_banner()
        parser.print_help()
        return

    try:
        if args.command == "search":
            asyncio.run(cmd_search(args.name))
        elif args.command == "follow":
            asyncio.run(cmd_follow(args.name, args.author))
        elif args.command == "unfollow":
            cmd_unfollow(args.name)
        elif args.command == "list":
            cmd_list()
        elif args.command == "check":
            status = asyncio.run(cmd_check(args.auto_update, args.library_dir))
            if status:
                raise SystemExit(status)
        elif args.command == "download":
            asyncio.run(cmd_download(args.name, args.url, args.start, args.limit, args.output, args.concurrency))
        elif args.command == "extract":
            asyncio.run(cmd_extract(args.target, args.format, args.start, args.limit, args.output, args.concurrency, args.author, args.refresh_chapters))
        elif args.command in ("update-file", "update"):
            asyncio.run(cmd_update_file(args.file, args.source, args.concurrency))
        elif args.command in ("audit", "check-file"):
            asyncio.run(cmd_audit(args.file, args.fix, args.source, args.threshold))
        elif args.command == "relay":
            from core.relay_server import RelayServer
            server = RelayServer(port=args.port, output_dir=args.output)
            server.start()
        elif args.command == "web":
            from core.web_server import WebApp
            app = WebApp(host=args.host, port=args.port)
            app.start(auto_open=not args.no_open)
        elif args.command in ("legado", "reader"):
            cmd_legado(args.export_sources, args.port, args.info, args.stop, args.restart)
        elif args.command == "monitor":
            asyncio.run(cmd_monitor(args.interval, args.auto_update, args.library_dir))
    except Exception as error:
        print(f"❌ 操作未完成：{error}")
        raise SystemExit(1)



if __name__ == "__main__":
    main()
