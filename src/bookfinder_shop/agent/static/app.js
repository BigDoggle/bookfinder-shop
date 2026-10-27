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
let attachments = [], sending = false, pendingMessage = null;
let managing = null, paying = null, simulatedPayment = false, lastShopping = '', lastPay = '';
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
    'reply.validation_rejected': '回复引用校验未通过',
    'media.uploaded': '图片已接收',
    'media.model_attached': '已向模型提供图片',
    'reply.superseded': '旧回复已拦截',
    'result.enqueued': '后台结果到达',
    'conversation.mode_changed': '自动处理模式变更',
    'conversation.renamed': '会话已重命名',
    'conversation.deleted': '会话已移至已删除',
    'conversation.restored': '会话已恢复（暂停中）',
    'checkout.ready': '资源与分享已就绪',
    'checkout.failed': '分享准备遇到异常',
    'checkout.simulated_paid': '店主确认模拟付款',
    'checkout.delivered': '分享已写入客户消息',
    'checkout.delivery_failed': '分享发送前核验失败'
};

function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
}
async function api(path, options = {}) {
    let response;
    try { response = await fetch('/api' + path, {
        ...options,
        headers: {
            'Content-Type': 'application/json',
            ...(token ? {
                'Authorization': 'Bearer ' + token
            } : {}),
            ...(options.headers || {})
        }
    }); } catch {
        throw new Error('网络连接中断，请稍后重试；待发送内容已保留');
    }
    // 代理可能返回空正文或 HTML，不能无条件按 JSON 解析并掩盖真正的 HTTP 错误。
    let body;
    try { body = JSON.parse(await response.text()); } catch { body = null; }
    if (!response.ok) {
        if (response.status === 401) {
            token = '';
            sessionStorage.removeItem('bookfinder-console-token');
            $('access-dialog').showModal();
        }
        const detail = body?.error?.message || body?.error || body?.detail;
        throw new Error(typeof detail === 'string' ? detail : response.status === 413
            ? '请求内容过大，图片单张最多10MB；请缩小后重试'
            : '请求失败（HTTP ' + response.status + '），请稍后重试');
    }
    if (!body || typeof body !== 'object') throw new Error('服务器返回了空响应或无效数据，请稍后重试');
    return body;
}

function showError(error) {
    $('error').textContent = error.message || String(error);
}
async function refreshList() {
    const rows = await api('/conversations');
    $('session-count').textContent = rows.length;
    $('conversations').replaceChildren(...rows.map(row => {
        const wrapper = el('div', 'conversation-row');
        const b = el('button', row.id === current ? 'active' : '', row.title);
        b.onclick = () => select(row.id);
        const more = el('button', 'quiet manage-conversation', '⋯');
        more.setAttribute('aria-label', '管理会话：' + row.title);
        more.onclick = () => openManage(row);
        wrapper.append(b, more);
        return wrapper;
    }));
}
async function select(id) {
    clearAttachments();
    current = id;
    events = [];
    lastDebug = 0;
    lastView = '';
    lastItems = '';
    lastShopping = '';
    lastPay = '';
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
        text: x.content,
        images: (x.media_ids || []).map(id => ({id}))
    }));
    const assistant = data.replies.map(x => ({
        seq: x.input_seq,
        order: 1,
        role: 'assistant',
        text: x.content,
        images: x.images || []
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
        for (const media of m.images || []) {
            const img = el('img', 'chat-image');
            img.src = '/api/conversations/' + current + '/images/' + encodeURIComponent(media.id);
            img.alt = m.role === 'user' ? '用户发送的图片' : '书籍图片';
            img.loading = 'lazy';
            img.addEventListener('load', () => { if (atBottom) box.scrollTop = box.scrollHeight; }, {once: true});
            const link = el('a'); link.href = img.src; link.target = '_blank'; link.rel = 'noopener noreferrer';
            link.append(img); bubble.append(link);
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
        renderShopping(d.checkouts || [], id);
        renderPayAction(d.checkouts || [], id);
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
function clearAttachments() {
    for (const x of attachments) URL.revokeObjectURL(x.preview);
    attachments = [];
    renderAttachments();
}
function renderAttachments() {
    $('attachments').replaceChildren(...attachments.map(x => {
        const row = el('div', 'attachment');
        const img = el('img'); img.src = x.preview; img.alt = '待发送图片';
        const remove = el('button', 'quiet', '移除'); remove.type = 'button';
        remove.onclick = () => { attachments = attachments.filter(y => y !== x); URL.revokeObjectURL(x.preview); renderAttachments(); };
        row.append(img, remove); return row;
    }));
}
function addImages(files) {
    for (const file of files) {
        if (!file.type.startsWith('image/')) continue;
        if (attachments.length >= 4) { showError(new Error('每条消息最多4张图片')); break; }
        if (file.size > 10 * 1024 * 1024) { showError(new Error('每张图片不能超过10MB')); continue; }
        attachments.push({file, localId: crypto.randomUUID(), preview: URL.createObjectURL(file)});
    }
    renderAttachments();
}
async function send(text) {
    text = text.trim();
    if (sending || (!text && !attachments.length)) return;
    // 先创建会话，再固定本次附件；切换会话不把图片错发给其他会话。
    if (!current) {
        const row = await api('/conversations', {method: 'POST'});
        current = row.id; await refreshList();
        localStorage.setItem('bookfinder-conversation', current);
    }
    const cid = current, pending = [...attachments];
    const signature = JSON.stringify([cid, text, pending.map(x => x.localId)]);
    if (!pendingMessage || pendingMessage.signature !== signature) pendingMessage = {signature, id: crypto.randomUUID()};
    const externalId = pendingMessage.id;
    sending = true; $('send').disabled = true; $('error').textContent = '';
    try {
        const mediaIds = [];
        for (const image of pending) {
            if (!image.mediaId || image.cid !== cid) {
                const result = await api('/conversations/' + cid + '/images', {
                    method: 'POST', headers: {'Content-Type': image.file.type}, body: image.file
                });
                if (!result.id) throw new Error('图片上传返回无效，请稍后重试');
                image.mediaId = result.id; image.cid = cid;
            }
            mediaIds.push(image.mediaId);
        }
        await api('/conversations/' + cid + '/messages', {
            method: 'POST', body: JSON.stringify({external_id: externalId, content: text, media_ids: mediaIds})
        });
        pendingMessage = null;
        if (current === cid) {
            if ($('input').value.trim() === text) $('input').value = '';
            attachments = attachments.filter(x => !pending.includes(x));
            for (const x of pending) URL.revokeObjectURL(x.preview);
            renderAttachments(); await poll();
        }
        await refreshList();
    } catch (e) { showError(e); }
    finally { sending = false; $('send').disabled = false; }
}
$('composer').onsubmit = async e => {
    e.preventDefault();
    try { await send($('input').value); } catch (e) { showError(e); }
};
$('choose-images').onclick = () => $('image-files').click();
$('image-files').onchange = e => { addImages(e.target.files); e.target.value = ''; };
$('input').addEventListener('paste', e => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); addImages(files); }
});
$('composer').addEventListener('dragover', e => e.preventDefault());
$('composer').addEventListener('drop', e => { e.preventDefault(); addImages(e.dataTransfer.files); });
$('input').onkeydown = e => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        $('composer').requestSubmit();
    }
};
$('new-chat').onclick = () => newChat().catch(showError);
$('quick-new').onclick = () => newChat().catch(showError);
async function showHistory(deleted = false) {
    try {
        const rows = await api('/conversations' + (deleted ? '?deleted=true' : ''));
        $('history-list').replaceChildren(...rows.map(row => {
            const wrapper = el('div', 'history-row');
            if (deleted) {
                const restore = el('button', 'quiet', '恢复');
                restore.onclick = async () => {
                    try {
                        await api('/conversations/' + row.id + '/restore', {method: 'POST'});
                        $('history-dialog').close(); await select(row.id);
                    } catch (error) { showError(error); }
                };
                wrapper.append(el('span', '', row.title), restore);
                return wrapper;
            }
            const b = el('button', 'quiet', row.title);
            b.onclick = async () => {
                $('history-dialog').close();
                await select(row.id);
            };
            const more = el('button', 'quiet', '管理');
            more.onclick = () => { $('history-dialog').close(); openManage(row); };
            wrapper.append(b, more); return wrapper;
        }));
        if (!rows.length) $('history-list').append(el('p', '', deleted ? '暂无已删除会话' : '暂无会话'));
        if (!$('history-dialog').open) $('history-dialog').showModal();
    } catch (e) {
        showError(e);
    }
}
$('history').onclick = () => showHistory();
$('history-active').onclick = () => showHistory();
$('history-deleted').onclick = () => showHistory(true);
$('close-history').onclick = () => $('history-dialog').close();

function openManage(row) {
    managing = row.id; $('conversation-title').value = row.title;
    $('manage-dialog').showModal();
}
$('close-manage').onclick = () => $('manage-dialog').close();
$('manage-form').onsubmit = async event => {
    event.preventDefault();
    const id = managing;
    try {
        await api('/conversations/' + id, {method: 'PATCH', body: JSON.stringify({title: $('conversation-title').value})});
        $('manage-dialog').close(); await refreshList(); await poll();
    } catch (error) { showError(error); }
};
$('archive-conversation').onclick = async () => {
    const id = managing;
    try {
        await api('/conversations/' + id, {method: 'DELETE'});
        $('manage-dialog').close();
        if (current === id) {
            current = null; localStorage.removeItem('bookfinder-conversation');
            clearAttachments(); pendingMessage = null; $('input').value = '';
            $('messages').replaceChildren(welcome.cloneNode(true));
            delete $('messages').dataset.rendered;
            lastView = ''; lastItems = ''; lastDebug = 0; events = []; renderDebug();
            $('items').replaceChildren(); $('shopping').replaceChildren();
            lastPay = ''; $('pay-action').hidden = true; $('pay-action').replaceChildren();
            $('title').textContent = '开始一次找书对话'; $('subtitle').textContent = '已移至已删除，可从历史中恢复';
            $('activity').textContent = '等待输入'; $('pause').disabled = true;
        }
        await refreshList();
    } catch (error) { showError(error); }
};

function openPayment(checkout, cid) {
    paying = {cid, id: checkout.id};
    $('payment-note').textContent = (checkout.title || '图书') + '，一份找书服务（上下册合计一份）。';
    $('payment-dialog').showModal();
}

function renderPayAction(checkouts, cid) {
    const due = simulatedPayment ? checkouts.filter(x => x.stage === 'awaiting_payment') : [];
    const version = JSON.stringify([cid, due]);
    if (version === lastPay) return;
    lastPay = version;
    const box = $('pay-action');
    box.replaceChildren();
    if (!due.length) {
        box.hidden = true;
        return;
    }
    box.hidden = false;
    const checkout = due[0];
    box.append(el('p', '', (checkout.title || '这本书') + '已确认，点击按钮模拟付款。'));
    const pay = el('button', '', '模拟付款');
    pay.onclick = () => openPayment(checkout, cid);
    box.append(pay);
}

function renderShopping(checkouts, cid) {
    // 无状态变化时保留按钮 DOM，避免后台轮询恰好替换正在点击的控件。
    const version = JSON.stringify([cid, simulatedPayment, checkouts]);
    if (version === lastShopping) return;
    lastShopping = version;
    const panel = $('shopping');
    panel.replaceChildren(el('strong', '', '购物流程 · 仅店主调试'));
    panel.append(el('p', '', simulatedPayment ? '模拟付款已启用，不能作为真实平台收款。' : '模拟付款未启用；需显式配置后才能测试交付。'));
    if (!checkouts.length) panel.append(el('p', '', '确认版本并通过内容验收后，自动准备网盘分享。'));
    const stages = {preparing: '准备分享中', awaiting_payment: '待付款', paid: '模拟付款已确认，待发送', delivered: '已发送', blocked: '准备失败，请查看错误码'};
    for (const checkout of checkouts) {
        const row = el('div', 'checkout');
        row.append(el('p', '', (checkout.title || '图书') + ' · 数量1 · ' + stages[checkout.stage]));
        if (checkout.last_error) row.append(el('small', '', '错误码：' + checkout.last_error));
        if (checkout.stage === 'awaiting_payment') {
            const pay = el('button', 'quiet', '模拟付款成功'); pay.disabled = !simulatedPayment;
            pay.onclick = () => openPayment(checkout, cid);
            row.append(pay);
        }
        panel.append(row);
    }
}
$('close-payment').onclick = () => $('payment-dialog').close();
$('payment-form').onsubmit = async event => {
    event.preventDefault(); const target = paying;
    $('confirm-payment').disabled = true;
    try {
        await api('/conversations/' + target.cid + '/checkouts/' + target.id + '/simulate-payment', {method: 'POST'});
        $('payment-dialog').close(); await poll();
    } catch (error) { showError(error); }
    finally { $('confirm-payment').disabled = false; }
};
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
        simulatedPayment = status.simulated_payment_enabled;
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
