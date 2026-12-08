const $ = id => document.getElementById(id);
const selectionKey = 'bookfinder-web-conversation';
const welcome = $('messages').firstElementChild.cloneNode(true);
const supportedImages = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/gif']);
let current = null, managing = null, connected = false;
let attachments = [], sending = false, pendingMessage = null, polling = false, rendered = '';

function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

function showError(error, target = 'error') {
    const box = $(target);
    box.textContent = error?.message || '';
    box.hidden = !error;
}

async function api(path, options = {}) {
    let response;
    try {
        response = await fetch('/api' + path, {
            ...options,
            headers: {
                'Content-Type': 'application/json',
                ...options.headers
            }
        });
    } catch {
        throw new Error('网络连接中断，待发送内容已保留。');
    }
    let data;
    try { data = JSON.parse(await response.text()); } catch { data = null; }
    if (!response.ok) {
        const message = data?.error || data?.detail;
        const error = new Error(typeof message === 'string' ? message :
            response.status === 413 ? '图片单张最多 10MB。' : '请求失败（HTTP ' + response.status + '），请稍后再试。');
        error.status = response.status;
        throw error;
    }
    if (!data || typeof data !== 'object') throw new Error('服务返回了空响应或无效数据。');
    return data;
}

function sidebar(open) {
    document.body.classList.toggle('sidebar-open', open);
    $('toggle-sidebar').setAttribute('aria-expanded', String(open));
}

async function refreshList() {
    const rows = await api('/conversations');
    $('conversations').replaceChildren(...rows.map(row => {
        const wrapper = element('div', 'conversation-row' + (row.id === current ? ' active' : ''));
        const label = element('button', 'conversation-title', row.title);
        if (row.id === current) label.setAttribute('aria-current', 'true');
        label.onclick = () => select(row.id).catch(showError);
        const more = element('button', 'quiet', '⋯');
        more.setAttribute('aria-label', '管理对话：' + row.title);
        more.onclick = () => {
            managing = row.id;
            $('conversation-title').value = row.title;
            showError(null, 'manage-error');
            $('manage-dialog').showModal();
        };
        wrapper.append(label, more);
        return wrapper;
    }));
    return rows;
}

function setCurrent(id) {
    current = id;
    pendingMessage = null;
    for (const image of attachments) URL.revokeObjectURL(image.preview);
    attachments = [];
    renderAttachments();
    rendered = '';
    $('input').value = '';
    $('title').textContent = '新对话';
    $('activity').hidden = $('resume').hidden = true;
    $('messages').replaceChildren(welcome.cloneNode(true));
    if (id) localStorage.setItem(selectionKey, id);
    else localStorage.removeItem(selectionKey);
    showError(null);
    sidebar(false);
}

async function select(id) {
    if (id !== current) setCurrent(id);
    await refreshList();
    await poll();
    $('input').focus({preventScroll: true});
}

function addReplyText(bubble, text, assistant) {
    // 来源地址由服务器附加，渲染时仍按纯文字和安全的 HTTPS 链接处理。
    for (const [index, line] of text.split('\n').entries()) {
        if (index) bubble.append('\n');
        const url = assistant && /^https:\/\/[^\s\\]+$/.test(line) ? URL.parse(line) : null;
        if (!url || url.username || url.password) {
            bubble.append(line);
            continue;
        }
        const link = element('a', '', '打开来源 · ' + url.hostname);
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        bubble.append(link);
    }
}

function renderMessages(data, cid) {
    const user = data.messages.map(message => ({
        seq: message.seq, assistant: false, text: message.content,
        images: (message.media_ids || []).map(id => ({id}))
    }));
    const replies = data.replies.map(reply => ({
        seq: reply.input_seq, assistant: true, text: reply.content, images: reply.images || []
    }));
    const all = [...user, ...replies].sort((a, b) => a.seq - b.seq || a.assistant - b.assistant);
    const key = JSON.stringify(all);
    if (key === rendered) return;
    const box = $('messages');
    const previousTop = box.scrollTop;
    const bottom = !rendered || box.scrollHeight - previousTop - box.clientHeight < 90;
    let followedTop;
    rendered = key;
    if (!all.length) {
        box.replaceChildren(welcome.cloneNode(true));
        return;
    }
    box.replaceChildren(...all.map(message => {
        const row = element('article', 'message ' + (message.assistant ? 'assistant' : 'user'));
        if (message.assistant) row.append(element('span', 'avatar', '书'));
        const bubble = element('div', 'bubble');
        addReplyText(bubble, message.text, message.assistant);
        for (const image of message.images) {
            const img = element('img', 'chat-image');
            img.src = '/api/conversations/' + cid + '/images/' + encodeURIComponent(image.id);
            img.alt = message.assistant ? '书籍页面' : '你发送的图片';
            const link = element('a');
            link.href = img.src;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            link.append(img);
            bubble.append(link);
            if (bottom) img.addEventListener('load', () => {
                // 图片加载后继续跟随最新消息，前提是用户没有主动往上翻。
                if (img.isConnected && box.scrollTop >= followedTop - 1) {
                    box.scrollTop = box.scrollHeight;
                    followedTop = box.scrollTop;
                }
            }, {once: true});
        }
        row.append(bubble);
        return row;
    }));
    box.scrollTop = bottom ? box.scrollHeight : previousTop;
    followedTop = box.scrollTop;
}

async function poll() {
    if (!connected || !current || polling) return;
    const cid = current;
    polling = true;
    try {
        const data = await api('/conversations/' + cid);
        if (current !== cid) return;
        $('title').textContent = data.conversation.title;
        $('resume').hidden = !data.conversation.paused;
        const message = data.conversation.paused ? '此对话已暂停。' :
            data.running ? '正在处理…' :
            data.conversation.has_error ? '这次处理遇到问题，可以继续发送消息。' : '';
        $('activity').textContent = message;
        $('activity').hidden = !message;
        renderMessages(data, cid);
    } catch (error) {
        if (current !== cid) return;
        if (error.status === 404) setCurrent(null);
        else showError(error);
    } finally {
        polling = false;
    }
}

function renderAttachments() {
    const box = $('attachments');
    box.hidden = attachments.length === 0;
    box.replaceChildren(...attachments.map(image => {
        const entry = element('div', 'attachment');
        const thumb = element('img');
        thumb.src = image.preview;
        thumb.alt = '待发送图片';
        const remove = element('button', '', '×');
        remove.type = 'button';
        remove.setAttribute('aria-label', '移除图片');
        remove.onclick = () => {
            attachments = attachments.filter(item => item !== image);
            URL.revokeObjectURL(image.preview);
            renderAttachments();
        };
        entry.append(thumb, remove);
        return entry;
    }));
}

function addImages(files) {
    showError(null);
    for (const file of files) {
        if (!supportedImages.has(file.type)) {
            showError(new Error('请选择 JPEG、PNG、WebP 或 GIF 图片。'));
            continue;
        }
        if (file.size > 10 * 1024 * 1024) {
            showError(new Error('图片单张最多 10 MB。'));
            continue;
        }
        if (attachments.length >= 4) {
            showError(new Error('一条消息最多发 4 张图片。'));
            break;
        }
        attachments.push({file, id: crypto.randomUUID(), preview: URL.createObjectURL(file)});
    }
    renderAttachments();
}

async function send() {
    const text = $('input').value.trim();
    if (sending || (!text && !attachments.length)) return;
    const images = [...attachments], selection = current;
    sending = $('send').disabled = true;
    showError(null);
    try {
        let cid = selection;
        if (!cid) {
            const row = await api('/conversations', {method: 'POST'});
            if (current !== selection) return;
            cid = current = row.id;
            localStorage.setItem(selectionKey, cid);
        }
        const signature = JSON.stringify([cid, text, images.map(image => image.id)]);
        if (pendingMessage?.signature !== signature) {
            pendingMessage = {signature, id: crypto.randomUUID()};
        }
        const externalId = pendingMessage.id, mediaIds = [];
        for (const image of images) {
            if (image.cid !== cid) {
                const result = await api('/conversations/' + cid + '/images', {
                    method: 'POST', headers: {'Content-Type': image.file.type}, body: image.file
                });
                image.mediaId = result.id;
                image.cid = cid;
            }
            mediaIds.push(image.mediaId);
        }
        await api('/conversations/' + cid + '/messages', {
            method: 'POST',
            body: JSON.stringify({external_id: externalId, content: text, media_ids: mediaIds})
        });
        if (current === cid) {
            pendingMessage = null;
            if ($('input').value.trim() === text) $('input').value = '';
            attachments = attachments.filter(image => !images.includes(image));
            for (const image of images) URL.revokeObjectURL(image.preview);
            renderAttachments();
            await poll();
        }
        await refreshList();
    } catch (error) {
        showError(error);
    } finally {
        sending = $('send').disabled = false;
    }
}

$('composer').onsubmit = event => { event.preventDefault(); void send(); };
$('choose-images').onclick = () => $('image-files').click();
$('image-files').onchange = event => { addImages(event.target.files); event.target.value = ''; };
$('composer').ondragover = event => event.preventDefault();
$('composer').ondrop = event => { event.preventDefault(); addImages(event.dataTransfer.files); };
$('input').onpaste = event => {
    if (event.clipboardData.files.length) { event.preventDefault(); addImages(event.clipboardData.files); }
};
$('input').onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        $('composer').requestSubmit();
    }
};
$('new-chat').onclick = () => {
    setCurrent(null);
    refreshList().catch(showError);
    $('input').focus({preventScroll: true});
};
$('messages').onclick = event => {
    const target = event.target.closest('[data-prompt]');
    if (target) { $('input').value = target.dataset.prompt; $('input').focus({preventScroll: true}); }
    sidebar(false);
};
$('toggle-sidebar').onclick = () => sidebar(!document.body.classList.contains('sidebar-open'));
document.addEventListener('keydown', event => { if (event.key === 'Escape') sidebar(false); });
$('resume').onclick = async () => {
    try {
        await api('/conversations/' + current + '/mode', {method: 'POST', body: '{"paused":false}'});
        await poll();
    } catch (error) { showError(error); }
};

$('close-manage').onclick = () => $('manage-dialog').close();
$('manage-form').onsubmit = async event => {
    event.preventDefault();
    try {
        await api('/conversations/' + managing, {
            method: 'PATCH', body: JSON.stringify({title: $('conversation-title').value})
        });
        $('manage-dialog').close();
        await refreshList();
        await poll();
    } catch (error) { showError(error, 'manage-error'); }
};
$('archive-conversation').onclick = async () => {
    try {
        await api('/conversations/' + managing, {method: 'DELETE'});
        if (managing === current) setCurrent(null);
        $('manage-dialog').close();
        await refreshList();
    } catch (error) { showError(error, 'manage-error'); }
};
$('history').onclick = async () => {
    try {
        const rows = await api('/conversations?deleted=true');
        $('history-list').replaceChildren(...rows.map(row => {
            const entry = element('div', 'history-row');
            const restore = element('button', 'quiet', '恢复');
            restore.onclick = async () => {
                try {
                    await api('/conversations/' + row.id + '/restore', {method: 'POST'});
                    $('history-dialog').close();
                    await select(row.id);
                } catch (error) { $('history-dialog').close(); showError(error); }
            };
            entry.append(element('span', '', row.title), restore);
            return entry;
        }));
        if (!rows.length) $('history-list').append(element('p', '', '没有已删除的对话。'));
        $('history-dialog').showModal();
    } catch (error) { showError(error); }
};
$('close-history').onclick = () => $('history-dialog').close();

async function boot() {
    try {
        await api('/status');
        connected = true;
        const rows = await refreshList();
        const id = localStorage.getItem(selectionKey);
        if (rows.some(row => row.id === id)) await select(id);
    } catch (error) {
        showError(error);
    }
}
void boot();
setInterval(poll, 1100);
