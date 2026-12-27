'use strict';

const byId = id => document.getElementById(id);
const create = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
};

function action(text, callback, className) {
    const button = create('button', text, className);
    button.type = 'button';
    button.addEventListener('click', () => callback(button));
    return button;
}

let toastTimer;
function showToast(text) {
    const toast = byId('toast');
    clearTimeout(toastTimer);
    toast.textContent = text;
    toast.hidden = false;
    toastTimer = setTimeout(() => { toast.hidden = true; }, 4500);
}

async function request(url, data) {
    const options = data === undefined ? {} : {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)
    };
    const response = await fetch(url, options);
    const text = await response.text();
    let result;
    try { result = JSON.parse(text); } catch { throw new Error(text || '服务器返回空响应'); }
    if (!response.ok || result.status === 'error') throw new Error(result.message || '请求失败');
    return result;
}

async function run(button, work) {
    if (button.disabled) return;
    button.disabled = true;
    const original = button.textContent;
    button.textContent = '处理中…';
    try { await work(); }
    catch (error) { showToast(error.message); }
    finally {
        button.disabled = false;
        button.textContent = original;
    }
}

function renderPage() {
    byId("toast").hidden = true;
    const key = location.hash.slice(1);
    const current = byId('tab-' + key) ? key : 'extract';
    for (const section of document.querySelectorAll('main > section')) {
        section.hidden = section.id !== 'tab-' + current;
    }
    for (const link of document.querySelectorAll('nav a')) {
        if (link.hash === '#' + current) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
    }
    if (current === 'extract') refreshJobs();
    if (current === 'files') loadFiles();
    if (current === 'bookshelf') loadBookshelf();
    if (current === 'legado') loadMobile();
}

const log = byId('log-box');
const start = byId('btn-start-extract');
const statusBadge = byId('job-status');
const states = {queued: '排队中', running: '提取中', cancelling: '正在取消', cancelled: '已取消',
    completed: '已完成', failed: '失败', partial: '部分完成'};
const active = state => ['queued', 'running', 'cancelling'].includes(state);
let refreshTimer, selectedJob = '', revision = 0;

function jobFiles(job) {
    const results = byId('job-files');
    results.replaceChildren();
    for (const [name, version] of Object.entries(job?.versions || {})) {
        const link = create('a', '下载 ' + name.split('.').pop().toUpperCase());
        link.href = '/api/download/version/' + encodeURIComponent(version) + '/' + encodeURIComponent(name);
        link.download = name;
        link.title = name;
        results.append(link);
    }
    results.hidden = !results.childElementCount;
}

async function refreshJobs() {
    const initial = ++revision;
    clearTimeout(refreshTimer);
    try {
        const {jobs} = await request('/api/jobs');
        if (initial !== revision) return;
        byId('job-controls').hidden = jobs.length === 0;
        if (!jobs.length) {
            selectedJob = '';
            jobFiles(null);
            statusBadge.textContent = '待开始';
            log.textContent = '开始提取后，可在这里查看进度和异常章节。';
            return;
        }
        if (!jobs.some(job => job.id === selectedJob)) selectedJob = jobs[0].id;
        const job = await request('/api/jobs/' + selectedJob);
        if (initial !== revision) return;
        const list = byId('job-list');
        const index = jobs.map(item => item.id + item.state).join(',');
        if (list.dataset.index !== index) {
            list.replaceChildren(...jobs.map(item => new Option(
                item.created.slice(11) + ' · ' + states[item.state] + ' · ' + item.target, item.id)));
            list.dataset.index = index;
        }
        list.value = selectedJob;
        jobFiles(job);
        byId('cancel-job').hidden = !active(job.state);
        byId('retry-job').hidden = active(job.state);
        statusBadge.textContent = states[job.state];
        const content = job.messages.join('\n') || states[job.state];
        if (log.textContent !== content) {
            const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
            log.textContent = content;
            if (follow) log.scrollTop = log.scrollHeight;
        }
        if (jobs.some(item => active(item.state))) refreshTimer = setTimeout(refreshJobs, 1200);
    } catch (error) {
        if (initial !== revision) return;
        jobFiles(null);
        statusBadge.textContent = '连接中断';
        log.textContent = error.message + '。恢复服务后，请刷新任务。';
    }
}

byId('job-list').onchange = event => {
    selectedJob = event.target.value;
    refreshJobs();
};
byId('reload-jobs').onclick = () => refreshJobs();
byId('cancel-job').onclick = event => {
    if (!confirm('取消所选提取任务？已保存的章节缓存会保留。')) return;
    run(event.currentTarget, async () => {
        await request('/api/jobs/' + selectedJob + '/cancel', {});
        await refreshJobs();
    });
};
byId('retry-job').onclick = event => run(event.currentTarget, async () => {
    selectedJob = (await request('/api/jobs/' + selectedJob + '/retry', {})).id;
    await refreshJobs();
});

byId('extract-form').onsubmit = event => {
    event.preventDefault();
    const target = byId('extract-target').value.trim();
    const formats = ['epub', 'txt', 'json'].filter(fmt => byId('fmt-' + fmt).checked);
    if (!target) return showToast('请输入书名或网址。');
    if (!formats.length) return showToast('请至少选择一种格式。');
    const task = {
        target, formats, author: byId('extract-author').value.trim(),
        refresh_chapters: byId('refresh-chapters').checked,
        start: byId('extract-start').valueAsNumber,
        limit: byId('extract-limit').valueAsNumber || null
    };
    run(start, async () => {
        selectedJob = (await request('/api/jobs', task)).id;
        byId('refresh-chapters').checked = false;
        await refreshJobs();
    });
};

function bookCard(book) {
    const card = create('article', undefined, 'card');
    const header = create('div', undefined, 'row between');
    header.append(create('h2', book.name), action('移除', button => {
        if (!confirm('确认从书架移除《' + book.name + '》吗？')) return;
        run(button, async () => {
            await request('/api/bookshelf/remove', {name: book.name});
            await loadBookshelf();
        });
    }, 'link remove'));
    const dl = create('dl');
    for (const [label, text] of [
        ['作者', book.author], ['官方进度', book.official_chapter],
        ['书源进度', book.crawlable_chapter], ['上次检查', book.last_checked]
    ]) dl.append(create('dt', label), create('dd', text || '暂无数据'));
    const footer = create('div', undefined, 'row between');
    let gap = '进度待核实';
    if (book.gap_chapters === 0) gap = '进度一致';
    if (book.gap_chapters > 0) gap = '书源落后 ' + book.gap_chapters + ' 章';
    footer.append(create('span', gap, 'badge'), action('提取此书', () => {
        if (start.disabled) return showToast('当前有任务正在提取。');
        byId('extract-target').value = book.name;
        byId('extract-author').value = book.author === '未知' ? '' : book.author || '';
        byId('extract-start').value = 1;
        byId('extract-limit').value = '';
        location.hash = 'extract';
        byId('extract-target').focus();
    }, 'primary'));
    card.append(header, dl, footer);
    return card;
}

async function loadBookshelf() {
    const list = byId('bookshelf-list');
    try {
        const {books} = await request('/api/bookshelf');
        list.replaceChildren(...books.map(bookCard));
        if (!books.length) list.append(create('p', '书架还是空的。在上方输入书名即可开始追更。', 'empty'));
    } catch (error) { list.textContent = error.message; }
}
byId('follow-form').onsubmit = event => {
    event.preventDefault();
    const input = byId('follow-name');
    const authorInput = byId('follow-author');
    run(event.currentTarget.querySelector('button'), async () => {
        const name = input.value.trim();
        const author = authorInput.value.trim();
        await request('/api/bookshelf/add', {name, author});
        if (input.value.trim() === name && authorInput.value.trim() === author) {
            input.value = '';
            authorInput.value = '';
        }
        await loadBookshelf();
        showToast('已加入追更书架。');
    });
};
byId('check-books').onclick = event => run(event.currentTarget, async () => {
    const result = await request('/api/bookshelf/check', {});
    await loadBookshelf();
    const failures = result.notification_failures || [];
    const warning = byId('notification-warning');
    warning.hidden = !failures.length;
    const failedBooks = failures.map(item => '《' + item.name + '》' + item.channels.join('、'));
    warning.textContent = failures.length
        ? '进度已保存，通知未送达。' + failedBooks.join('，') + '。不会自动重发。' : '';
    showToast('发现 ' + result.updates + ' 本更新，' + result.unavailable.length + ' 本未能核实。');
});

let files = [];
function filterFiles() {
    const needle = byId('file-search').value.toLowerCase().trim();
    const type = byId('file-type').value.toLowerCase();
    const matches = files.filter(f => f.name.toLowerCase().includes(needle) && (!type || f.ext === type));
    byId('file-count').textContent = '显示 ' + matches.length + ' / ' + files.length + ' 个文件';
    const body = byId('files-table-body');
    body.replaceChildren();
    for (const f of matches) {
        const row = create('tr');
        const name = create('td', f.name, f.name.includes('（未完整）') ? 'warning' : '');
        const typeCell = create('td');
        typeCell.append(create('span', f.ext.toUpperCase(), 'badge'));
        const link = create('a', '下载');
        link.href = '/api/download/' + encodeURIComponent(f.name);
        link.download = f.name;
        link.setAttribute('aria-label', '下载 ' + f.name);
        const download = create('td');
        download.append(link);
        row.append(name, typeCell, create('td', f.size_formatted), create('td', f.modified), download);
        body.append(row);
    }
    if (!matches.length) byId('file-count').textContent = files.length ? '没有匹配的文件。' : '暂无下载文件。';
}

async function loadFiles() {
    try {
        files = (await request('/api/files')).files;
        filterFiles();
    } catch (error) { byId('file-count').textContent = error.message; }
}
byId('reload-files').onclick = loadFiles;
byId('file-search').oninput = filterFiles;
byId('file-type').onchange = filterFiles;

async function loadMobile() {
    const links = byId('mobile-links');
    try {
        const info = await request('/api/legado/info');
        links.replaceChildren();
        byId('fixed-apk').hidden = !info.fixed_apk_exists;
        if (!info.lan_enabled) byId('lan-hint').textContent =
            '当前仅限本机。请在可信局域网中运行 python cli.py legado，手机与电脑连接同一网络后再使用以下地址。';
        for (const [name, value] of [
            ['OPDS 外部书库', info.opds_url], ['WebDAV 远程书籍', info.webdav_url],
            ['书源管理 · 网络导入', info.sources_url], ['普通版安装包', info.apk_url]
        ]) {
            const row = create('div', undefined, 'row');
            const input = create('input', undefined, 'grow');
            input.value = value;
            input.readOnly = true;
            input.setAttribute('aria-label', name);
            row.append(create('span', name), input, action('复制', async () => {
                input.select();
                try {
                    await navigator.clipboard.writeText(input.value);
                    showToast('已复制。');
                } catch { showToast('请复制已选中的地址。'); }
            }));
            links.append(row);
        }
    } catch (error) { links.textContent = error.message; }
}
window.addEventListener('hashchange', renderPage);
renderPage();
