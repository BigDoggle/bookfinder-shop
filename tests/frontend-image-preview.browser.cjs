// 使用本地前端和模拟附件，覆盖双方发图，不写入真实会话。
const {chromium} = require('playwright');
const {test} = require('node:test');
const assert = require('node:assert/strict');

for (const width of [1280, 390]) {
    test('聊天图片原位预览，视口宽度 ' + width, async t => {
        const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
        t.after(() => browser.close());
        const page = await browser.newPage({viewport:{width,height:800},hasTouch:width === 390});
        await page.addInitScript(() => localStorage.setItem('bookfinder-web-conversation','sample'));
        await page.route('**/api/**', route => {
            const path = new URL(route.request().url()).pathname;
            if (path.includes('/images/')) return route.fulfill({contentType:'image/svg+xml',
                body:'<svg xmlns="http://www.w3.org/2000/svg" width="1450" height="1660"><rect width="100%" height="100%" fill="navy"/></svg>'});
            if (path.endsWith('/status')) return route.fulfill({json:{connected:true}});
            if (path.endsWith('/conversations')) return route.fulfill({json:[{id:'sample',title:'预览'}]});
            return route.fulfill({json:{conversation:{id:'sample',title:'预览'},tasks:[],
                messages:Array.from({length:25},(_,i)=>({seq:i+1,content:'消息 '+i,media_ids:i===20?['cover']:[]})),
                replies:[{input_seq:21,content:'封面',images:[{id:'scan'}]}]}});
        });
        await page.goto(process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774');
        const dialog = page.getByRole('dialog',{name:'图片预览'});
        await page.waitForFunction(()=>document.querySelectorAll('.chat-image').length===2 &&
            [...document.querySelectorAll('.chat-image')].every(n=>n.naturalWidth===1450));
        const scroll = () => page.locator('#messages').evaluate(n=>n.scrollTop);
        for (const [role,id] of [['user','cover'],['assistant','scan']]) {
            const link=page.locator('.message.'+role+' .message-image');
            await link.evaluate(n => {
                n.scrollIntoView({block:'center',behavior:'instant'});
                n.focus({preventScroll:true});
            });
            const before=await scroll();
            assert.ok(await link.evaluate(n=>parseFloat(getComputedStyle(n).borderRadius)>=24));
            if (width===390) {
                const box = await link.boundingBox();
                await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2);
            } else await link.press('Enter');
            await dialog.waitFor();
            const photo=page.locator('#preview-photo');
            assert.ok((await photo.getAttribute('src')).endsWith('/images/'+id));
            await page.waitForFunction(()=>document.querySelector('#preview-photo').naturalWidth===1450);
            assert.ok((await photo.boundingBox()).width<width);
            await page.locator('#preview-zoom').click();
            // 入场缩放会暂时改变可见宽度；原始尺寸应在动画结束后测量。
            await page.locator('#preview-zoom').evaluate(n => Promise.all(n.getAnimations().map(a => a.finished)));
            assert.equal(Math.round((await photo.boundingBox()).width),1450);
            await page.locator('#preview-zoom').press('Enter');
            assert.ok((await photo.boundingBox()).width<width);
            if(role==='user') await page.keyboard.press('Escape');
            else await page.locator('.preview-stage').click({position:{x:5,y:5}});
            await dialog.waitFor({state:'hidden'});
            assert.equal(await scroll(), before);
            assert.equal(page.context().pages().length,1);
        }
        await page.locator('.message.assistant .message-image').click();
        await page.getByRole('button',{name:'关闭图片预览'}).click();
        await dialog.waitFor({state:'hidden'});
    });
}
