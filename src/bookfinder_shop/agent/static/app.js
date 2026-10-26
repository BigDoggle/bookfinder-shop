/* 调试台只提交消息和读取服务状态，模型密钥始终留在服务端。 */
const $ = (id) => document.getElementById(id);
let current = null,
    lastDebug = 0,
    events = [],
    lastView = '',
    lastItems = '',
    polling = false;
// 旧版会话口令只用于升级时换取 HttpOnly Cookie，成功后立即移除。
let token = sessionStorage.getItem('bookfinder-console-token') || '';
const welcome = $('messages').firstElementChild.cloneNode(true);
const labels = {
    'input.received': '收到新消息',
    'input.absorbed': '已吸收输入',
    'run.started': '开始处理',
    'run.finished': '本轮执行结束',
    'run.failed': '执行异常',
    'run.cancelled': '执行已停止',
    'model.started': '模型调用',
    'model.completed': '模型返回',
    'model.failed': '模型异常',
    'model.superseded': '新输入使旧生成失效',
    'tool.started': '工具执行',
    'tool.completed': '工具返回',
    'reply.committed': '回复已保存',
    'reply.superseded': '旧回复已拦截',
    'result.enqueued': '后台结果到达',
    'conversation.mode_changed': '自动处理模式变更'
};

function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
}
async function api(path, options = {}) {
    const response = await fetch('/api' + path, {
        ...options,
        headers: {
            'Content-Type': 'application/json',
            ...(token ? {
                'Authorization': 'Bearer ' + token
            } : {}),
            ...(options.headers || {})
        }
    });
    if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        if (response.status === 401) {
            token = '';
            sessionStorage.removeItem('bookfinder-console-token');
            $('access-dialog').showModal();
        }
        throw new Error(body.error?.message || body.error || body.detail || '请求失败');
    }
    return response.json();
}

function showError(error) {
    $('error').textContent = error.message || String(error);
}
async function refreshList() {
    const rows = await api('/conversations');
    $('session-count').textContent = rows.length;
    $('conversations').replaceChildren(...rows.map(row => {
        const b = el('button', row.id === current ? 'active' : '', row.title);
        b.onclick = () => select(row.id);
        return b;
    }));
}
async function select(id) {
    current = id;
    events = [];
    lastDebug = 0;
    lastView = '';
    lastItems = '';
    localStorage.setItem('bookfinder-conversation', id);
    await refreshList();
    await poll();
    $('input').focus();
}
async function newChat() {
    const row = await api('/conversations', {
        method: 'POST'
    });
    await select(row.id);
}

function renderMessages(data) {
    const user = data.messages.filter(x => x.kind === 'user').map(x => ({
        seq: x.seq,
        order: 0,
        role: 'user',
        text: x.content
    }));
    const assistant = data.replies.map(x => ({
        seq: x.input_seq,
        order: 1,
        role: 'assistant',
        text: x.content,
        candidates: x.candidates
    }));
    const all = [...user, ...assistant].sort((a, b) => a.seq - b.seq || a.order - b.order);
    const version = JSON.stringify([all, data.items]);
    if (version === lastView) return;
    lastView = version;
    const box = $('messages');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 90;
    if (!all.length) {
        box.replaceChildren(welcome.cloneNode(true));
        delete box.dataset.rendered;
        return;
    }
    box.replaceChildren(...all.map(m => {
        const row = el('article', 'message ' + m.role);
        row.append(el('div', 'avatar', m.role === 'user' ? '我' : '书'));
        const bubble = el('div', 'bubble', m.text);
        if (m.role === 'assistant')
            for (const item of data.items)
                for (const entry of item.candidates) {
                    if (!(m.candidates || []).includes(item.id + ':' + item.revision + ':' + entry.id)) continue;
                    const meta = entry.candidate.metadata;
                    const card = el('div', 'candidate');
                    card.append(el('strong', '', meta.title || '待核对书目'), el('small', '', [meta.edition, ...(meta.volumes || []), meta.format].filter(Boolean).join(' · ')));
                    const b = el('button', '', '确认这本');
                    b.disabled = item.cancelled;
                    b.onclick = () => send('确认候选 ' + entry.id);
                    card.append(b);
                    bubble.append(card);
                }
        row.append(bubble);
        return row;
    }));
    if (atBottom || !box.dataset.rendered) box.scrollTop = box.scrollHeight;
    box.dataset.rendered = '1';
}

function renderDebug() {
    $('metric-model').textContent = events.filter(x => x.event === 'model.started').length;
    $('metric-tools').textContent = events.filter(x => x.event === 'tool.started').length;
    $('metric-errors').textContent = events.filter(x => x.level === 'ERROR').length;
    if (!events.length) {
        $('events').replaceChildren(el('p', 'empty', '发送消息后查看内部执行事件。'));
        return;
    }
    $('events').replaceChildren(...events.slice(-150).reverse().map(x => {
        const row = el('article', 'event' + (x.level === 'ERROR' ? ' error-event' : ''));
        const h = el('div', 'event-header');
        h.append(el('span', '', labels[x.event] || x.event), el('time', '', new Date(x.time).toLocaleTimeString('zh-CN', {
            hour12: false
        })));
        row.append(h);
        const note = [x.tool, x.model, x.elapsed_ms !== undefined ? x.elapsed_ms + ' ms' : null, x.error_type].filter(Boolean).join(' · ');
        if (note) row.append(el('p', '', note));
        const d = el('details');
        d.append(el('summary', '', '查看安全详情'), el('pre', '', JSON.stringify(x, null, 2)));
        row.append(d);
        return row;
    }));
}
async function poll() {
    if (!current || polling) return;
    polling = true;
    const id = current;
    try {
        const d = await api('/conversations/' + id + '?after=' + lastDebug);
        if (current !== id) return;
        $('title').textContent = d.conversation.title;
        $('subtitle').textContent = '会话 ' + id.slice(0, 8) + ' · 每条消息即时接收';
        $('pause').disabled = false;
        $('pause').textContent = d.conversation.paused ? '恢复自动处理' : '暂停自动处理';
        $('pause').dataset.paused = d.conversation.paused;
        $('activity').textContent = d.conversation.paused ? '自动处理已暂停' : d.conversation.last_error ? '执行异常：' + d.conversation.last_error + '，请查看调试日志' : d.running ? '正在处理 · 可以继续补充消息' : '等待新消息';
        $('activity').classList.toggle('busy', d.running);
        renderMessages(d);
        if (d.debug.length) {
            events.push(...d.debug);
            events = events.slice(-600);
            lastDebug = d.debug.at(-1).id;
            renderDebug();
        }
        const itemsVersion = JSON.stringify(d.items);
        if (itemsVersion !== lastItems) {
            lastItems = itemsVersion;
            $('items').replaceChildren(...d.items.map(x => {
                const row = el('article', 'item');
                row.append(el('strong', '', x.expected.title || '按 ISBN 查找'), el('small', '', [x.expected.edition, ...(x.expected.volumes || []), 'v' + x.revision, x.cancelled ? '已停止等待' : '一份找书服务'].filter(Boolean).join(' · ')));
                const details = el('details');
                details.append(el('summary', '', '事项详情'), el('pre', '', JSON.stringify(x, null, 2)));
                row.append(details);
                if (x.selections.length) {
                    const refresh = el('button', 'quiet', '刷新准备状态');
                    const out = el('pre');
                    out.hidden = true;
                    refresh.onclick = async () => {
                        try {
                            const status = await api('/conversations/' + current + '/items/' + x.id + '/status');
                            out.textContent = JSON.stringify(status, null, 2);
                            out.hidden = false;
                            actions.replaceChildren();
                            for (const file of status.downloads.filter(f => f.file_id && f.state === 'SUCCEEDED')) {
                                const share = el('button', 'quiet', '分享文件 ' + file.file_id.slice(0, 8));
                                share.disabled = $('open-share').disabled;
                                share.onclick = () => {
                                    $('share-file-id').value = file.file_id;
                                    $('share-dialog').showModal();
                                };
                                actions.append(share);
                            }
                        } catch (e) {
                            showError(e);
                        }
                    };
                    const actions = el('div');
                    row.append(refresh, out, actions);
                }
                return row;
            }));
        }
    } catch (e) {
        showError(e);
    } finally {
        polling = false;
    }
}
async function send(text) {
    text = text.trim();
    if (!text) return;
    $('error').textContent = '';
    try {
        if (!current) await newChat();
        await api('/conversations/' + current + '/messages', {
            method: 'POST',
            body: JSON.stringify({
                external_id: crypto.randomUUID(),
                content: text
            })
        });
        await poll();
        await refreshList();
    } catch (e) {
        showError(e);
    }
}
$('composer').onsubmit = async e => {
    e.preventDefault();
    const text = $('input').value;
    if (!text.trim()) return;
    $('input').value = '';
    await send(text);
};
$('input').onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        $('composer').requestSubmit();
    }
};
$('new-chat').onclick = () => newChat().catch(showError);
$('quick-new').onclick = () => newChat().catch(showError);
$('history').onclick = async () => {
    try {
        const rows = await api('/conversations');
        $('history-list').replaceChildren(...rows.map(row => {
            const b = el('button', 'quiet', row.title);
            b.onclick = async () => {
                $('history-dialog').close();
                await select(row.id);
            };
            return b;
        }));
        $('history-dialog').showModal();
    } catch (e) {
        showError(e);
    }
};
$('close-history').onclick = () => $('history-dialog').close();
$('toggle-debug').onclick = () => document.body.classList.toggle('show-debug');
$('messages').onclick = e => {
    const prompt = e.target.closest('[data-prompt]');
    if (prompt) {
        $('input').value = prompt.dataset.prompt;
        $('input').focus();
    }
};
$('pause').onclick = async () => {
    try {
        await api('/conversations/' + current + '/mode', {
            method: 'POST',
            body: JSON.stringify({
                paused: $('pause').dataset.paused !== 'true'
            })
        });
        await poll();
    } catch (e) {
        showError(e);
    }
};
for (const name of ['events', 'items']) $('tab-' + name).onclick = () => {
    for (const other of ['events', 'items']) {
        const selected = other === name;
        $('tab-' + other).classList.toggle('selected', selected);
        $('tab-' + other).setAttribute('aria-selected', selected);
        $(other).hidden = !selected;
    }
};
$('access').onclick = () => $('access-dialog').showModal();
$('close-dialog').onclick = () => $('access-dialog').close();
$('access-form').onsubmit = async e => {
    e.preventDefault();
    token = $('console-token').value;
    $('console-token').value = '';
    try {
        await exchangeSession();
        $('access-dialog').close();
        await boot();
    } catch (error) {
        token = '';
        showError(error);
    }
};
async function exchangeSession() {
    await api('/auth/session', {method: 'POST'});
    token = '';
    sessionStorage.removeItem('bookfinder-console-token');
}
$('logout').onclick = async () => {
    try {
        await api('/auth/session', {method: 'DELETE'});
        token = '';
        sessionStorage.removeItem('bookfinder-console-token');
        // 重新载入以清除当前页面中已经显示的会话和内部调试信息。
        location.reload();
    } catch (error) { showError(error); }
};
async function boot() {
    try {
        if (token) await exchangeSession();
        const status = await api('/status');
        $('connection').textContent = '服务已连接';
        $('connection').classList.add('ok');
        $('model').textContent = status.model;
        $('open-share').disabled = !status.bdpan_enabled;
        $('error').textContent = '';
        await refreshList();
        const id = localStorage.getItem('bookfinder-conversation');
        if (id) await select(id);
    } catch (e) {
        $('connection').textContent = '连接未就绪';
        $('connection').classList.remove('ok');
        showError(e);
    }
}
$('open-share').onclick = () => $('share-dialog').showModal();
$('close-share').onclick = () => $('share-dialog').close();
$('share-form').onsubmit = async e => {
    e.preventDefault();
    const output = $('share-result');
    const button = $('create-share');
    output.textContent = '正在准备网盘文件与分享，请稍候…';
    button.disabled = true;
    try {
        const result = await api('/files/' + encodeURIComponent($('share-file-id').value.trim()) + '/share', {
            method: 'POST', body: JSON.stringify({period: Number($('share-period').value)})
        });
        const link = el('a', '', '打开分享链接');
        link.href = result.share_url;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        output.replaceChildren(link, el('p', '', '提取码：' + (result.extraction_code || '无') + ' · 有效期至 ' + new Date(result.expires_at).toLocaleString()),
            el('p', '', (result.reused ? '复用了已有分享。' : '已创建分享。') + '仅供店主检查，尚未发送给客户。'));
        if (result.file_name) output.prepend(el('p', '', result.file_name));
    } catch (error) {
        output.textContent = error.message;
    } finally {
        button.disabled = false;
    }
};
boot();
setInterval(poll, 900);
