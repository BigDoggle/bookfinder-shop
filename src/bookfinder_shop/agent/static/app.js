const $ = id => document.getElementById(id);
const selectionKey = 'bookfinder-web-conversation';
const narrow = matchMedia('(max-width: 760px)');
const reduced = matchMedia('(prefers-reduced-motion: reduce)');
const taskHover = matchMedia('(hover: hover)');
const workspace = $('workspace');
const scrollbox = $('messages');
const messageList = $('message-list');
const imagePreview = $('image-preview'), previewPhoto = $('preview-photo'), previewZoom = $('preview-zoom');
const conversationMenu = $('conversation-menu');
const tooltip = $('button-tooltip');
const activeTasks = $('active-tasks'), completedTasks = $('completed-list');
const taskGroups = [[$('active-group'), activeTasks], [$('ended-group'), completedTasks]].map(([section, list]) => ({
    section, list, hovered: false
}));
const supportedImages = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/gif']);
const introductions = ['想找什么书？', '手边有 ISBN 吗？', '从一张封面开始。', '记得哪个版本？'];
const taskStates = {
    active: ['Working', '执行中'], waiting: ['Waiting', '待继续'], done: ['Done', '已完成'],
    closed: ['Closed', '已停止'], unavailable: ['Unavailable', '暂不可用']
};
const assistantPhases = {thinking: '思考中', working: '工作中'};
const assistantFace = BookfinderMark.attach($('assistant-face'));
const brand = $('brand');
const brandFace = BookfinderMark.attach($('brand-face'));
brand.addEventListener('pointerenter', event => {
    if (event.pointerType === 'mouse') brandFace.setFacing('mirrored');
});
brand.addEventListener('pointerleave', event => {
    if (event.pointerType === 'mouse') brandFace.setFacing('original');
});

let current = null, connected = false, viewVersion = 0;
let conversationAction = null, tooltipAnchor = null, tooltipTimer;
let listVersion = 0, pendingHistoryTitles = false;
let skeletonTimer;
let previewOrigin = null;
let attachments = [], sending = false, pendingMessage = null, polling = null;
let following = true, showingMessages = false, justSent = null, messageSignature = '', listSignature = '';
let historyPinned = false, historyTimer, taskPanelDismissed = false;
let introIndex = 0, introLength = 0, introTimer, introPaused = false;
const messageNodes = new Map();
const taskNodes = new Map();
const taskMoves = new Map();
const taskResize = new ResizeObserver(entries => {
    for (const {target, borderBoxSize} of entries) {
        const height = borderBoxSize?.[0]?.blockSize ?? target.offsetHeight;
        target.style.setProperty('--pile-card-height', height + 'px');
    }
    taskGroups.forEach(measureTaskPile);
});

function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
}

function icon(name) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(ns, 'use');
    use.setAttribute('href', '#icon-' + name);
    svg.append(use);
    return svg;
}

function showError(error, target = 'error') {
    const box = $(target);
    box.textContent = error?.message || '';
    box.hidden = !error;
}

function positionPopup(popup, control, placement) {
    // 菜单和提示浮在滚动容器之外，按按钮位置对齐并限制在可见视口内。
    const anchor = control.getBoundingClientRect();
    const {offsetWidth: width, offsetHeight: height} = popup;
    const viewport = window.visualViewport;
    const left = (viewport?.offsetLeft ?? 0) + 8;
    const top = (viewport?.offsetTop ?? 0) + 8;
    const right = left + (viewport?.width ?? window.innerWidth) - 16;
    const bottom = top + (viewport?.height ?? window.innerHeight) - 16;
    const gap = 7;
    let x, y, side;
    if (placement === 'right') {
        side = anchor.right + gap + width <= right ? 'right' : 'left';
        x = side === 'right' ? anchor.right + gap : anchor.left - gap - width;
        y = anchor.top + (anchor.height - height) / 2;
    } else {
        const above = anchor.top - gap - height;
        const below = anchor.bottom + gap;
        const isMenu = placement === 'menu';
        const fitsBelow = below + height <= bottom;
        side = (fitsBelow && isMenu) || above < top ? 'below' : 'above';
        x = isMenu ? anchor.right - width : anchor.left + (anchor.width - width) / 2;
        y = side === 'below' ? below : above;
    }
    popup.dataset.placement = side;
    popup.style.left = Math.round(Math.max(left, Math.min(x, right - width))) + 'px';
    popup.style.top = Math.round(Math.max(top, Math.min(y, bottom - height))) + 'px';
}

function tooltipControl(node) {
    const control = node instanceof Element ? node.closest('[data-tooltip], button[aria-label]') : null;
    // 控件可以保留读屏名称，同时明确关闭视觉提示。
    return control && !control.matches(':disabled, [data-no-tooltip]') && !control.closest('.task-card') ? control : null;
}

function hideTooltip() {
    clearTimeout(tooltipTimer);
    tooltipAnchor = null;
    tooltip.removeAttribute('data-visible');
}

function queueTooltip(control) {
    if (control === tooltipAnchor) return;
    hideTooltip();
    if (!control || control === conversationAction?.trigger) return;
    tooltipAnchor = control;
    tooltipTimer = setTimeout(() => {
        if (!control.isConnected || !control.getClientRects().length || control.closest('[inert]') || control.matches(':disabled')) {
            hideTooltip();
            return;
        }
        tooltip.textContent = control.dataset.tooltip ?? control.getAttribute('aria-label');
        positionPopup(tooltip, control, control.closest('.rail') ? 'right' : 'above');
        tooltip.setAttribute('data-visible', '');
    }, 220);
}

async function api(path, options = {}) {
    let response;
    try {
        response = await fetch('/api' + path, {
            ...options,
            headers: {'Content-Type': 'application/json', ...options.headers}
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

function sidebar(open, pinned = false) {
    const wasOpen = workspace.classList.contains('history-open');
    clearTimeout(historyTimer);
    if (open && narrow.matches) setTaskPanel(false);
    historyPinned = open && pinned;
    if (!open) {
        const focusedInside = $('sidebar').contains(document.activeElement) || conversationMenu.contains(document.activeElement);
        closeConversationMenu();
        if (focusedInside) $('toggle-sidebar').focus();
    }
    workspace.classList.toggle('history-open', open);
    $('sidebar').inert = !open;
    $('toggle-sidebar').setAttribute('aria-expanded', String(open));
    updateOverlay();
    // 其他浏览器也可以新建或管理共享对话，打开历史时重新读取目录。
    if (open && !wasOpen && connected) refreshList().catch(showError);
}

function setTaskPanel(open, manual = false) {
    open = open && !$('chat').classList.contains('is-empty');
    if (open && narrow.matches) sidebar(false);
    const corner = $('task-panel-toggle');
    const restoreFocus = !open && ($('tasks').contains(document.activeElement) || document.activeElement === corner);
    if (!open) for (const node of taskMoves.keys()) stopTaskMove(node);
    workspace.classList.toggle('tasks-open', open);
    $('tasks').inert = !open;
    $('toggle-tasks').setAttribute('aria-expanded', String(open));
    corner.setAttribute('aria-expanded', String(open));
    corner.setAttribute('aria-label', open ? '收起任务' : '展开任务');
    if (restoreFocus) {
        (corner.getClientRects().length ? corner : $('toggle-tasks')).focus({preventScroll:true});
    }
    if (manual && !narrow.matches) taskPanelDismissed = !open;
    const indicator = $('assistant-status');
    const slot = $(open ? 'task-assistant-slot' : 'chat-assistant-slot');
    if (indicator.parentElement !== slot) slot.append(indicator);
    updateOverlay();
}

function setAssistantPhase(phase) {
    const indicator = $('assistant-status');
    if (indicator.dataset.phase === phase) return;
    indicator.dataset.phase = phase;
    const text = assistantPhases[phase];
    indicator.hidden = !text;
    $('assistant-phase').replaceChildren(text ? element('span', 'assistant-phase-in', text) : '');
    assistantFace.setFacing(phase === 'working' ? 'mirrored' : 'original');
}

function updateOverlay() {
    $('chat').inert = narrow.matches &&
        (workspace.classList.contains('history-open') || workspace.classList.contains('tasks-open'));
}

function closeDrawers() {
    sidebar(false);
    if (narrow.matches) setTaskPanel(false);
}

function closeConversationMenu(restoreFocus = false) {
    if (!conversationAction) return;
    const {trigger} = conversationAction;
    conversationAction = null;
    conversationMenu.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus && trigger.isConnected) trigger.focus({preventScroll: true});
}

function positionConversationMenu() {
    if (!conversationAction) return;
    const {trigger} = conversationAction;
    const anchor = trigger.getBoundingClientRect();
    const list = $('conversations').getBoundingClientRect();
    if (!trigger.isConnected || anchor.bottom <= list.top || anchor.top >= list.bottom) {
        closeConversationMenu();
        return;
    }
    positionPopup(conversationMenu, trigger, 'menu');
}

function setConversationMenuBusy(busy) {
    conversationMenu.setAttribute('aria-busy', String(busy));
    for (const button of conversationMenu.querySelectorAll('button')) button.disabled = busy;
    $('conversation-title').readOnly = busy;
}

function showConversationActions(renaming) {
    $('conversation-actions').hidden = renaming;
    $('rename-form').hidden = !renaming;
    conversationMenu.classList.toggle('is-renaming', renaming);
    showError(null, 'conversation-menu-error');
    positionConversationMenu();
    const control = $(renaming ? 'conversation-title' : 'rename-conversation');
    control.focus({preventScroll: true});
    if (renaming) control.select();
}

function openConversationMenu(id, title, trigger) {
    if (conversationAction?.trigger === trigger) {
        closeConversationMenu(true);
        return;
    }
    clearTimeout(historyTimer);
    hideTooltip();
    closeConversationMenu();
    conversationAction = {id, title, trigger, pending: false};
    conversationMenu.hidden = false;
    trigger.setAttribute('aria-expanded', 'true');
    $('conversation-title').value = title;
    setConversationMenuBusy(false);
    showConversationActions(false);
}

function updateHistoryTitle(wrapper, title) {
    if (!wrapper) return;
    const label = wrapper.firstElementChild, more = wrapper.lastElementChild;
    const previous = label.firstElementChild;
    if (previous?.textContent === title) return;
    const next = element('span', '', title);
    label.replaceChildren(next);
    more.setAttribute('aria-label', '管理对话：' + title);
    // 只替换文字，按钮、焦点和用户正在编辑的名称保持不动。
    if (conversationAction?.id === wrapper.dataset.cid) {
        conversationAction.title = title;
        if ($('rename-form').hidden) $('conversation-title').value = title;
    }
    if (previous && !reduced.matches && workspace.classList.contains('history-open')) {
        previous.setAttribute('aria-hidden', 'true');
        label.append(previous);
        previous.animate({opacity: [1, 0]}, {duration: 150, fill: 'forwards'}).onfinish = () => previous.remove();
        next.animate({opacity: [0, 1]}, {duration: 180, easing: 'ease-out'});
    }
}

async function refreshList() {
    const version = ++listVersion;
    const rows = await api('/conversations');
    if (version !== listVersion) return rows;
    pendingHistoryTitles = rows.some(row => row.id !== current && row.title_pending);
    const list = $('conversations');
    const key = JSON.stringify([current, rows.map(row => row.id)]);
    if (key === listSignature) {
        rows.forEach((row, index) => updateHistoryTitle(list.children[index], row.title));
        return rows;
    }
    listSignature = key;
    list.replaceChildren(...rows.map(row => {
        const wrapper = element('div', 'conversation-row' + (row.id === current ? ' active' : ''));
        wrapper.dataset.cid = row.id;
        const label = element('button', 'conversation-title');
        if (row.id === current) label.setAttribute('aria-current', 'true');
        label.onclick = () => select(row.id).catch(showError);
        const more = element('button', 'icon-button conversation-more', '⋯');
        more.dataset.tooltip = '对话操作';
        more.setAttribute('aria-controls', 'conversation-menu');
        const isOpen = conversationAction?.id === row.id;
        more.setAttribute('aria-expanded', String(isOpen));
        // 刷新历史时把小菜单接到新按钮，保留正在编辑的名称。
        if (isOpen) conversationAction.trigger = more;
        more.onclick = () => openConversationMenu(row.id, label.firstElementChild.textContent, more);
        wrapper.append(label, more);
        updateHistoryTitle(wrapper, row.title);
        return wrapper;
    }));
    if (!rows.length) list.append(element('p', 'panel-empty', '还没有历史对话。'));
    if (tooltipAnchor && !tooltipAnchor.isConnected) hideTooltip();
    positionConversationMenu();
    return rows;
}

function setHistoryState(state) {
    clearTimeout(skeletonTimer);
    if (state) workspace.dataset.historyState = state;
    else delete workspace.dataset.historyState;
    messageList.inert = Boolean(state);
    scrollbox.setAttribute('aria-busy', String(state === 'loading'));
    $('history-error').hidden = state !== 'error';
    const skeleton = $('history-skeleton');
    // 连续切换时，已经出现的占位图可一直沿用到最后一个请求结束。
    if (state !== 'loading') skeleton.hidden = true;
    if (state === 'loading' && skeleton.hidden) {
        // 保留变淡的旧内容，直到新正文或占位气泡可以在同一帧接替。
        skeletonTimer = setTimeout(() => {
            messageList.replaceChildren();
            skeleton.hidden = false;
            scrollbox.scrollTop = 0;
        }, 150);
    } else if (state === 'error') {
        messageList.replaceChildren();
    }
    syncComposer();
}

function setCurrent(id) {
    if (imagePreview.open) imagePreview.close();
    viewVersion++;
    current = id;
    pendingMessage = null;
    for (const image of attachments) URL.revokeObjectURL(image.preview);
    attachments = [];
    $('input').value = '';
    renderAttachments();
    messageNodes.clear();
    for (const animation of messageList.getAnimations()) animation.cancel();
    if (!id) messageList.replaceChildren();
    messageSignature = '';
    following = true;
    showingMessages = false;
    justSent = null;
    $('jump-latest').hidden = true;
    $('activity').hidden = $('resume').hidden = true;
    setAssistantPhase('');
    $('chat').setAttribute('aria-label', '当前对话');
    resetTasks(!id);
    setEmpty(!id, false);
    setHistoryState(id ? 'loading' : '');
    for (const row of $('conversations').children) {
        if (!row.dataset.cid) continue;
        const active = row.dataset.cid === id;
        row.classList.toggle('active', active);
        if (active) row.firstElementChild.setAttribute('aria-current', 'true');
        else row.firstElementChild.removeAttribute('aria-current');
    }
    if (id) localStorage.setItem(selectionKey, id);
    else localStorage.removeItem(selectionKey);
    showError(null);
    closeDrawers();
}

async function select(id) {
    if (id !== current) setCurrent(id);
    else {
        closeDrawers();
        if (workspace.dataset.historyState === 'error') setHistoryState('loading');
    }
    await Promise.all([refreshList(), poll()]);
}

function syncIntro() {
    clearTimeout(introTimer);
    const welcome = $('welcome');
    if (welcome.hidden || welcome.inert) return;
    const phrase = introductions[introIndex];
    const letters = Array.from(phrase);
    const still = reduced.matches || introPaused || document.hidden || $('input').value || attachments.length;
    if (still) introLength = letters.length;
    $('intro-full').textContent = phrase;
    $('intro-text').textContent = letters.slice(0, introLength).join('');
    $('intro-caret').hidden = Boolean(still);
    $('pause-intro').hidden = reduced.matches;
    if (still) return;
    const finished = introLength === letters.length;
    introTimer = setTimeout(() => {
        if (finished) {
            introIndex = (introIndex + 1) % introductions.length;
            introLength = 1;
        } else {
            introLength++;
        }
        syncIntro();
    }, finished ? 3400 : 72);
}

function setEmpty(empty, animate) {
    const chat = $('chat'), welcome = $('welcome');
    const wasEmpty = chat.classList.contains('is-empty');
    // 静态首帧保持中性。只有确定要新建或会话确实为空时才能显示欢迎页。
    const initializing = chat.hasAttribute('data-initializing');
    chat.removeAttribute('data-initializing');
    if (!initializing && wasEmpty === empty && !empty && welcome.hidden) return;
    chat.classList.toggle('is-empty', empty);
    $('toggle-tasks').hidden = empty;
    $('task-corner-zone').hidden = empty;
    welcome.inert = !empty;
    if (empty) {
        setTaskPanel(false);
        hideChatScrollbar();
        for (const animation of welcome.getAnimations()) animation.cancel();
        welcome.hidden = false;
        introIndex = 0;
        introLength = 1;
        syncIntro();
    } else {
        if (!narrow.matches && !taskPanelDismissed) setTaskPanel(true);
        clearTimeout(introTimer);
        if (animate && wasEmpty && !reduced.matches) {
            welcome.animate([{opacity: 1}, {opacity: 0, transform: 'translateY(-6px)'}], 150)
                .onfinish = () => { if (!chat.classList.contains('is-empty')) welcome.hidden = true; };
        } else {
            for (const animation of welcome.getAnimations()) animation.cancel();
            welcome.hidden = true;
        }
    }
}

function addReplyText(bubble, message) {
    if (message.role !== 'assistant') {
        bubble.append(message.text);
        return;
    }
    const prose = element('div', 'markdown-body');
    // 渲染器关闭原始 HTML，链接和图片也先经过限制。
    prose.innerHTML = BookfinderMarkdown.renderAssistant(message.text);
    bubble.append(prose);
}

// 同一会话的两侧共用预览层；带修饰键的点击仍可使用浏览器原生的链接操作。
messageList.addEventListener('click', event => {
    const link = event.target.closest?.('.message-image');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (link.dataset.imageState !== 'ready') return;
    previewOrigin = {link, top: scrollbox.scrollTop, version: viewVersion};
    previewPhoto.alt = link.querySelector('img').alt;
    previewPhoto.src = link.href;
    previewZoom.setAttribute('aria-pressed', 'false');
    previewZoom.setAttribute('aria-label', '查看原始尺寸');
    imagePreview.showModal();
});
$('close-image-preview').onclick = () => imagePreview.close();
imagePreview.querySelector('.preview-stage').onclick = event => {
    if (event.target === event.currentTarget) imagePreview.close();
};
previewZoom.onclick = event => {
    const zoom = previewZoom.getAttribute('aria-pressed') === 'false';
    const rect = previewPhoto.getBoundingClientRect();
    previewZoom.setAttribute('aria-pressed', String(zoom));
    previewZoom.setAttribute('aria-label', zoom ? '适应屏幕' : '查看原始尺寸');
    // 放大后尽量让刚点到的局部停在原处，键盘操作以图片中心为准。
    if (zoom && rect.width && rect.height) {
        const x = event.detail ? event.clientX : rect.left + rect.width / 2;
        const y = event.detail ? event.clientY : rect.top + rect.height / 2;
        const large = previewPhoto.getBoundingClientRect();
        previewZoom.parentElement.scrollBy(large.left + (x - rect.left) * large.width / rect.width - x,
            large.top + (y - rect.top) * large.height / rect.height - y);
    }
};
imagePreview.addEventListener('close', () => {
    if (imagePreview.open) return;
    previewPhoto.removeAttribute('src');
    // 触屏浏览器关闭模态框时可能滚动到焦点；恢复打开图片时的阅读位置。
    if (previewOrigin?.version === viewVersion && previewOrigin.link.isConnected) {
        previewOrigin.link.focus({preventScroll:true});
        scrollbox.scrollTop = previewOrigin.top;
    }
    previewOrigin = null;
});

const messageClock = new Intl.DateTimeFormat('zh-CN', {
    hour:'2-digit', minute:'2-digit', hourCycle:'h23'
});

function formatMessageTime(date, today = new Date()) {
    const clock = messageClock.format(date);
    const sameYear = date.getFullYear() === today.getFullYear();
    if (sameYear && date.getMonth() === today.getMonth() && date.getDate() === today.getDate()) {
        return clock;
    }
    const year = sameYear ? '' : date.getFullYear() + '年';
    return year + (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + clock;
}

function messageMeta(message, row) {
    const meta = element('div', 'message-meta');
    if (message.text?.trim()) {
        const copy = element('button', 'message-copy');
        copy.type = 'button';
        copy.setAttribute('aria-label', '复制消息');
        copy.dataset.noTooltip = '';
        copy.append(icon('copy'));
        let resetTimer;
        copy.onclick = async () => {
            try {
                // 使用保存的消息原文，保留换行、Markdown 和完整来源链接。
                await navigator.clipboard.writeText(message.text);
                copy.replaceChildren(icon('copied'));
                copy.setAttribute('aria-label', '已复制');
                clearTimeout(resetTimer);
                resetTimer = setTimeout(() => {
                    copy.replaceChildren(icon('copy'));
                    copy.setAttribute('aria-label', '复制消息');
                }, 1400);
            } catch {
                showError(new Error('未能复制，可以选中文字后手动复制。'));
            }
        };
        meta.append(copy);
    }
    if (message.createdAt) {
        const date = new Date(message.createdAt);
        if (Number.isFinite(date.getTime())) {
            const time = element('time', '', formatMessageTime(date));
            time.dateTime = message.createdAt;
            // 对话可能跨午夜一直开着，重新悬浮时按此刻的本地日期显示。
            row.addEventListener('pointerenter', () => { time.textContent = formatMessageTime(date); });
            meta.append(time);
        }
    }
    return meta;
}

// 每个附件独立解码。先保留缩略图位置，快命中时不闪骨架。
function loadThumbnail(link, img) {
    const url = link.href, alt = img.alt;
    const retry = element('span', 'image-retry', '重新加载');
    retry.hidden = true;
    link.append(retry);
    let version = 0;
    function start() {
        const current = ++version;
        retry.hidden = true;
        link.dataset.imageState = 'pending';
        link.setAttribute('aria-label', alt);
        link.setAttribute('aria-busy', 'true');
        const timer = setTimeout(() => {
            if (link.dataset.imageState === 'pending') link.dataset.imageState = 'skeleton';
        }, 120);
        function settle(ok) {
            if (version !== current) return;
            clearTimeout(timer);
            const reveal = ok && link.dataset.imageState === 'skeleton';
            link.dataset.imageState = ok ? 'ready' : 'error';
            link.setAttribute('aria-busy', 'false');
            retry.hidden = ok;
            if (!ok) link.setAttribute('aria-label', '重新加载：' + alt);
            if (reveal && !reduced.matches) img.animate([{opacity: 0}, {opacity: 1}], {duration: 180});
        }
        img.onerror = () => settle(false);
        img.onload = async () => {
            try { await img.decode(); settle(true); }
            catch { settle(false); }
        };
        img.src = url;
    }
    link.addEventListener('click', event => {
        if (link.dataset.imageState !== 'error') return;
        event.preventDefault();
        event.stopPropagation();
        start();
    });
    start();
}

function createMessage(message, cid, animate) {
    const row = element('article', 'message ' + message.role + (animate ? ' message-arrival' : ''));
    row.tabIndex = -1;
    row.setAttribute('aria-label', message.role === 'assistant' ? '助手' : '你');
    if (animate) {
        row.addEventListener('animationend', event => {
            if (event.animationName === 'message-in') row.classList.remove('message-arrival');
        });
    }
    if (message.text?.trim()) {
        const bubble = element('div', 'bubble');
        addReplyText(bubble, message);
        row.append(bubble);
    }
    const gallery = message.images.length > 1 ? element('div', 'message-gallery') : null;
    if (gallery) row.append(gallery);
    for (const [index, image] of message.images.entries()) {
        const img = element('img', 'chat-image');
        img.alt = message.role === 'assistant' ? '助手发送的图片' : '你发送的图片';
        if (gallery) img.alt += '（' + (index + 1) + '/' + message.images.length + '）';
        img.decoding = 'async';
        const link = element('a', 'message-image');
        if (!gallery && image.size?.length === 2) {
            const [w, h] = image.size;
            if (w > 0 && h > 0) {
                link.style.aspectRatio = w + ' / ' + h;
                link.style.width = 'min(85%, 14rem, ' + (12 * w / h) + 'rem, ' + w + 'px)';
            }
        }
        link.setAttribute('aria-haspopup', 'dialog');
        link.href = '/api/conversations/' + cid + '/images/' + encodeURIComponent(image.id);
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        link.append(img);
        loadThumbnail(link, img);
        (gallery || row).append(link);
    }
    const meta = messageMeta(message, row);
    if (meta.childElementCount) row.append(meta);
    return row;
}

function renderMessages(data, cid) {
    const user = data.messages.map(message => ({
        seq: message.seq, role: 'user', text: message.content, createdAt: message.created_at,
        images: (message.media_ids || []).map(id => ({id, size: data.image_sizes?.[id]}))
    }));
    const replies = data.replies.map(reply => ({
        seq: reply.input_seq, role: 'assistant', text: reply.content, createdAt: reply.created_at,
        images: (reply.images || []).map(image => ({...image, size: data.image_sizes?.[image.id]}))
    }));
    const all = [...user, ...replies].sort((a, b) => a.seq - b.seq || (a.role === 'assistant') - (b.role === 'assistant'));
    const key = JSON.stringify(all);
    if (key === messageSignature) return;
    messageSignature = key;
    const alive = new Set(all.map(message => message.role + ':' + message.seq));
    for (const [id, node] of messageNodes) {
        if (alive.has(id)) continue;
        node.remove();
        messageNodes.delete(id);
    }
    // 保留已渲染的消息节点，轮询不会重播动画、重载图片或打断阅读。
    let insertAt = messageList.firstElementChild;
    for (const message of all) {
        const id = message.role + ':' + message.seq;
        let row = messageNodes.get(id);
        if (!row) {
            const animate = !reduced.matches && (showingMessages || message.seq === justSent);
            row = createMessage(message, cid, animate);
            messageNodes.set(id, row);
        }
        if (row !== insertAt) messageList.insertBefore(row, insertAt);
        insertAt = row.nextElementSibling;
    }
    setEmpty(!all.length, justSent !== null);
    showingMessages = true;
    if (following) scrollbox.scrollTop = scrollbox.scrollHeight;
}

function followLatest() {
    following = true;
    hideChatScrollbar();
    // 箭头由实际滚动位置统一控制，避免点击先隐藏、下一帧又被 scroll 事件显示。
    scrollbox.scrollTo({top: scrollbox.scrollHeight, behavior: reduced.matches ? 'instant' : 'smooth'});
}

function focusTaskMessage(anchor) {
    if (!anchor) return;
    const target = messageNodes.get(anchor.role + ':' + anchor.seq);
    if (!target) return;
    if (narrow.matches) setTaskPanel(false);
    following = false;
    hideChatScrollbar();
    target.focus({preventScroll: true});
    target.scrollIntoView({block: 'center', behavior: reduced.matches ? 'instant' : 'smooth'});
    if (!reduced.matches) animateOnce(target, 'message-target');
}

function animateOnce(node, name) {
    node.classList.remove(name);
    // 同一张卡短时间内再更新时，可以重新播放当前动作。
    void node.offsetWidth;
    node.classList.add(name);
}

function isEnded(task) {
    return task.state === 'done' || task.state === 'closed';
}

function updateTaskAction(track, caption, animate) {
    if (track.dataset.caption === caption) return;
    track.dataset.caption = caption;
    const next = element('span', '', caption);
    const previous = track.lastElementChild;
    if (animate && previous) {
        previous.className = 'roll-out';
        previous.setAttribute('aria-hidden', 'true');
        previous.addEventListener('animationend', () => previous.remove(), {once: true});
        next.className = 'roll-in';
        track.replaceChildren(previous, next);
    } else {
        track.replaceChildren(next);
    }
}

function measureTaskPile({section, list}) {
    if (!section.hasAttribute('data-stacked')) return;
    const height = list.firstElementChild.offsetHeight + 'px';
    if (list.style.getPropertyValue('--pile-front-height') !== height) {
        list.style.setProperty('--pile-front-height', height);
    }
}

function syncTaskPile(group) {
    const {section, list} = group;
    const stacked = list.childElementCount > 3;
    const focused = document.activeElement;
    const keyboardInside = list.contains(focused) && focused.matches(':focus-visible');
    const expanded = stacked && (!taskHover.matches || group.hovered || keyboardInside);
    if (!expanded && section.hasAttribute('data-expanded')) list.scrollTop = 0;
    section.toggleAttribute('data-stacked', stacked);
    section.toggleAttribute('data-expanded', expanded);
    for (const [index, card] of [...list.children].entries()) {
        const offscreen = stacked && !expanded && index > 0;
        if (card.inert !== offscreen) card.inert = offscreen;
    }
    measureTaskPile(group);
}

for (const group of taskGroups) {
    group.section.addEventListener('pointerenter', event => {
        if (event.pointerType !== 'mouse') return;
        group.hovered = true;
        syncTaskPile(group);
    });
    group.section.addEventListener('pointerleave', event => {
        if (event.pointerType !== 'mouse') return;
        group.hovered = false;
        syncTaskPile(group);
    });
    group.list.addEventListener('focusin', () => syncTaskPile(group));
    group.list.addEventListener('focusout', event => {
        // 组内切换焦点时保留展开，避免下一张卡片在获得焦点前变为不可操作。
        if (!group.list.contains(event.relatedTarget)) queueMicrotask(() => syncTaskPile(group));
    });
}
taskHover.addEventListener('change', () => taskGroups.forEach(syncTaskPile));

function syncTaskShelf() {
    const activeCount = activeTasks.childElementCount;
    const finishedCount = completedTasks.childElementCount;
    const badge = $('task-count');
    badge.hidden = activeCount === 0;
    badge.textContent = activeCount > 99 ? '99+' : String(activeCount);
    $('toggle-tasks').setAttribute('aria-label', activeCount ? '任务，' + activeCount + ' 项待完成' : '任务');
    const hasTasks = activeCount + finishedCount > 0;
    $('no-tasks').hidden = hasTasks;
    for (const group of taskGroups) {
        group.section.hidden = group.list.childElementCount === 0;
        syncTaskPile(group);
    }
}

function resetTasks(resetPanel) {
    for (const node of taskMoves.keys()) stopTaskMove(node);
    if (resetPanel) setTaskPanel(false);
    for (const entry of taskNodes.values()) taskResize.unobserve(entry.node);
    taskNodes.clear();
    for (const group of taskGroups) {
        group.hovered = false;
        group.list.replaceChildren();
    }
    if (resetPanel) taskPanelDismissed = false;
    syncTaskShelf();
}

function createTask(task) {
    const node = element('article', 'task-card');
    node.dataset.taskKey = task.id;
    const summary = element('button', 'task-summary');
    summary.type = 'button';
    const badge = element('span', 'task-badge');
    const dot = element('span', 'task-state');
    const label = element('span', 'task-label');
    label.lang = 'en';
    badge.append(dot, label);
    const title = element('span', 'task-title');
    const progress = element('span', 'task-progress');
    dot.append(icon('task-check'));
    const action = element('span', 'task-action');
    const more = element('span', 'task-next');
    dot.setAttribute('aria-hidden', 'true');
    more.append(icon('chevron'));
    progress.append(action, more);
    summary.append(title, badge, progress);
    const details = element('div', 'task-details');
    details.id = 'task-details-' + task.id;
    details.inert = true;
    const content = element('div', 'task-details-content');
    const steps = element('ol', 'task-path');
    installScrollIndicator(steps);
    const jump = element('button', 'task-jump', '定位到对话');
    jump.type = 'button';
    content.append(element('p', 'task-path-title', '执行路径'), steps, jump);
    details.append(content);
    summary.setAttribute('aria-controls', details.id);
    summary.setAttribute('aria-expanded', 'false');
    const surface = element('div', 'task-surface');
    surface.append(summary, details);
    node.append(surface);
    const entry = {node, summary, title, label, action, steps, jump, task: null, pathSignature: ''};
    summary.onclick = () => {
        // 收起时立即停止交互，保留节点让高度过渡走完；再次点击可自然反向。
        const expand = summary.getAttribute('aria-expanded') !== 'true';
        summary.setAttribute('aria-expanded', String(expand));
        details.inert = !expand;
    };
    jump.onclick = () => focusTaskMessage(entry.task.anchor);
    taskNodes.set(task.id, entry);
    taskResize.observe(node);
    return entry;
}

function updateTaskPath(entry, task) {
    const path = task.path || [];
    const key = JSON.stringify(path);
    if (entry.pathSignature === key) return;
    entry.pathSignature = key;
    entry.steps.previousElementSibling.hidden = entry.steps.hidden = !path.length;
    entry.steps.replaceChildren(...path.map(caption => element('li', '', caption)));
}

function updateTask(entry, task, animate) {
    const previous = entry.task;
    entry.task = task;
    const ended = isEnded(task);
    const changingGroups = previous && ended !== isEnded(previous);
    const changedRevision = previous && task.revision !== previous.revision;
    const {node, summary, title, action, jump} = entry;
    // 生命周期决定分组；查完无匹配与渠道不可用在同一结束分组中有不同的标签。
    const badgeState = ({not_found:'done', unavailable:'unavailable'})[task.action] || task.state;
    if (node.dataset.state !== badgeState) {
        node.classList.toggle('task-just-done', Boolean(animate && previous && badgeState === 'done'));
    }
    node.dataset.state = badgeState;
    node.dataset.action = task.action;
    const [label, description] = taskStates[badgeState] || taskStates.closed;
    if (entry.label.textContent !== label) {
        entry.label.textContent = label;
        if (animate && previous) entry.label.animate([{opacity:.35},{opacity:1}], 180);
    }
    const caption = task.caption || (task.action === 'not_found' ? '未找到匹配结果' : description);
    summary.setAttribute('aria-label', [task.title, description, caption !== description && caption].filter(Boolean).join('，'));
    title.textContent = task.title;
    jump.hidden = !task.anchor;
    updateTaskAction(action, caption, animate);
    updateTaskPath(entry, task);

    const target = ended ? completedTasks : activeTasks;
    if (node.parentElement !== target) {
        const focused = node.contains(document.activeElement) ? document.activeElement : null;
        if (changingGroups) node.classList.remove('task-arrival', 'task-updated');
        if (ended && previous) target.prepend(node);
        else target.append(node);
        focused?.focus({preventScroll: true});
    }
    if (animate && changedRevision && !changingGroups) animateOnce(node, 'task-updated');
    else if (animate && !previous) animateOnce(node, 'task-arrival');
}

function visibleTaskRect(node) {
    if (node.inert) return null;
    const rect = node.getBoundingClientRect();
    const list = node.parentElement.getBoundingClientRect();
    const board = $('tasks').getBoundingClientRect();
    const visibleHeight = Math.min(rect.bottom, list.bottom, board.bottom) -
        Math.max(rect.top, list.top, board.top);
    return rect.width && visibleHeight >= Math.min(25, rect.height) ? rect : null;
}

function stopTaskMove(node) {
    const move = taskMoves.get(node);
    if (!move) return;
    taskMoves.delete(node);
    move.animation.cancel();
    move.ghost.remove();
    node.classList.remove('task-moving');
}

function animateTaskMove(node, from) {
    const to = visibleTaskRect(node);
    if (!to || Math.abs(from.top - to.top) < 2) return;
    stopTaskMove(node);
    // 临时副本在两个滚动容器之外滑动，原卡片和展开状态随任务移到目标分组。
    const ghost = node.cloneNode(true);
    ghost.inert = true;
    ghost.setAttribute('aria-hidden', 'true');
    ghost.removeAttribute('data-task-key');
    for (const element of ghost.querySelectorAll('[id]')) element.removeAttribute('id');
    ghost.className = 'task-card task-flight';
    ghost.classList.toggle('task-just-done', node.classList.contains('task-just-done'));
    ghost.style.left = to.left + 'px';
    ghost.style.top = to.top + 'px';
    ghost.style.width = to.width + 'px';
    document.body.append(ghost);
    node.classList.add('task-moving');
    const animation = ghost.animate([
        {transform: 'translate(' + (from.left - to.left) + 'px,' + (from.top - to.top) + 'px)', opacity: .88},
        {transform: 'translate(0,0)', opacity: 1}
    ], {duration: 370, delay: ghost.classList.contains('task-just-done') ? 300 : 0,
        fill: 'both', easing: 'cubic-bezier(.22,1,.36,1)'});
    taskMoves.set(node, {ghost, animation});
    animation.onfinish = () => stopTaskMove(node);
}

function renderTasks(tasks) {
    const alive = new Set(tasks.map(task => task.id));
    for (const [key, entry] of taskNodes) {
        if (alive.has(key)) continue;
        stopTaskMove(entry.node);
        taskResize.unobserve(entry.node);
        entry.node.remove();
        taskNodes.delete(key);
    }
    const animate = !reduced.matches && workspace.classList.contains('tasks-open');
    const positions = new Map();
    if (animate) for (const task of tasks) {
        const entry = taskNodes.get(task.id);
        if (!entry?.task || isEnded(entry.task) === isEnded(task)) continue;
        const rect = visibleTaskRect(entry.node);
        if (rect) positions.set(entry.node, rect);
    }
    for (const task of tasks) {
        updateTask(taskNodes.get(task.id) || createTask(task), task, animate);
    }
    syncTaskShelf();
    for (const [node, rect] of positions) animateTaskMove(node, rect);
}

async function poll() {
    const cid = current, version = viewVersion;
    if (!connected || !cid || workspace.dataset.historyState === 'error') return;
    if (polling?.version === version) return polling.promise;
    const request = {version, listVersion};
    polling = request;
    request.promise = (async () => {
        try {
            const opening = workspace.dataset.historyState === 'loading';
            const data = await api('/conversations/' + encodeURIComponent(cid),
                opening ? {signal: AbortSignal.timeout(15000)} : {});
            if (version !== viewVersion) return;
            $('chat').setAttribute('aria-label', '对话：' + data.conversation.title);
            const selected = $('conversations').querySelector('.active');
            if (request.listVersion === listVersion && selected?.dataset.cid === cid) {
                updateHistoryTitle(selected, data.conversation.title);
            }
            $('resume').hidden = !data.conversation.paused;
            const tasks = data.tasks || [];
            const status = data.conversation.paused ? '对话已暂停' : '';
            $('activity').textContent = status;
            $('activity').hidden = !status;
            if (opening) messageList.replaceChildren();
            renderMessages(data, cid);
            renderTasks(tasks);
            if (opening) {
                setHistoryState('');
                if (messageList.childElementCount && !reduced.matches) {
                    messageList.animate([{opacity: .65, transform: 'translateY(4px)'}, {opacity: 1, transform: 'none'}],
                        {duration: 180, easing: 'ease-out'});
                }
                if (following) scrollbox.scrollTop = scrollbox.scrollHeight;
            }
            const working = tasks.some(task => task.state === 'active');
            // 一次较早的轮询可能在发送回执之后才到达，避免它提前清除思考状态。
            const awaitingSnapshot = justSent !== null && (data.messages.at(-1)?.seq ?? 0) < justSent;
            const thinking = !data.conversation.has_error && (data.running || awaitingSnapshot);
            setAssistantPhase(data.conversation.paused ? '' : working ? 'working' : thinking ? 'thinking' : '');
        } catch (error) {
            if (version !== viewVersion) return;
            // 已删除的共享对话和旧访客会话都可能仍是浏览器保存的选中项。
            if (error.status === 404) setCurrent(null);
            else if (workspace.dataset.historyState === 'loading') setHistoryState('error');
            else {
                setAssistantPhase('');
                showError(error);
            }
        } finally {
            if (polling === request) polling = null;
        }
    })();
    return request.promise;
}

function syncComposer() {
    $('send').disabled = !connected || sending || !!workspace.dataset.historyState || (!$('input').value.trim() && !attachments.length);
    $('send').setAttribute('aria-busy', String(sending));
    syncIntro();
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
    syncComposer();
}

function addImages(files) {
    showError(null);
    const batch = Array.from(files);
    // 先核对整批，避免一组只加入一部分，让用户误以为已选齐。
    if (attachments.length + batch.length > 4) {
        showError(new Error('一条消息最多发 4 张图片，这批未添加。请减少图片后再选。'));
        return;
    }
    for (const file of batch) {
        if (!supportedImages.has(file.type) && (file.type || !/\.(?:jpe?g|png|webp|gif)$/i.test(file.name))) {
            showError(new Error('这批未添加：“' + file.name + '”格式不支持，请选 JPEG、PNG、WebP 或 GIF。'));
            return;
        }
        if (file.size > 10 * 1024 * 1024) {
            showError(new Error('这批未添加：“' + file.name + '”超过单张 10 MB 的限制。'));
            return;
        }
    }
    for (const file of batch) {
        attachments.push({file, id: crypto.randomUUID(), preview: URL.createObjectURL(file)});
    }
    renderAttachments();
}

async function send() {
    const text = $('input').value.trim();
    if (!connected || sending || workspace.dataset.historyState || (!text && !attachments.length)) return;
    const images = [...attachments], version = viewVersion;
    sending = true;
    syncComposer();
    showError(null);
    try {
        let cid = current;
        if (!cid) {
            const row = await api('/conversations', {method: 'POST'});
            if (viewVersion !== version) return;
            cid = current = row.id;
            localStorage.setItem(selectionKey, cid);
        }
        const signature = JSON.stringify([cid, text, images.map(image => image.id)]);
        if (pendingMessage?.signature !== signature) pendingMessage = {signature, id: crypto.randomUUID()};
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
        const accepted = await api('/conversations/' + cid + '/messages', {
            method: 'POST',
            body: JSON.stringify({external_id: externalId, content: text, media_ids: mediaIds})
        });
        if (viewVersion === version) {
            pendingMessage = null;
            justSent = accepted.seq ?? null;
            if (justSent !== null && $('assistant-status').dataset.phase !== 'working') setAssistantPhase('thinking');
            if ($('input').value.trim() === text) $('input').value = '';
            attachments = attachments.filter(image => !images.includes(image));
            for (const image of images) URL.revokeObjectURL(image.preview);
            renderAttachments();
            following = true;
            if (polling?.version === version) await polling.promise;
            if (viewVersion === version) {
                await poll();
                if (viewVersion === version && following) scrollbox.scrollTop = scrollbox.scrollHeight;
            }
        }
        await refreshList();
    } catch (error) {
        if (viewVersion === version) showError(error);
    } finally {
        sending = false;
        syncComposer();
    }
}

$('composer').onsubmit = event => { event.preventDefault(); void send(); };
$('choose-images').onclick = () => $('image-files').click();
$('image-files').onchange = event => { addImages(event.target.files); event.target.value = ''; };
$('composer').ondragover = event => { event.preventDefault(); $('composer').classList.add('is-dragging'); };
$('composer').ondragleave = event => {
    if (!event.currentTarget.contains(event.relatedTarget)) $('composer').classList.remove('is-dragging');
};
$('composer').ondrop = event => {
    event.preventDefault();
    $('composer').classList.remove('is-dragging');
    addImages(event.dataTransfer.files);
};
$('input').oninput = syncComposer;
$('input').onpaste = event => {
    if (event.clipboardData.files.length) { event.preventDefault(); addImages(event.clipboardData.files); }
};
$('input').onkeydown = event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        $('composer').requestSubmit();
    }
};

$('pause-intro').onclick = () => {
    introPaused = !introPaused;
    const label = introPaused ? '继续引导' : '暂停引导';
    const button = $('pause-intro');
    button.setAttribute('aria-label', label);
    button.replaceChildren(icon(introPaused ? 'play' : 'pause'));
    syncIntro();
};
reduced.addEventListener('change', syncIntro);
document.addEventListener('visibilitychange', syncIntro);

function startNewConversation() {
    setCurrent(null);
    refreshList().catch(showError);
    $('input').focus({preventScroll: true});
}
brand.onclick = $('new-chat').onclick = startNewConversation;
$('toggle-sidebar').onclick = () => sidebar(!historyPinned, !historyPinned);
$('close-sidebar').onclick = () => sidebar(false);
$('toggle-tasks').onclick = $('task-panel-toggle').onclick = () => setTaskPanel(!workspace.classList.contains('tasks-open'), true);
$('drawer-shade').onclick = closeDrawers;
for (const node of [$('toggle-sidebar'), $('sidebar')]) {
    node.addEventListener('pointerenter', event => {
        if (narrow.matches || event.pointerType !== 'mouse') return;
        clearTimeout(historyTimer);
        if (!workspace.classList.contains('history-open')) historyTimer = setTimeout(() => sidebar(true), 110);
    });
    node.addEventListener('pointerleave', event => {
        if (narrow.matches || event.pointerType !== 'mouse' || historyPinned || conversationAction) return;
        clearTimeout(historyTimer);
        historyTimer = setTimeout(() => sidebar(false), 250);
    });
}
document.addEventListener('pointerover', event => {
    if (event.pointerType !== 'mouse') return;
    const control = tooltipControl(event.target);
    if (control && control !== tooltipControl(event.relatedTarget)) queueTooltip(control);
});
document.addEventListener('pointerout', event => {
    if (event.pointerType === 'mouse' && tooltipAnchor === tooltipControl(event.target) &&
        tooltipAnchor && !tooltipAnchor.contains(event.relatedTarget)) hideTooltip();
});
document.addEventListener('focusin', event => {
    if (conversationAction && !conversationMenu.contains(event.target) && event.target !== conversationAction.trigger) {
        closeConversationMenu();
    }
    if (event.target.matches(':focus-visible')) queueTooltip(tooltipControl(event.target));
});
document.addEventListener('focusout', event => {
    if (event.target === tooltipAnchor && !tooltipAnchor.matches(':hover')) hideTooltip();
});
document.addEventListener('click', event => {
    hideTooltip();
    if (conversationMenu.contains(event.target)) return;
    if (!conversationAction?.trigger.contains(event.target)) closeConversationMenu();
    if (workspace.classList.contains('history-open') && !$('sidebar').contains(event.target) &&
        !$('toggle-sidebar').contains(event.target)) sidebar(false);
});
document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || imagePreview.open) return;
    if (conversationAction) closeConversationMenu(true);
    else if (workspace.classList.contains('history-open')) sidebar(false);
    else if (workspace.classList.contains('tasks-open')) setTaskPanel(false, true);
    hideTooltip();
});
document.addEventListener('scroll', hideTooltip, {capture: true, passive: true});
$('conversations').addEventListener('scroll', positionConversationMenu, {passive: true});
function updatePopups() {
    hideTooltip();
    positionConversationMenu();
}
window.addEventListener('resize', updatePopups);
window.visualViewport?.addEventListener('resize', updatePopups);
narrow.addEventListener('change', () => {
    if (narrow.matches) closeDrawers();
    else setTaskPanel(!taskPanelDismissed);
    updateOverlay();
});
$('jump-latest').onclick = followLatest;

function installScrollIndicator(box) {
    let intentUntil = 0, timer;
    function hide() {
        clearTimeout(timer);
        intentUntil = 0;
        box.classList.remove('is-user-scrolling');
    }
    function noteIntent() { intentUntil = performance.now() + 750; }
    box.addEventListener('wheel', noteIntent, {passive: true});
    box.addEventListener('touchmove', noteIntent, {passive: true});
    box.addEventListener('pointerdown', event => {
        if (event.pointerType === 'mouse' && event.button === 0 &&
            event.clientX >= box.getBoundingClientRect().right - 10) noteIntent();
    });
    box.addEventListener('keydown', event => {
        if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) noteIntent();
    });
    // 各区域单独计时，仅对实际发生的手动滚动显示滑块。
    box.addEventListener('scroll', () => {
        if (performance.now() >= intentUntil) return;
        box.classList.add('is-user-scrolling');
        clearTimeout(timer);
        noteIntent();
        timer = setTimeout(hide, 750);
    }, {passive: true});
    return hide;
}

const hideChatScrollbar = installScrollIndicator(scrollbox);
for (const box of [activeTasks, completedTasks, activeTasks.closest('.task-board')]) installScrollIndicator(box);
scrollbox.addEventListener('scroll', () => {
    following = scrollbox.scrollHeight - scrollbox.scrollTop - scrollbox.clientHeight < 84;
    $('jump-latest').hidden = following;
}, {passive: true});
const followResize = new ResizeObserver(() => {
    if (following) scrollbox.scrollTop = scrollbox.scrollHeight;
});
followResize.observe(scrollbox);
followResize.observe(messageList);

$('resume').onclick = async () => {
    try {
        await api('/conversations/' + current + '/mode', {method: 'POST', body: '{"paused":false}'});
        await poll();
    } catch (error) { showError(error); }
};

function showDeleteUndo(action, duration, reopenVersion, focus) {
    if (duration <= 0) return;
    const notice = element('div', 'undo-notice');
    const label = element('span', 'undo-message', '已删除「' + action.title + '」');
    const button = element('button', 'text-button undo-button', '撤销');
    button.type = 'button';
    button.setAttribute('aria-label', '撤销删除：' + action.title);
    notice.append(label, button);
    notice.style.setProperty('--undo-duration', duration + 'ms');
    $('undo-notices').append(notice);
    const deadline = performance.now() + duration;
    const timer = setTimeout(dismiss, duration);
    if (focus) button.focus({preventScroll: true});

    function dismiss() {
        clearTimeout(timer);
        const hadFocus = notice.contains(document.activeElement);
        notice.remove();
        if (hadFocus) $('toggle-sidebar').focus({preventScroll: true});
    }

    button.onclick = async () => {
        if (performance.now() >= deadline) { dismiss(); return; }
        button.disabled = true;
        try {
            await api('/conversations/' + action.id + '/restore', {method: 'POST'});
        } catch (error) {
            if (error.status === 404) dismiss();
            else button.disabled = false;
            showError(error);
            return;
        }
        dismiss();
        // 仅在仍停留于删除后的空白页时回到旧对话，保留用户新输入的草稿。
        if (current === null && viewVersion === reopenVersion && !sending && !attachments.length && !$('input').value) {
            await select(action.id).catch(showError);
        } else await refreshList().catch(showError);
    };
}

async function updateConversation(options, focusUndo = false) {
    const action = conversationAction;
    if (!action || action.pending) return;
    action.pending = true;
    setConversationMenuBusy(true);
    showError(null, 'conversation-menu-error');
    try {
        const result = await api('/conversations/' + action.id, options);
        const deleting = options.method === 'DELETE';
        if (deleting) {
            const wasCurrent = action.id === current;
            const focusNotice = focusUndo && action === conversationAction;
            if (wasCurrent) setCurrent(null);
            else if (action === conversationAction) {
                closeConversationMenu();
                $('close-sidebar').focus({preventScroll: true});
            }
            action.trigger.closest('.conversation-row')?.remove();
            if (result.recoverable !== false) {
                showDeleteUndo(action, result.undo_ms ?? 5000, wasCurrent ? viewVersion : null, focusNotice);
            }
        }
        await refreshList();
        if (action === conversationAction) closeConversationMenu(true);
        if (!deleting) await poll();
    } catch (error) {
        if (action === conversationAction) {
            showError(error, 'conversation-menu-error');
            positionConversationMenu();
        } else showError(error);
    } finally {
        action.pending = false;
        if (action === conversationAction) setConversationMenuBusy(false);
    }
}

$('rename-conversation').onclick = () => showConversationActions(true);
$('cancel-rename').onclick = () => showConversationActions(false);
$('rename-form').onsubmit = event => {
    event.preventDefault();
    void updateConversation({method: 'PATCH', body: JSON.stringify({title: $('conversation-title').value})});
};
$('archive-conversation').onclick = event => updateConversation({method: 'DELETE'}, event.detail === 0);

$('retry-history').onclick = async () => {
    const version = viewVersion;
    setHistoryState('loading');
    try {
        if (!connected) {
            await api('/status', {signal: AbortSignal.timeout(15000)});
            connected = true;
        }
        if (viewVersion === version) await poll();
    } catch {
        if (viewVersion === version) setHistoryState('error');
    }
};

async function boot() {
    const saved = localStorage.getItem(selectionKey);
    if (saved) setCurrent(saved);
    else setEmpty(true, false);
    const version = viewVersion;
    try {
        await api('/status', {signal: AbortSignal.timeout(15000)});
        connected = true;
        syncComposer();
        // 侧栏目录与会话正文独立加载，慢目录不会挡住聊天。
        await Promise.all([refreshList(), poll()]);
    } catch (error) {
        if (viewVersion !== version) return;
        if (!connected && saved) setHistoryState('error');
        else showError(error);
    }
}
void boot();
setInterval(() => {
    if (document.hidden) return;
    // 当前对话随正文更新。快速切走时，仅为可见目录里尚未命名的其他对话补读列表。
    if (pendingHistoryTitles && workspace.classList.contains('history-open')) {
        pendingHistoryTitles = false;
        refreshList().catch(() => { pendingHistoryTitles = true; });
    }
    void poll();
}, 1100);
