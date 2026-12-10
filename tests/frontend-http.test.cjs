// 执行实际前端请求与消息渲染，不复制实现。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/bookfinder_shop/agent/static/app.js'), 'utf8');
const apiSource = source.slice(source.indexOf('async function api('), source.indexOf('\nfunction sidebar'));
const staticRoot = path.join(__dirname, '../src/bookfinder_shop/agent/static');
const markdownContext = vm.createContext({URL, markdownit: require(path.join(staticRoot, 'markdown-it.min.js'))});
vm.runInContext(fs.readFileSync(path.join(staticRoot, 'message-markdown.js'), 'utf8'), markdownContext);
const renderAssistant = markdownContext.BookfinderMarkdown.renderAssistant;

function harness(fetch) {
    const context = {fetch};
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
test('missing conversation preserves the service error', async () => {
    const app = harness(async () => response(404, '{"detail":"会话不存在"}'));
    await assert.rejects(app.api('/images'), /会话不存在/);
});
test('binary upload preserves content type and parses real media reference', async () => {
    let sent;
    const app = harness(async (url, options) => {sent = {url, ...options}; return response(200, '{"id":"media-reference"}');});
    assert.equal((await app.api('/images', {method: 'POST', headers: {'Content-Type': 'image/png'}, body: 'binary'})).id, 'media-reference');
    assert.equal(sent.headers['Content-Type'], 'image/png');
    assert.equal(sent.body, 'binary');
});

test('assistant renders Chinese emphasis, headings, lists, tables and code', () => {
    const {html} = renderAssistant([
        '## 周末安排', '', '**第一天**看展', '', '1. 上午出发', '2. 下午回程', '',
        '| 时间 | 事项 |', '| :---: | --- |', '| 上午 | 散步 |', '',
        '```text', 'A < B', '```',
    ].join('\n'));
    assert.match(html, /<h2>周末安排<\/h2>/);
    assert.match(html, /<strong>第一天<\/strong>看展/);
    assert.match(html, /<ol>/);
    assert.match(html, /class="markdown-table"/);
    assert.match(html, /<th class="align-center">时间<\/th>/);
    assert.match(html, /<pre><code class="language-text">A &lt; B/);
});

test('assistant renders HTTPS links and escapes raw HTML', () => {
    const {html} = renderAssistant('[说明](https://example.org/docs)\n\n<b>原文</b>\n\n'
        + '[本地文件](file:///example.pdf)\n\n![配图](https://example.org/photo.png)');
    assert.match(html, /href="https:\/\/example.org\/docs" target="_blank" rel="noopener noreferrer"/);
    assert.match(html, /&lt;b&gt;原文&lt;\/b&gt;/);
    assert.doesNotMatch(html, /href="file:|<img/);
});

test('only the recorded book sources use the source buttons', () => {
    const url = 'https://example.org/book';
    const {html, sources} = renderAssistant('**找到这本书**\n\n' + url, [url]);
    assert.match(html, /<strong>找到这本书<\/strong>/);
    assert.doesNotMatch(html, /example.org/);
    assert.equal(sources[0].href, url);
    const ordinary = renderAssistant('```\n' + url + '\n```');
    assert.match(ordinary.html, /<pre><code>https:\/\/example.org\/book/);
    assert.equal(ordinary.sources.length, 0);
});
