"""
Web Dashboard and Visual GUI for NovelTracker 2.0.
Provides an interactive, modern Web UI for novel search, universal extraction,
bookshelf management, real-time progress monitoring, and EPUB/TXT downloads.
"""

import asyncio
import json
import os
import urllib.parse
from datetime import datetime
from typing import Optional
from aiohttp import web

from core.tracker import BookAuthorConflict, NovelTracker
from core.json_store import InvalidRecordFile
from core.parser import SPECIAL_CHAPTERS
from core.catalog_quality import known_author, matches_book
from sources.manager import SourceManager
from core.notifier import Notifier
from core.universal_engine import UniversalNovelExtractor
from core.source_cache import SourceCache
from core.heuristic_catalog import HeuristicCatalogExtractor
from core.official_probe import OfficialProgressProber


HTML_DASHBOARD = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>NovelTracker 2.0 - 全网小说聚合监控与通用提取系统</title>
    <link href="https://cdn.jsdelivr.net/npm/font-awesome@4.7.0/css/font-awesome.min.css" rel="stylesheet">
    <style>
        :root {
            --bg: #0f172a;
            --card-bg: rgba(30, 41, 59, 0.7);
            --border: rgba(255, 255, 255, 0.1);
            --primary: #3b82f6;
            --primary-hover: #2563eb;
            --accent: #8b5cf6;
            --success: #10b981;
            --danger: #ef4444;
            --warning: #f59e0b;
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            background: var(--bg);
            background-image: 
                radial-gradient(at 0% 0%, rgba(59, 130, 246, 0.15) 0px, transparent 50%),
                radial-gradient(at 100% 100%, rgba(139, 92, 246, 0.15) 0px, transparent 50%);
            color: var(--text-main);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
        }

        /* Top Navigation Bar */
        .navbar {
            background: rgba(15, 23, 42, 0.85);
            backdrop-filter: blur(12px);
            border-bottom: 1px solid var(--border);
            padding: 16px 32px;
            display: flex;
            justify-content: space-between;
            align-items: center;
            position: sticky;
            top: 0;
            z-index: 100;
        }

        .brand {
            font-size: 20px;
            font-weight: 700;
            background: linear-gradient(135deg, #60a5fa, #c084fc);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            display: flex;
            align-items: center;
            gap: 10px;
        }

        .nav-tabs {
            display: flex;
            gap: 8px;
        }

        .nav-tab {
            padding: 8px 16px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 500;
            color: var(--text-muted);
            cursor: pointer;
            transition: all 0.2s;
            display: flex;
            align-items: center;
            gap: 6px;
        }

        .nav-tab:hover {
            color: var(--text-main);
            background: rgba(255, 255, 255, 0.05);
        }

        .nav-tab.active {
            color: #fff;
            background: var(--primary);
        }

        /* Container Layout */
        .container {
            max-width: 1200px;
            margin: 32px auto;
            padding: 0 24px;
            width: 100%;
            flex: 1;
        }

        .tab-content {
            display: none;
        }

        .tab-content.active {
            display: block;
            animation: fadeIn 0.3s ease-in-out;
        }

        @keyframes fadeIn {
            from { opacity: 0; transform: translateY(6px); }
            to { opacity: 1; transform: translateY(0); }
        }

        /* Card Elements */
        .card {
            background: var(--card-bg);
            backdrop-filter: blur(16px);
            border: 1px solid var(--border);
            border-radius: 16px;
            padding: 24px;
            margin-bottom: 24px;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
        }

        .card-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 20px;
        }

        .card-title {
            font-size: 18px;
            font-weight: 600;
            color: #fff;
            display: flex;
            align-items: center;
            gap: 8px;
        }

        /* Inputs and Buttons */
        .form-group {
            margin-bottom: 16px;
        }

        .form-label {
            display: block;
            font-size: 13px;
            font-weight: 500;
            color: var(--text-muted);
            margin-bottom: 6px;
        }

        .input-group {
            display: flex;
            gap: 8px;
        }

        .form-control {
            flex: 1;
            background: rgba(15, 23, 42, 0.6);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 10px 14px;
            color: #fff;
            font-size: 14px;
            outline: none;
            transition: border-color 0.2s;
        }

        .form-control:focus {
            border-color: var(--primary);
        }

        .btn {
            padding: 10px 20px;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            border: none;
            cursor: pointer;
            transition: all 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 6px;
        }

        .btn-primary {
            background: var(--primary);
            color: #fff;
        }

        .btn-primary:hover {
            background: var(--primary-hover);
        }

        .btn-secondary {
            background: rgba(255, 255, 255, 0.1);
            color: #fff;
        }

        .btn-secondary:hover {
            background: rgba(255, 255, 255, 0.15);
        }

        .btn-danger {
            background: rgba(239, 68, 68, 0.2);
            color: #f87171;
            border: 1px solid rgba(239, 68, 68, 0.3);
        }

        .btn-danger:hover {
            background: rgba(239, 68, 68, 0.3);
        }

        .btn:disabled {
            opacity: 0.5;
            cursor: not-allowed;
        }

        /* Checkbox & Options */
        .checkbox-group {
            display: flex;
            gap: 16px;
            margin-bottom: 16px;
        }

        .checkbox-label {
            font-size: 13px;
            color: #cbd5e1;
            display: flex;
            align-items: center;
            gap: 6px;
            cursor: pointer;
        }

        /* Terminal Logs Output */
        .log-terminal {
            background: #090d16;
            border: 1px solid rgba(255, 255, 255, 0.08);
            border-radius: 12px;
            padding: 16px;
            font-family: "Cascadia Code", "Fira Code", Consolas, Courier, monospace;
            font-size: 12px;
            line-height: 1.6;
            color: #38bdf8;
            max-height: 380px;
            overflow-y: auto;
            white-space: pre-wrap;
            word-break: break-all;
        }

        /* Bookshelf Grid */
        .book-grid {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
            gap: 16px;
        }

        .book-card {
            background: rgba(15, 23, 42, 0.6);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 16px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            transition: all 0.2s;
        }

        .book-card:hover {
            border-color: rgba(255, 255, 255, 0.25);
            transform: translateY(-2px);
        }

        .book-header {
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            margin-bottom: 8px;
        }

        .book-name {
            font-size: 16px;
            font-weight: 600;
            color: #fff;
        }

        .book-meta {
            font-size: 12px;
            color: var(--text-muted);
            margin-bottom: 12px;
            line-height: 1.5;
        }

        .book-actions {
            display: flex;
            gap: 8px;
            margin-top: auto;
        }

        /* File List Table */
        .table {
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }

        .table th, .table td {
            padding: 12px 16px;
            text-align: left;
            border-bottom: 1px solid var(--border);
        }

        .table th {
            color: var(--text-muted);
            font-weight: 600;
        }

        .table tr:hover td {
            background: rgba(255, 255, 255, 0.02);
        }

        .badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 4px;
            font-size: 11px;
            font-weight: 600;
        }

        .badge-epub { background: rgba(139, 92, 246, 0.2); color: #c084fc; border: 1px solid rgba(139, 92, 246, 0.3); }
        .badge-txt { background: rgba(59, 130, 246, 0.2); color: #60a5fa; border: 1px solid rgba(59, 130, 246, 0.3); }
        .badge-json { background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3); }

        /* Toast */
        #toast {
            position: fixed;
            bottom: 24px;
            right: 24px;
            background: #1e293b;
            color: #fff;
            padding: 12px 20px;
            border-radius: 10px;
            box-shadow: 0 10px 25px rgba(0,0,0,0.5);
            display: none;
            border: 1px solid var(--border);
            z-index: 1000;
        }
    </style>
</head>
<body>

    <!-- Navbar -->
    <div class="navbar">
        <div class="brand">
            <i class="fa fa-book"></i> NovelTracker 2.0
        </div>
        <div class="nav-tabs">
            <div class="nav-tab active" onclick="switchTab('tab-extract')"><i class="fa fa-cloud-download"></i> 通用提取器</div>
            <div class="nav-tab" onclick="switchTab('tab-bookshelf')"><i class="fa fa-bookmark"></i> 追更书架</div>
            <div class="nav-tab" onclick="switchTab('tab-files')"><i class="fa fa-folder-open"></i> 文件下载中心</div>
            <div class="nav-tab" onclick="switchTab('tab-legado')"><i class="fa fa-mobile"></i> 阅读 3.0 联动</div>
            <div class="nav-tab" onclick="switchTab('tab-relay')"><i class="fa fa-shield"></i> 浏览器接力抗盾</div>
        </div>
    </div>

    <!-- Main Container -->
    <div class="container">

        <!-- Tab 1: Universal Extractor -->
        <div id="tab-extract" class="tab-content active">
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-magic"></i> 全网零规则小说提取器</div>
                    <span style="font-size: 12px; color: var(--text-muted);">支持书名、目录页、详情页或单章阅读页</span>
                </div>
                <div class="form-group">
                    <label class="form-label">输入小说名称或网页 URL：</label>
                    <div class="input-group">
                        <input type="text" id="extract-target" class="form-control" placeholder="例如：宿命之环 或 https://www.bige3.cc/book/123/">
                        <button class="btn btn-primary" id="btn-start-extract" onclick="startExtract()"><i class="fa fa-play"></i> 开始提取</button>
                    </div>
                </div>
                <div class="form-group">
                    <label class="form-label" for="extract-author">作者（选填，区分同名作品）</label>
                    <input type="text" id="extract-author" maxlength="100" class="form-control" placeholder="填写后仅使用作者匹配的目录">
                </div>
                <div class="checkbox-group">
                    <label class="checkbox-label"><input type="checkbox" id="fmt-epub" checked> 导出标准 EPUB3 电子书</label>
                    <label class="checkbox-label"><input type="checkbox" id="fmt-txt" checked> 导出排版 TXT 纯文本</label>
                    <label class="checkbox-label"><input type="checkbox" id="fmt-json"> 导出结构化 JSON</label>
                </div>
                <div class="input-group" style="margin-bottom: 12px;">
                    <div style="flex: 1;">
                        <label class="form-label">起始章节序号（可选）：</label>
                        <input type="number" id="extract-start" class="form-control" value="1" min="1">
                    </div>
                    <div style="flex: 1;">
                        <label class="form-label">最大提取章节数（可选）：</label>
                        <input type="number" id="extract-limit" class="form-control" placeholder="默认全本">
                    </div>
                </div>
            </div>

            <!-- Terminal Realtime Logs -->
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-terminal"></i> 提取过程实时终端回显</div>
                    <button class="btn btn-secondary" style="padding: 4px 10px; font-size: 12px;" onclick="clearLogs()"><i class="fa fa-trash"></i> 清屏</button>
                </div>
                <div id="log-box" class="log-terminal">等待输入任务中...</div>
            </div>
        </div>

        <!-- Tab 2: Bookshelf -->
        <div id="tab-bookshelf" class="tab-content">
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-bookmark"></i> 追更书架列表</div>
                    <button class="btn btn-primary" onclick="checkAllUpdates()"><i class="fa fa-refresh"></i> 一键检查更新</button>
                </div>
                <div class="input-group" style="margin-bottom: 20px;">
                    <input type="text" id="follow-name" class="form-control" placeholder="输入要添加追更的小说名称..">
                    <button class="btn btn-primary" onclick="addFollowBook()"><i class="fa fa-plus"></i> 添加追更</button>
                </div>
                <div id="bookshelf-list" class="book-grid">
                    <!-- Dynamic Bookshelf Cards -->
                </div>
            </div>
        </div>

        <!-- Tab 3: Files -->
        <div id="tab-files" class="tab-content">
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-download"></i> 已生成文件库</div>
                    <button class="btn btn-primary" onclick="loadFiles()"><i class="fa fa-refresh"></i> 刷新列表</button>
                </div>
                <table class="table">
                    <thead>
                        <tr>
                            <th>文件名</th>
                            <th>格式</th>
                            <th>文件大小</th>
                            <th>生成时间</th>
                            <th>操作</th>
                        </tr>
                    </thead>
                    <tbody id="files-table-body">
                        <tr><td colspan="5" style="text-align: center; color: var(--text-muted);">正在扫描 downloads 目录...</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        <!-- Tab Legado: Legado Integration -->
        <div id="tab-legado" class="tab-content">
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-mobile"></i> 阅读 3.0 (Legado) 深度联动</div>
                    <span style="font-size: 12px; color: var(--text-muted);">局域网无线推书 / 优质书源直导 / APK 安装</span>
                </div>
                <div style="font-size: 14px; line-height: 1.8; color: #cbd5e1;">
                    <p>通过 NovelTracker 与开源神器<strong>「阅读 3.0 (Legado)」</strong>深度融合，无需数据线即可实现全自动无线同步与移动端畅读：</p>

                    <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; margin: 20px 0;">
                        <!-- Feature 1: OPDS -->
                        <div style="background: rgba(15, 23, 42, 0.6); border: 1px solid var(--border); border-radius: 12px; padding: 18px;">
                            <div style="font-weight: 600; color: #60a5fa; margin-bottom: 8px; font-size: 15px;">
                                <i class="fa fa-book"></i> 1. OPDS 无线书库 (随下随看)
                            </div>
                            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
                                将 downloads 目录下的全部精校 EPUB/TXT 转换为标准 OPDS 书库。手机连入同一 Wi-Fi 即可无线下载。
                            </p>
                            <div class="input-group">
                                <input type="text" id="legado-opds-url" class="form-control" readonly style="font-size: 12px; background: rgba(0,0,0,0.4);">
                                <button class="btn btn-primary" onclick="copyToClipboard('legado-opds-url')"><i class="fa fa-copy"></i> 复制</button>
                            </div>
                            <div style="margin-top: 10px; font-size: 12px; color: #94a3b8;">
                                <strong>使用方法</strong>: 打开阅读 App ➜ 「书架」右上角菜单 ➜ 「添加外部书库 / WebDAV」➜ 填入上方 URL。
                            </div>
                        </div>

                        <!-- Feature 2: BookSource -->
                        <div style="background: rgba(15, 23, 42, 0.6); border: 1px solid var(--border); border-radius: 12px; padding: 18px;">
                            <div style="font-weight: 600; color: #c084fc; margin-bottom: 8px; font-size: 15px;">
                                <i class="fa fa-code-fork"></i> 2. 精校书源一键网络导入
                            </div>
                            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
                                经过 NovelTracker 验证的高可用免防爬书源规则（支持多页章节自动拼接与正文纯净化）。
                            </p>
                            <div class="input-group">
                                <input type="text" id="legado-sources-url" class="form-control" readonly style="font-size: 12px; background: rgba(0,0,0,0.4);">
                                <button class="btn btn-primary" onclick="copyToClipboard('legado-sources-url')"><i class="fa fa-copy"></i> 复制</button>
                            </div>
                            <div style="margin-top: 10px; font-size: 12px; color: #94a3b8;">
                                <strong>使用方法</strong>: 打开阅读 App ➜ 「我的」➜ 「书源管理」➜ 右上角菜单 ➜ 「网络导入」➜ 粘贴上方 URL。
                            </div>
                        </div>

                        <!-- Feature 3: APK Direct Download -->
                        <div style="background: rgba(15, 23, 42, 0.6); border: 1px solid var(--border); border-radius: 12px; padding: 18px;">
                            <div style="font-weight: 600; color: #34d399; margin-bottom: 8px; font-size: 15px;">
                                <i class="fa fa-android"></i> 3. 手机客户端直接获取
                            </div>
                            <p style="font-size: 13px; color: var(--text-muted); margin-bottom: 12px;">
                                针对已识别的 Mate 30E Pro 5G (Kirin 990E / 64位 ARM) 精准匹配的官方纯净无广告安装包。
                            </p>
                            <div style="display: flex; gap: 10px; align-items: center;">
                                <a id="legado-apk-download-btn" href="/legado.apk" class="btn btn-primary" style="flex: 1; text-align: center; text-decoration: none;" download>
                                    <i class="fa fa-download"></i> 下载 Legado 3.26 APK (9.8 MB)
                                </a>
                                <button class="btn btn-secondary" onclick="copyToClipboard('legado-apk-url')"><i class="fa fa-link"></i> 复制下载链接</button>
                            </div>
                            <input type="hidden" id="legado-apk-url">
                            <div style="margin-top: 10px; font-size: 12px; color: #94a3b8;">
                                <strong>华为手机提示</strong>: 安装时如提示“外部来源应用”，点击“继续安装”或“解除管控”即可，100% 官方开源安全。
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Tab 4: Relay & Anti-WAF -->
        <div id="tab-relay" class="tab-content">
            <div class="card">
                <div class="card-header">
                    <div class="card-title"><i class="fa fa-shield"></i> 浏览器接力抗盾配置指南</div>
                </div>
                <div style="font-size: 14px; line-height: 1.8; color: #cbd5e1;">
                    <p>遇到同时开启了 <strong>Cloudflare 5秒行为盾 (Turnstile)</strong> 或 <strong>VIP 付费验证</strong> 的极端小说站点时，可通过以下 3 步实现 100% 穿透：</p>
                    <ol style="margin: 16px 0 16px 24px;">
                        <li>确保在终端中运行接力服务：<code>python cli.py relay</code>（默认监听 <code>127.0.0.1:8765</code>）。</li>
                        <li>在 Chrome / Edge 浏览器中安装油猴插件，并添加脚本：<a href="/scripts/novel_relay.user.js" target="_blank" style="color: var(--primary);">scripts/novel_relay.user.js</a>。</li>
                        <li>在真实浏览器中正常打开小说阅读页，点击页面右下角的 <strong>“⚡ 一键同步本章”</strong> 即可毫秒级无损保存！</li>
                    </ol>
                </div>
            </div>
        </div>

    </div>

    <!-- Toast Notification -->
    <div id="toast"></div>

    <script>
        function showToast(msg) {
            const t = document.getElementById('toast');
            t.innerText = msg;
            t.style.display = 'block';
            setTimeout(() => { t.style.display = 'none'; }, 3000);
        }

        function switchTab(tabId) {
            document.querySelectorAll('.tab-content').forEach(el => el.classList.remove('active'));
            document.querySelectorAll('.nav-tab').forEach(el => el.classList.remove('active'));
            document.getElementById(tabId).classList.add('active');
            event.currentTarget.classList.add('active');

            if (tabId === 'tab-bookshelf') loadBookshelf();
            if (tabId === 'tab-files') loadFiles();
            if (tabId === 'tab-legado') loadLegadoInfo();
        }

        function escapeHtml(value) {
            const element = document.createElement('span');
            element.textContent = String(value ?? '');
            return element.innerHTML.replaceAll('"', '&quot;').replaceAll("'", '&#39;');
        }

        async function postJSON(url, data) {
            const response = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data ?? {})
            });
            const text = await response.text();
            let result;
            try { result = JSON.parse(text); } catch { result = {}; }
            if (!response.ok || result.status === 'error') {
                throw new Error(result.message || text || '请求失败，请重试。');
            }
            return result;
        }

        // Start Universal Extraction
        async function startExtract() {
            const target = document.getElementById('extract-target').value.trim();
            if (!target) {
                showToast('请输入小说名称或网址！');
                return;
            }

            const formats = [];
            if (document.getElementById('fmt-epub').checked) formats.push('epub');
            if (document.getElementById('fmt-txt').checked) formats.push('txt');
            if (document.getElementById('fmt-json').checked) formats.push('json');

            const start = Number(document.getElementById('extract-start').value);
            const limitVal = document.getElementById('extract-limit').value.trim();
            const limit = limitVal ? Number(limitVal) : null;
            if (!formats.length) return showToast('请至少选择一种导出格式。');
            if (!Number.isInteger(start) || start < 1 || (limit !== null && (!Number.isInteger(limit) || limit < 1))) {
                return showToast('起始章节和章节数量必须是正整数。');
            }

            const logBox = document.getElementById('log-box');
            logBox.innerText = '正在建立实时连接...\n';

            const btn = document.getElementById('btn-start-extract');
            btn.disabled = true;

            try {
                const response = await fetch('/api/extract', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        target: target,
                        author: document.getElementById("extract-author").value.trim(),
                        formats: formats,
                        start: start,
                        limit: limit
                    })
                });

                if (!response.ok) throw new Error(await response.text());
                const reader = response.body.getReader();
                const decoder = new TextDecoder('utf-8');

                while (true) {
                    const { done, value } = await reader.read();
                    if (done) break;
                    const chunk = decoder.decode(value, { stream: true });
                    logBox.innerText += chunk;
                    logBox.scrollTop = logBox.scrollHeight;
                }
            } catch (err) {
                logBox.innerText += `\n❌ 请求发生异常: ${err}\n`;
            } finally {
                btn.disabled = false;
                loadFiles();
            }
        }

        // Load Bookshelf
        async function loadBookshelf() {
            const container = document.getElementById('bookshelf-list');
            container.innerHTML = '<div style="color: var(--text-muted); font-size: 13px;">正在加载书架...</div>';
            try {
                const res = await fetch('/api/bookshelf');
                const data = await res.json();
                if (!res.ok) throw new Error(data.message || res.statusText);
                if (!data.books || data.books.length === 0) {
                    container.innerHTML = '<div style="color: var(--text-muted); font-size: 13px;">书架空空如也，快在上方添加一本吧！</div>';
                    return;
                }
                container.innerHTML = data.books.map(b => {
                    let gapBadge = '<span class="badge">尚未核实更新进度</span>';
                    if (b.gap_chapters === 0) {
                        gapBadge = '<span class="badge" style="background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.4);"><i class="fa fa-check-circle"></i> 已与官方同步</span>';
                    } else if (b.gap_chapters > 0) {
                        gapBadge = `<span class="badge" style="background: rgba(249, 115, 22, 0.2); color: #fb923c; border: 1px solid rgba(249, 115, 22, 0.4);"><i class="fa fa-clock-o"></i> 开放源落后 ${escapeHtml(b.gap_chapters)} 章</span>`;
                    }
                    return `
                        <div class="book-card">
                            <div class="book-header">
                                <div class="book-name">《${escapeHtml(b.name)}》 <span style="font-size: 12px; color: var(--text-muted); font-weight: normal;">作者: ${escapeHtml(b.author || '未知')}</span></div>
                                <button class="btn btn-danger" style="padding: 3px 8px; font-size: 11px;" data-action="remove" data-book="${escapeHtml(b.name)}">移除</button>
                            </div>
                            <div class="book-meta">
                                <div style="margin-bottom: 6px; background: rgba(0,0,0,0.25); padding: 8px 10px; border-radius: 8px;">
                                    <div style="font-size: 11px; color: #fbbf24; margin-bottom: 2px;"><i class="fa fa-star"></i> <strong>官方正版最新:</strong></div>
                                    <div style="font-size: 13px; color: #fef08a; font-weight: 600;">${escapeHtml(b.official_chapter || '暂无可核实的官方进度')}</div>
                                    <div style="font-size: 11px; color: var(--text-muted); margin-top: 2px;">来源: ${escapeHtml(b.official_source || '官方平台')}</div>
                                </div>
                                <div style="margin-bottom: 6px; background: rgba(0,0,0,0.25); padding: 8px 10px; border-radius: 8px;">
                                    <div style="font-size: 11px; color: #60a5fa; margin-bottom: 2px;"><i class="fa fa-download"></i> <strong>开放书源可下载:</strong></div>
                                    <div style="font-size: 13px; color: #93c5fd; font-weight: 600;">${escapeHtml(b.crawlable_chapter || b.last_known_chapter_title || '暂无数据')}</div>
                                    <div style="font-size: 11px; color: var(--text-muted); margin-top: 2px;">来源: ${escapeHtml(b.crawlable_source || b.source_name || '全网聚合')}</div>
                                </div>
                                <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 6px;">
                                    <div>${gapBadge}</div>
                                    <div style="font-size: 11px; color: var(--text-muted);">${escapeHtml(b.last_checked || '尚未检查')}</div>
                                </div>
                            </div>
                            <div class="book-actions" style="margin-top: 10px; display: flex; gap: 8px;">
                                <button class="btn btn-primary" style="padding: 6px 12px; font-size: 12px; flex: 1;" data-action="extract" data-author="${escapeHtml(b.author || '')}" data-book="${escapeHtml(b.name)}"><i class="fa fa-download"></i> 导出全本</button>
                                <button class="btn btn-secondary" style="padding: 6px 10px; font-size: 12px;" data-action="relay"><i class="fa fa-shield"></i> 抗盾接力</button>
                            </div>
                        </div>
                    `;
                }).join('');
            } catch (err) {
                container.innerHTML = `<div style="color: var(--danger); font-size: 13px;">加载失败: ${escapeHtml(err)}</div>`;
            }
        }

        async function addFollowBook() {
            const name = document.getElementById('follow-name').value.trim();
            if (!name) return showToast('请输入小说名称！');
            try {
                await postJSON('/api/bookshelf/add', { name });
                document.getElementById('follow-name').value = '';
                showToast('已添加到书架。');
                await loadBookshelf();
            } catch (error) { showToast(error.message); }
        }

        async function removeFollow(name) {
            if (!confirm('确认从书架移除《' + name + '》吗？')) return;
            try {
                await postJSON('/api/bookshelf/remove', { name });
                showToast('已移除。');
                await loadBookshelf();
            } catch (error) { showToast(error.message); }
        }

        async function checkAllUpdates() {
            showToast('正在检查书架更新...');
            try {
                const result = await postJSON('/api/bookshelf/check', {});
                showToast('发现 ' + result.updates + ' 本更新，' + result.unavailable.length + ' 本未能核实。');
                await loadBookshelf();
            } catch (error) { showToast(error.message); }
        }

        function extractDirectly(name, author) {
            document.getElementById('extract-author').value = author && author !== '未知' ? author : '';
            document.getElementById('extract-start').value = '1';
            document.getElementById('extract-limit').value = '';
            document.getElementById('extract-target').value = name;
            switchTab('tab-extract');
            startExtract();
        }

        // Load Files
        async function loadFiles() {
            const tbody = document.getElementById('files-table-body');
            tbody.innerHTML = '<tr><td colspan="5" style="text-align: center; color: var(--text-muted);">正在扫描 downloads 目录...</td></tr>';
            try {
                const res = await fetch('/api/files');
                if (!res.ok) throw new Error(await res.text());
                const data = await res.json();
                if (!data.files || data.files.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="5" style="text-align: center; color: var(--text-muted);">暂无下载文件</td></tr>';
                    return;
                }
                tbody.innerHTML = data.files.map(f => {
                    let badgeClass = 'badge-txt';
                    if (f.ext === 'epub') badgeClass = 'badge-epub';
                    if (f.ext === 'json') badgeClass = 'badge-json';
                    return `
                        <tr>
                            <td><strong>${escapeHtml(f.name)}</strong></td>
                            <td><span class="badge ${badgeClass}">${escapeHtml(f.ext.toUpperCase())}</span></td>
                            <td>${escapeHtml(f.size_formatted)}</td>
                            <td style="color: var(--text-muted);">${escapeHtml(f.modified)}</td>
                            <td>
                                <a href="/api/download/${encodeURIComponent(f.name)}" class="btn btn-primary" style="padding: 4px 10px; font-size: 11px;" download><i class="fa fa-download"></i> 下载</a>
                            </td>
                        </tr>
                    `;
                }).join('');
            } catch (err) {
                tbody.innerHTML = `<tr><td colspan="5" style="color: var(--danger);">加载失败: ${escapeHtml(err)}</td></tr>`;
            }
        }

        // Legado Info & Copy
        async function loadLegadoInfo() {
            try {
                const res = await fetch('/api/legado/info');
                const data = await res.json();
                document.getElementById('legado-opds-url').value = data.opds_url;
                document.getElementById('legado-sources-url').value = data.sources_url;
                document.getElementById('legado-apk-url').value = data.apk_url;
            } catch (err) {
                console.error('Failed to load legado info:', err);
            }
        }

        function copyToClipboard(elementId) {
            const el = document.getElementById(elementId);
            if (!el) return;
            el.select();
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(el.value).then(() => {
                    showToast('已成功复制链接到剪贴板！');
                }).catch(() => {
                    showToast(document.execCommand('copy') ? '已复制链接。' : '复制失败，请长按选择链接后复制。');
                });
            } else {
                showToast(document.execCommand('copy') ? '已复制链接。' : '复制失败，请长按选择链接后复制。');
            }
        }

        // Initial preload
        window.addEventListener('DOMContentLoaded', () => {
            loadLegadoInfo();
            document.getElementById('bookshelf-list').addEventListener('click', event => {
                const button = event.target.closest('button[data-action]');
                if (!button) return;
                if (button.dataset.action === 'remove') removeFollow(button.dataset.book);
                if (button.dataset.action === 'extract') extractDirectly(button.dataset.book, button.dataset.author);
                if (button.dataset.action === 'relay') switchTab('tab-relay');
            });
        });
    </script>
</body>
</html>
"""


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
        self.notifier = Notifier()
        os.makedirs(self.output_dir, exist_ok=True)

    async def handle_index(self, request: web.Request) -> web.Response:
        return web.Response(text=HTML_DASHBOARD, content_type="text/html", charset="utf-8")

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
        cached = self.source_cache.get(name) or {}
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

        best, _ = await self.sources_manager.search_novel(name)
        if not best or best.latest_chapter_num in SPECIAL_CHAPTERS.values():
            return "未知", {}
        found = getattr(best, "author", "")
        if known_author(author) and known_author(found) and known_author(author) != known_author(found):
            return "未知", {}
        return found or "未知", {
            "crawlable_chapter": best.latest_chapter_title,
            "crawlable_chapter_num": best.latest_chapter_num,
            "crawlable_source": best.source_name, "url": best.latest_chapter_url,
        }

    async def _book_progress(self, name, author=""):
        (found, progress), official = await asyncio.gather(
            self._available_chapter(name, author), self.official_prober.probe(name))
        if official.get("official_chapter") not in ("", None, "暂无官方数据"):
            progress.update(
                official_chapter=official["official_chapter"],
                official_chapter_num=official.get("official_num", 0.0),
                official_source=official.get("official_source", ""),
                official_url=official.get("official_url", ""),
                official_time=official.get("official_time", ""),
            )
        return found, progress

    async def handle_add_bookshelf(self, request: web.Request) -> web.Response:
        name = self._book_name(await self._json_object(request))
        author, progress = await self._book_progress(name)
        if not progress.get("crawlable_chapter") and not progress.get("official_chapter"):
            return web.json_response(
                {"status": "error", "message": "未找到该书的章节信息，请核对书名后重试。"}, status=422)
        self.tracker.add_book(
            book_name=name, author=author, latest_chapter_url=progress.pop("url", ""), **progress)
        return web.json_response({"status": "success"})

    async def handle_remove_bookshelf(self, request: web.Request) -> web.Response:
        name = self._book_name(await self._json_object(request))
        self.tracker.remove_book(name)
        return web.json_response({"status": "success"})

    async def handle_check_bookshelf(self, request: web.Request) -> web.Response:
        books = self.tracker.get_all()
        updates, unavailable = 0, []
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
                await asyncio.get_running_loop().run_in_executor(
                    None, self.notifier.notify_update, name, progress["crawlable_chapter"],
                    old_title, url, progress.get("crawlable_source"))
        return web.json_response({"status": "success", "updates": updates, "unavailable": unavailable})

    async def handle_list_files(self, request: web.Request) -> web.Response:
        file_list = []
        if os.path.exists(self.output_dir):
            for fname in os.listdir(self.output_dir):
                fpath = os.path.join(self.output_dir, fname)
                if os.path.isfile(fpath) and fname.lower().endswith((".txt", ".epub", ".json")):
                    size_bytes = os.path.getsize(fpath)
                    if size_bytes >= 1024 * 1024:
                        size_str = f"{size_bytes / (1024 * 1024):.2f} MB"
                    else:
                        size_str = f"{size_bytes / 1024:.1f} KB"
                    mtime = datetime.fromtimestamp(os.path.getmtime(fpath)).strftime("%Y-%m-%d %H:%M")
                    ext = fname.split(".")[-1].lower() if "." in fname else ""
                    file_list.append({
                        "name": fname,
                        "ext": ext,
                        "size_bytes": size_bytes,
                        "size_formatted": size_str,
                        "modified": mtime
                    })
        file_list.sort(key=lambda x: x["modified"], reverse=True)
        return web.json_response({"files": file_list})

    async def handle_download_file(self, request: web.Request) -> web.Response:
        from core.versioned_download import file_version, snapshot_file, StaleDownload

        # aiohttp has decoded the parameter once; literal percent names stay literal.
        filename = request.match_info["filename"]
        if filename in (".", "..") or any(char in filename for char in ("/", "\\", "\x00")):
            return web.Response(status=404, text="File Not Found")
        root = os.path.realpath(self.output_dir)
        filepath = os.path.realpath(os.path.join(root, filename))
        try:
            inside = os.path.commonpath([root, filepath]) == root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(filepath) or not filename.lower().endswith((".txt", ".epub", ".json")):
            return web.Response(status=404, text="File Not Found")
        version = request.match_info.get("version")
        if version is None:
            return web.FileResponse(filepath, chunk_size=512 * 1024)
        try:
            snapshot = await asyncio.to_thread(snapshot_file, filepath, version)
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

    async def handle_extract_stream(self, request: web.Request) -> web.StreamResponse:
        data = await self._json_object(request)
        target = data.get("target", "")
        author = data.get("author", "")
        if not isinstance(author, str) or len(author) > 100:
            raise web.HTTPBadRequest(text="作者应为不超过 100 字的文本。")
        formats = data.get("formats", ["epub", "txt"])
        start = data.get("start", 1)
        limit = data.get("limit")
        if not isinstance(target, str) or not target.strip() or len(target) > 2048:
            raise web.HTTPBadRequest(text="请输入书名或有效小说网址。")
        if not isinstance(formats, list) or not formats or any(fmt not in ("txt", "epub", "json") for fmt in formats):
            raise web.HTTPBadRequest(text="请至少选择一种有效导出格式。")
        if type(start) is not int or start < 1 or (limit is not None and (type(limit) is not int or limit < 1)):
            raise web.HTTPBadRequest(text="起始章节和章节数量必须是正整数。")
        target = target.strip()
        formats = list(dict.fromkeys(formats))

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
                    await resp.write(f"{msg}\n".encode("utf-8"))
                except (ConnectionResetError, RuntimeError):
                    connected = False

        await stream_print(f"=================================================================")
        await stream_print(f"🌐 【UniversalNovelExtractor 通用小说提取器】启动")
        await stream_print(f"🎯 目标输入: {target}")
        await stream_print(f"📦 导出格式: {','.join(formats)}")
        await stream_print(f"=================================================================")

        try:
            extractor = UniversalNovelExtractor(output_dir=self.output_dir, concurrency=12)
            results = await extractor.extract(
                input_target=target,
                author=author.strip(),
                formats=formats,
                start_chapter=start,
                limit_chapters=limit,
                custom_output_dir=self.output_dir,
                log_callback=stream_print
            )
            if not results:
                await stream_print("\n❌ 提取失败：未生成有效文件，请核对书名或尝试目录页网址。")
            elif any("（未完整）" in os.path.basename(path) for path in results.values()):
                await stream_print("\n⚠️ 部分完成：请查看上方的中断或缺章提示。")
            else:
                await stream_print("\n✅ 提取完成，文件已保存。")
            for fmt, path in results.items():
                await stream_print(f"  ✓ [{fmt.upper()} 导出路径] -> {path}")
        except Exception as e:
            await stream_print(f"\n❌ 提取失败: {e}")

        if connected:
            try:
                await resp.write_eof()
            except ConnectionResetError:
                pass
        return resp

    async def handle_opds(self, request: web.Request) -> web.Response:
        from core.legado_bridge import LegadoBridge, get_local_ip
        bridge = LegadoBridge(downloads_dir=self.output_dir)
        host_url = f"{request.scheme}://{request.host}"
        feed_xml = bridge.generate_opds_feed(host_url)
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

            if os.path.exists(self.output_dir):
                for fname in sorted(os.listdir(self.output_dir)):
                    if fname.lower().endswith((".epub", ".txt")):
                        fpath = os.path.join(self.output_dir, fname)
                        size = os.path.getsize(fpath)
                        mtime = datetime.fromtimestamp(os.path.getmtime(fpath), timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
                        is_epub = fname.lower().endswith(".epub")
                        ctype = "application/epub+zip" if is_epub else "text/plain"
                        quoted_name = urllib.parse.quote(fname)

                        responses.append(f"""  <D:response>
    <D:href>/api/download/{quoted_name}</D:href>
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
            except (InvalidRecordFile, BookAuthorConflict) as error:
                return web.json_response({"status": "error", "message": str(error)}, status=409)

        app = web.Application(middlewares=[record_errors])
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/api/bookshelf", self.handle_get_bookshelf)
        app.router.add_post("/api/bookshelf/add", self.handle_add_bookshelf)
        app.router.add_post("/api/bookshelf/remove", self.handle_remove_bookshelf)
        app.router.add_post("/api/bookshelf/check", self.handle_check_bookshelf)
        app.router.add_get("/api/files", self.handle_list_files)
        app.router.add_get("/api/download/{filename}", self.handle_download_file)
        app.router.add_get("/api/download/version/{version}/{filename}", self.handle_download_file)
        app.router.add_post("/api/extract", self.handle_extract_stream)

        # Legado (阅读 3.0) Integration Endpoints (OPDS + WebDAV)
        app.router.add_get("/opds", self.handle_opds)
        app.router.add_get("/api/legado/sources.json", self.handle_legado_sources)
        app.router.add_get("/api/legado/info", self.handle_legado_info)
        app.router.add_get("/legado.apk", self.handle_legado_apk)
        app.router.add_get("/legado-fixed.apk", self.handle_legado_apk)

        # WebDAV Support for Legado 3.0 "远程书籍"
        for p in ["/", "/opds", "/webdav", "/downloads", "/downloads/"]:
            app.router.add_route("PROPFIND", p, self.handle_webdav)
            app.router.add_route("OPTIONS", p, self.handle_webdav)
        app.router.add_get("/webdav", self.handle_webdav)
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
            print("[+] Legado (阅读 3.0) Mobile Integration:")
            print(f"  [-] OPDS Catalog Feed : http://{lan_ip}:{self.port}/opds")
            print(f"  [-] BookSource Sync   : http://{lan_ip}:{self.port}/api/legado/sources.json")
            print(f"  [-] Legado arm64 APK  : http://{lan_ip}:{self.port}/legado.apk")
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
