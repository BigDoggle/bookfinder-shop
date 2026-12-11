// 手动浏览器回归。仅从本机服务加载静态资源，所有会话接口由测试接管。
const assert = require('node:assert/strict');
const {test} = require('node:test');
const {chromium} = require('playwright');
const base = process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774';
const rows = ['A', 'B', 'C', 'D'].map(id => ({id, title: '对话' + id}));

for (const mobile of [false, true]) {
    test(mobile ? '窄屏与减少动态效果' : '桌面历史对话切换', async t => {
        const browser = await chromium.launch({channel: process.env.BROWSER_CHANNEL || 'msedge'});
        t.after(() => browser.close());
        const page = await browser.newPage({
            viewport: mobile ? {width: 390, height: 844} : {width: 1280, height: 800},
            reducedMotion: mobile ? 'reduce' : 'no-preference',
        });
        const errors = [], pending = new Map(), failures = new Set(), removed = new Set();
        page.on('pageerror', e => errors.push(e.message));
        await page.addInitScript(() => localStorage.setItem('bookfinder-web-conversation', 'A'));
        function hold(id) {
            let release;
            pending.set(id, new Promise(resolve => { release = resolve; }));
            return () => {pending.delete(id); release();};
        }
        await page.route('**/api/**', async route => {
            const path = new URL(route.request().url()).pathname;
            if (path === '/api/status') return route.fulfill({json:{connected:true}});
            if (path === '/api/conversations') {
                return route.fulfill({json:rows.filter(row => !removed.has(row.id))});
            }
            const id = path.split('/').pop();
            assert.ok(rows.some(row => row.id === id));
            if (pending.has(id)) await pending.get(id);
            if (removed.has(id)) return route.fulfill({status:404, json:{detail:'会话不存在'}});
            if (failures.has(id)) return route.fulfill({status:503, json:{detail:'测试失败'}});
            return route.fulfill({json:{
                conversation:{id, title:'对话' + id}, messages:id === 'D' ? [] : [
                    ...(id === 'A' ? Array.from({length:40}, (_, i) => ({seq:i + 1, content:'历史消息 ' + i})) : []),
                    {seq:41, content:'正文' + id},
                ],
                replies:[], tasks:[], running:false,
            }});
        });
        const shown = selector => page.locator(selector).isVisible();
        const open = async id => {
            await page.locator('#toggle-sidebar').click();
            await page.locator('.conversation-row[data-cid="' + id + '"] .conversation-title').click();
        };
        const ready = id => page.locator('#message-list .bubble').filter({hasText:'正文' + id}).waitFor();
        const endA = hold('A');
        // 阻住启动脚本，让浏览器真实绘制静态 HTML；只在初始化后断言会漏掉首页首帧。
        let startApp;
        const scriptGate = new Promise(resolve => { startApp = resolve; });
        await page.route('**/static/app.js', async route => { await scriptGate; await route.continue(); });
        await page.goto(base, {waitUntil:'commit'});
        await page.locator('#composer').waitFor({state:'attached'});
        const beforeBoot = await page.evaluate(async () => {
            const frames = [];
            for (let i = 0; i < 4; i++) {
                await new Promise(requestAnimationFrame);
                frames.push(document.querySelector('#chat').classList.contains('is-empty') ||
                    document.querySelector('#welcome').getBoundingClientRect().height > 0);
            }
            return frames;
        });
        startApp();
        assert.deepEqual(beforeBoot, [false, false, false, false]);
        await page.locator('#history-skeleton').waitFor();
        assert.equal(await shown('#welcome'), false);
        assert.equal(await page.locator('#history-skeleton i').count(), 3);
        const bottom = () => page.locator('#composer').evaluate(n => n.getBoundingClientRect().bottom);
        const initial = await bottom();
        endA(); await ready('A');
        assert.ok(Math.abs(initial - await bottom()) < 1);
        const repository = page.locator('.source-repository');
        assert.equal(await repository.isVisible(), false);

        if (!mobile) {
            const tooltip = page.locator('#button-tooltip');
            await page.locator('#toggle-sidebar').click();
            const row = page.locator('.conversation-row[data-cid="A"]');
            await row.locator('.conversation-more').hover();
            await page.locator('#button-tooltip[data-visible]').waitFor();
            assert.equal(await tooltip.textContent(), '对话操作');
            await row.locator('.conversation-title').hover();
            await page.waitForTimeout(300);
            assert.equal(await tooltip.getAttribute('data-visible'), null);
            await page.keyboard.press('Escape');
        }

        // 点击箭头后记录实际绘制的帧，防止滚动途中出现「隐藏 → 重现 → 隐藏」。
        await page.locator('#messages').evaluate(n => {n.scrollTop = 0;});
        await page.locator('#jump-latest').waitFor();
        await page.evaluate(() => {
            const arrow = document.querySelector('#jump-latest'), box = document.querySelector('#messages');
            window.jumpFrames = [];
            arrow.addEventListener('click', () => {
                function frame() {
                    window.jumpFrames.push(arrow.hidden);
                    if (!arrow.hidden || box.scrollHeight - box.clientHeight - box.scrollTop > 1) requestAnimationFrame(frame);
                }
                requestAnimationFrame(frame);
            }, {once:true});
        });
        await page.locator('#jump-latest').click();
        await page.waitForFunction(() => {
            const box = document.querySelector('#messages');
            return window.jumpFrames.at(-1) && box.scrollHeight - box.clientHeight - box.scrollTop <= 1;
        });
        const jumpFrames = await page.evaluate(() => window.jumpFrames);
        assert.ok(jumpFrames.slice(jumpFrames.indexOf(true)).every(Boolean), '回到底部时箭头不应重新出现');

        const endB = hold('B');
        await page.evaluate(() => {
            window.switchFrames = [];
            document.querySelector('#conversations').addEventListener('click', () => {
                function sample() {
                    const list = document.querySelector('#message-list');
                    const skeleton = document.querySelector('#history-skeleton');
                    window.switchFrames.push({
                        home: document.querySelector('#welcome').getBoundingClientRect().height > 0 ||
                            document.querySelector('#chat').classList.contains('is-empty'),
                        visible: !skeleton.hidden || (list.textContent.includes('正文A') && +getComputedStyle(list).opacity > .5),
                    });
                    if (skeleton.hidden) requestAnimationFrame(sample);
                }
                requestAnimationFrame(sample);
            }, {once:true});
        });
        await open('B'); await page.locator('#history-skeleton').waitFor();
        const frames = await page.evaluate(() => window.switchFrames);
        assert.ok(frames.length > 0 && frames.every(f => !f.home && f.visible));
        assert.equal(await shown('#welcome'), false);
        assert.equal(await page.locator('.conversation-title[aria-current=true]').textContent(), '对话B');
        assert.ok(Math.abs(initial - await bottom()) < 1);
        assert.equal(await page.locator('#message-list').innerText(), '');
        // B 的响应最后到达，C 快速完成时不应绘制占位气泡。
        await page.evaluate(() => {
            window.skeletonShows = 0;
            new MutationObserver(() => {
                if (!document.querySelector('#history-skeleton').hidden) window.skeletonShows++;
            }).observe(document.querySelector('#history-skeleton'), {attributes:true, attributeFilter:['hidden']});
        });
        await open('C'); await ready('C');
        assert.equal(await page.evaluate(() => window.skeletonShows), 0);
        const late = page.waitForResponse(r => new URL(r.url()).pathname === '/api/conversations/B');
        endB(); await late; await page.waitForTimeout(75);
        assert.equal(await page.locator('#message-list').innerText(), '正文C');

        failures.add('B');
        await open('B'); await page.locator('#retry-history').waitFor();
        assert.equal(await shown('#welcome'), false);
        assert.equal(await shown('#history-skeleton'), false);
        await page.locator('#input').fill('保留输入');
        assert.ok(await page.locator('#send').isDisabled());
        failures.delete('B');
        await page.locator('#retry-history').click(); await ready('B');
        assert.equal(await page.locator('#input').inputValue(), '保留输入');
        assert.ok(await page.locator('#send').isEnabled());
        await open('D'); await page.locator('#welcome').waitFor();
        await open('A'); await ready('A');
        await page.locator('#new-chat').click(); await page.locator('#welcome').waitFor();
        await repository.waitFor();
        assert.equal((await repository.innerText()).trim(), 'GitHub');
        assert.equal(await repository.getAttribute('href'), 'https://github.com/BigDoggle/bookfinder-shop');
        assert.equal(await repository.getAttribute('target'), '_blank');
        const corner = await repository.boundingBox();
        const viewport = page.viewportSize();
        assert.ok(corner.y < 40 && viewport.width - corner.x - corner.width < 40);
        assert.equal(await shown('#history-skeleton'), false);
        removed.add('C');
        await page.locator('#toggle-sidebar').click();
        await page.locator('.conversation-row[data-cid="C"]').waitFor({state:'detached'});
        // 模拟浏览器仍保存旧工作区的会话编号，启动时应回到可发送消息的空白对话。
        removed.add('A');
        await page.reload();
        await page.locator('#welcome').waitFor();
        assert.equal(await page.evaluate(() => localStorage.getItem('bookfinder-web-conversation')), null);
        assert.equal(await shown('#history-error'), false);
        assert.deepEqual(errors, []);
    });
}
