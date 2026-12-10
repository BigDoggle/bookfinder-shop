// 从本地加载页面，固定会话和设备时区，验证两侧消息使用各自的真实时间。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
for (const width of [1280, 390]) {
    test('消息复制、时间和发送框布局 ' + width, async t => {
        const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
        t.after(() => browser.close());
        const context = await browser.newContext({viewport:{width,height:800},hasTouch:width===390,
            timezoneId:'Asia/Shanghai',permissions:['clipboard-read','clipboard-write']});
        const page = await context.newPage();
        // 上海已到 11 日零点，UTC 仍是 10 日，覆盖本地日期边界。
        await page.clock.setFixedTime(new Date('2026-12-10T16:01:00Z'));
        const user = '帮我找一本书', reply = '**第四版**\n\nhttps://example.org/result';
        await page.addInitScript(() => localStorage.setItem('bookfinder-web-conversation','sample'));
        await page.route('**/api/**', route => {
            const path = new URL(route.request().url()).pathname;
            if (path.endsWith('/status')) return route.fulfill({json:{connected:true}});
            if (path.endsWith('/conversations')) return route.fulfill({json:[{id:'sample',title:'复制测试'}]});
            return route.fulfill({json:{conversation:{title:'复制测试'},tasks:[],
                messages:[{seq:1,content:user,created_at:'2026-12-10T15:59:50Z'}],
                replies:[{input_seq:1,content:reply,created_at:'2026-12-10T16:00:01Z'}]}});
        });
        await page.goto(process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774');
        await page.locator('.assistant .bubble').waitFor();
        // 等字体和任务区定位完毕，避免把首次布局变化算作悬浮导致的移动。
        await page.evaluate(()=>document.fonts.ready);
        await page.locator('#workspace').evaluate(n=>Promise.all(n.getAnimations().map(a=>a.finished)));
        const composer = page.locator('#composer');
        const layout = () => page.evaluate(() => {
            const rect = id => document.getElementById(id).getBoundingClientRect();
            const c = rect('composer'), feed = rect('message-list');
            return {left:feed.left-c.left,right:c.right-feed.right,gap:c.top-rect('messages').bottom,
                shadow:getComputedStyle(document.getElementById('composer')).boxShadow};
        });
        for (const [role, original, date] of [['user',user,'12月10日 23:59'],['assistant',reply,'00:00']]) {
            const row = page.locator('.message.'+role);
            const bounds = await composer.boundingBox();
            assert.equal(await row.locator('time').textContent(),date);
            if (width===390) {
                await row.locator('.bubble').tap();
                assert.equal(await row.locator('.message-meta').evaluate(n=>getComputedStyle(n).opacity),'0');
                continue;
            }
            {
                assert.equal(await row.locator('.message-meta').evaluate(n=>getComputedStyle(n).opacity),'0');
                await row.locator('.bubble').hover();
            }
            await page.waitForFunction(role=>getComputedStyle(document.querySelector('.'+role+' .message-meta')).opacity==='1',role);
            assert.equal(await row.locator('time').textContent(),date);
            await row.getByRole('button',{name:'复制消息'}).click();
            assert.equal((await page.evaluate(()=>navigator.clipboard.readText())).replace(/\r\n/g,'\n'),original);
            await row.locator('.bubble').click();
            await page.mouse.move(0,0);
            await page.waitForFunction(role=>getComputedStyle(document.querySelector('.'+role+' .message-meta')).opacity==='0',role);
            assert.deepEqual(await composer.boundingBox(),bounds);
        }
        if (width===1280) {
            // 同一页面留到次年，无需重新载入历史消息。
            await page.clock.setFixedTime(new Date('2026-12-31T16:01:00Z'));
            const row = page.locator('.message.assistant');
            await row.locator('.bubble').hover();
            assert.equal(await row.locator('time').textContent(),'2026年12月11日 00:00');
        }
        // 等任务区的展开过渡结束，再测量两个列宽。
        await page.locator('#workspace').evaluate(n=>Promise.all(n.getAnimations().map(a=>a.finished)));
        for (const focus of [false,true]) {
            if(focus) await page.locator('#input').focus();
            const g=await layout();
            assert.ok(g.left>0 && g.right>0 && Math.abs(g.left-g.right)<1);
            assert.ok(Math.abs(g.gap)<1);
            assert.notEqual(g.shadow,'none');
        }
    });
}
