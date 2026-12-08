/* 仅访问同源管理接口，二维码和凭据都不进入浏览器持久存储。 */
const state = document.getElementById('state'), error = document.getElementById('error');
const login = document.getElementById('login'), qr = document.getElementById('qr');
const names = {DISABLED:'未启用', NEEDS_LOGIN:'需要扫码登录', LOGIN_STARTING:'正在生成二维码',
    WAITING_FOR_SCAN:'等待扫码确认', CONNECTING:'正在连接', ONLINE:'已连接',
    RECONNECTING:'连接中断，等待重连', NEEDS_VERIFICATION:'需要账号本人完成验证'};
let qrVisible = false, busy = false, lastProblems = '';
async function request(path, body) {
    const response = await fetch('/api/channels/xianyu' + path, body === undefined ? {} : {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
    });
    const data = await response.json().catch(() => null);
    if (response.status === 401) throw new Error('请先返回工作台输入访问口令，再打开此页。');
    if (!response.ok || !data) throw new Error(data?.detail || '请求失败，请稍后重试。');
    return data;
}
async function refresh() {
    if (busy) return;
    busy = true;
    try {
        const data = await request('');
        state.textContent = names[data.state] || data.state;
        error.textContent = data.error_code || '';
        document.getElementById('sending').textContent = data.sending_enabled
            ? '真实发送已启用；Agent 生成的有效回复将发给买家。' : '当前仅接收：不会自动向买家发送。';
        const states = {pending:'待发送', sending:'发送中', sent:'平台已接受', unknown:'结果待核对', failed:'发送失败', superseded:'已作废'};
        document.getElementById('counts').textContent = (data.message_counts || []).map(x => (states[x.state] || x.state) + ' ' + x.count).join(' · ');
        document.getElementById('payment-state').textContent = data.payments_enabled
            ? '真实订单核验已启用。' : '付款核验未启用，不会发送真实订单的交付链接。';
        if (data.pricing_enabled) document.getElementById('payment-state').textContent += ' 按本报价与未付款改价已启用。';
        if (data.relisting_enabled) document.getElementById('payment-state').textContent += ' 交付发货后恢复原商品上架已启用。';
        const orders = document.getElementById('orders'); orders.replaceChildren();
        const paymentNames = {unknown:'待核验', unpaid:'未付款', paid:'已付款', unavailable:'当前不可交付', excluded:'不属于本店找书服务'};
        const shippingNames = {pending:'待发货', sending:'发货提交中', unknown:'发货待核对', shipped:'已发货', blocked:'发货已暂停'};
        for (const row of data.orders || []) {
            const line = document.createElement('p');
            line.textContent = '订单尾号 ' + row.order_suffix + ' · ' + (paymentNames[row.state] || row.state)
                + ' · 数量 ' + row.quantity + ' · ¥' + (row.amount_cents / 100).toFixed(2)
                + ' · ' + (shippingNames[row.shipping_state] || '待发货')
                + (row.shipping_error ? ' · ' + row.shipping_error : '')
                + (row.price_quote ? ' · 报价 ' + (row.price_quote.checkout_ids || []).length + ' 本 / ¥'
                    + (row.price_quote.amount_cents / 100).toFixed(2) + ' · '
                    + ({pending:'待改价',applying:'改价提交中',unknown:'改价待核对',ready:'金额已核对',blocked:'改价暂停'}[row.price_quote.state] || row.price_quote.state) : '')
                + (row.last_error ? ' · ' + row.last_error : '');
            orders.append(line);
        }
        for (const row of data.listings || []) {
            const line = document.createElement('p');
            line.textContent = '商品尾号 ' + row.listing_suffix + ' · '
                + ({pending:'待恢复上架',applying:'上架提交中',available:'已核对在线',unknown:'上架待核对',blocked:'上架暂停',reviewing:'等待审核或公开状态恢复'}[row.state] || row.state)
                + (row.last_error ? ' · ' + row.last_error : '');
            orders.append(line);
        }
        login.disabled = !data.enabled || ['LOGIN_STARTING','WAITING_FOR_SCAN'].includes(data.state);
        if (data.qr_available && !qrVisible) qr.src = '/api/channels/xianyu/qr?t=' + Date.now();
        qr.hidden = !data.qr_available;
        qrVisible = data.qr_available;
        document.getElementById('verification').hidden = !data.verification_available;
        document.getElementById('reconnect').disabled = !data.enabled || ['LOGIN_STARTING','WAITING_FOR_SCAN','CONNECTING','ONLINE'].includes(data.state);
        const signature = JSON.stringify(data.problems);
        if (signature !== lastProblems) {
            lastProblems = signature;
            const box = document.getElementById('problems'); box.replaceChildren();
            for (const row of data.problems || []) {
                const item = document.createElement('div'); item.className = 'problem';
                const text = document.createElement('p'); text.textContent = row.id + ' · ' + row.state;
                item.append(text);
                for (const [action,label] of [['retry','已核对未发出，重试'],['supersede','作废此条']]) {
                    const button = document.createElement('button'); button.textContent = label;
                    button.onclick = async () => {
                        if (!window.confirm('请确认已在闲鱼核对该消息。' + label + '？')) return;
                        try { await request('/messages/' + row.id + '/resolve', {action}); await refresh(); }
                        catch (e) { error.textContent = e.message; }
                    }; item.append(button);
                } box.append(item);
            }
            if (!box.childElementCount) box.textContent = '暂无需要核对的发送。';
        }
    } catch (e) { error.textContent = e.message; } finally { busy = false; }
}
login.onclick = async () => {
    login.disabled = true; error.textContent = '';
    try { await request('/login', {}); qrVisible = false; await refresh(); }
    catch (e) { error.textContent = e.message; login.disabled = false; }
};
document.getElementById('reconnect').onclick = async () => {
    try { await request('/reconnect', {}); await refresh(); }
    catch (e) { error.textContent = e.message; }
};
refresh(); setInterval(refresh, 4000);
