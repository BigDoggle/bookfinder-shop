// 执行实际前端请求函数，覆盖代理空正文、HTML、失联和登录过期，不复制实现。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/bookfinder_shop/agent/static/app.js'), 'utf8');
const apiSource = source.slice(source.indexOf('async function api('), source.indexOf('\nfunction showError'));

function harness(fetch) {
    const context = {fetch, token: '', sessionStorage: {removeItem() {}},
        $: () => ({showModal() {context.loginOpened = true;}})};
    vm.createContext(context);
    vm.runInContext(apiSource, context);
    return context;
}
function response(status, text) {
    return {ok: status >= 200 && status < 300, status, text: async () => text};
}
test('empty 413 reports upload limit instead of JSON exception', async () => {
    await assert.rejects(harness(async () => response(413, '')).api('/images'), /10MB/);
});
test('HTML proxy failure reports HTTP status without displaying server HTML', async () => {
    await assert.rejects(harness(async () => response(502, '<html>internal detail</html>')).api('/images'), /HTTP 502/);
});
test('empty success is rejected as an invalid response', async () => {
    await assert.rejects(harness(async () => response(200, '')).api('/images'), /空响应或无效数据/);
});
test('network interruption keeps a readable retry message', async () => {
    await assert.rejects(harness(async () => {throw Error('raw network detail');}).api('/images'), /待发送内容已保留/);
});
test('expired upload session opens login and preserves explicit error', async () => {
    const app = harness(async () => response(401, '{"error":"请填写控制台访问令牌"}'));
    await assert.rejects(app.api('/images'), /访问令牌/);
    assert.equal(app.loginOpened, true);
});
test('binary upload preserves content type and parses real media reference', async () => {
    let sent;
    const app = harness(async (url, options) => {sent = {url, ...options}; return response(200, '{"id":"media-reference"}');});
    assert.equal((await app.api('/images', {method: 'POST', headers: {'Content-Type': 'image/png'}, body: 'binary'})).id, 'media-reference');
    assert.equal(sent.headers['Content-Type'], 'image/png');
    assert.equal(sent.body, 'binary');
});
