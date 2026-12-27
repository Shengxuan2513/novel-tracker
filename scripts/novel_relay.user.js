// ==UserScript==
// @name         NovelTracker 浏览器接力同步助手 (Relay Assistant)
// @namespace    https://github.com/Shengxuan2513/novel-tracker
// @version      2.1.0
// @description  核对当前页面中已打开的章节，手动保存可供本地使用的正文。
// @author       NovelTracker
// @match        *://*/*
// @noframes
// @run-at       document-idle
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @connect      127.0.0.1
// ==/UserScript==

(function () {
    'use strict';

    const chapterPattern = /(?:第\s*[0-9零〇一二两三四五六七八九十百千万]+\s*[章节回篇]|Chapter\s+\d+)[^_\-|—]*/i;
    const selector = '#chaptercontent, #txtcontent, #txtContent, .read-content, .chapter-box, .novel-content, #content, article';
    const heading = () => document.querySelector('h1')?.innerText?.trim() || '';
    const metadata = key => document.querySelector('meta[property="og:novel:' + key + '"]')?.content?.trim();
    if (!document.body || window.top !== window.self) return;
    if (!chapterPattern.test(heading()) && !chapterPattern.test(document.title) && !metadata('book_name')) return;

    const host = document.createElement('div');
    const shadow = host.attachShadow({ mode: 'closed' });
    shadow.innerHTML = [
        '<style>',
        ':host { all: initial; }',
        '* { box-sizing: border-box; font: 14px/1.5 system-ui, sans-serif; }',
        'button { border: 0; border-radius: 8px; cursor: pointer; padding: 9px 14px; background: #145b56; color: white; }',
        'button:disabled { cursor: wait; opacity: .6; }',
        '#open { position: fixed; bottom: 24px; right: 24px; z-index: 2147483646; box-shadow: 0 4px 14px #0002; }',
        'dialog { width: min(92vw, 550px); max-height: 90vh; padding: 22px; border: 1px solid #b5cec8; border-radius: 14px; color: #193831; background: #fff; }',
        'dialog::backdrop { background: #142b2866; }',
        'h2 { font-size: 19px; font-weight: 650; margin: 0 0 8px; }',
        'label { display: block; margin: 9px 0; }',
        'input:not([type=checkbox]), textarea { display: block; padding: 7px; border: 1px solid #afc7c3; width: 100%; border-radius: 6px; }',
        'textarea { height: 26vh; resize: vertical; }',
        'section { display: flex; gap: 12px; } section label { flex: 1; }',
        '#status { margin: 10px 0; white-space: pre-wrap; overflow-wrap: anywhere; }',
        '#close { color: #145b56; background: #e5f1ef; margin-left: 8px; }',
        '</style>',
        '<button id="open">核对并接力本章</button>',
        '<dialog aria-labelledby="title"><h2 id="title">NovelTracker · 手动接力</h2>',
        '仅把下方书名、作者、章节标题和正文发送到本机。可先选中正文再打开此窗口。',
        '<section><label>书名<input id="book" maxlength="80"></label>',
        '<label>作者（建议填写）<input id="author" maxlength="80"></label></section>',
        '<label>章节标题（含章号）<input id="chapter" maxlength="160"></label>',
        '<label>单章正文<textarea id="text"></textarea></label>',
        '<label>本机接力端口<input id="port" type="number" min="1" max="65535"></label>',
        '<label><input id="confirm" type="checkbox"> 我已核对正文完整，且可以保存此章</label>',
        '<div id="status" role="status"></div>',
        '<button id="send">保存本章</button><button id="close">关闭</button></dialog>'
    ].join('');
    document.body.appendChild(host);
    const element = id => shadow.getElementById(id);
    const dialog = shadow.querySelector('dialog');
    const send = element('send');
    const status = element('status');
    let busy = false;

    element('open').addEventListener('mousedown', event => event.preventDefault());
    element('open').addEventListener('click', event => {
        if (!event.isTrusted || busy || dialog.open) return;
        const title = document.title;
        const selected = window.getSelection()?.toString().trim();
        element('book').value = metadata('book_name') || title.match(/《([^》]+)》/)?.[1] || '';
        element('author').value = metadata('author') || '';
        element('chapter').value = (chapterPattern.test(heading()) ? heading() : title.match(chapterPattern)?.[0] || '').trim();
        element('text').value = selected || document.querySelector(selector)?.innerText?.trim() || '';
        element('port').value = GM_getValue('relay_port', 8765);
        element('confirm').checked = false;
        status.textContent = '如有分段，请手动合并整章后再发送。';
        dialog.showModal();
    });
    element('close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('input', event => {
        if (event.target !== element('confirm')) element('confirm').checked = false;
    });

    function finish(message) {
        busy = false;
        for (const input of dialog.querySelectorAll('input, textarea, button')) input.disabled = false;
        status.textContent = message;
    }

    function request(endpoint, data) {
        return new Promise((resolve, reject) => {
            const fail = () => reject(new Error('请核对端口，并在电脑上运行 python cli.py relay。'));
            GM_xmlhttpRequest({
                method: data ? 'POST' : 'GET',
                url: endpoint,
                headers: data ? { 'Content-Type': 'application/json' } : {},
                data: data ? JSON.stringify(data) : undefined,
                timeout: 15000,
                onload(response) {
                    let result;
                    try {
                        result = JSON.parse(response.responseText);
                    } catch {
                        return reject(new Error('服务响应格式异常，请核对本机端口。'));
                    }
                    if (response.status !== 200) {
                        return reject(new Error(result?.message || '服务未能处理此请求。'));
                    }
                    resolve(result);
                },
                onerror: fail,
                onabort: fail,
                ontimeout: () => reject(new Error('等待响应超时。可重新核对后再试。'))
            });
        });
    }

    send.addEventListener('click', async event => {
        if (!event.isTrusted || busy || !dialog.open) return;
        const port = Number(element('port').value);
        if (!Number.isInteger(port) || port < 1 || port > 65535) return finish('请核对本机端口。');
        if (!element('confirm').checked) return finish('请先确认正文完整且可以保存。');
        const payload = {
            book_title: element('book').value.trim(),
            author: element('author').value.trim(),
            chapter_title: element('chapter').value.trim(),
            text: element('text').value.trim()
        };
        if (!payload.book_title || !payload.chapter_title || !payload.text) return finish('请补全书名、章节标题和正文。');
        GM_setValue('relay_port', port);
        busy = true;
        for (const input of dialog.querySelectorAll('input, textarea, button')) input.disabled = true;
        const base = 'http://127.0.0.1:' + port + '/api/';
        try {
            status.textContent = '正在核对本机接力服务…';
            const info = await request(base + 'ping');
            if (info?.service !== 'NovelTracker Relay Server' || info.relay_protocol !== 2) {
                return finish('请先升级并重启接力服务。正文尚未发送。');
            }
            status.textContent = '正在保存…';
            const result = await request(base + 'relay', payload);
            if (result?.status !== 'success') return finish('请核对本机接力服务的响应。');
            element('confirm').checked = false;
            finish(result.message + ' ' + result.character_count + ' 字\n' + result.saved_txt);
        } catch (error) {
            finish(error.message || '请核对接力服务后重试。');
        }
    });
})();
