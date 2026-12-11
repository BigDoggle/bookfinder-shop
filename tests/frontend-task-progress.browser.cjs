// 延迟图片响应并推进任务状态，核对真实浏览器中的占位和进度，不使用模型配额。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {chromium} = require('playwright');

test('图片原位重试，任务完成画勾且刷新后不重播', async t => {
    const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
    t.after(() => browser.close());
    const page = await browser.newPage({viewport:{width:1280,height:800}});
    let done = false, attempts = 0, release;
    const gate = new Promise(r => { release = r; });
    const line = '按书名查询《高等数学》', final = '已核对第七版上下册';
    await page.addInitScript(() => localStorage.setItem('bookfinder-web-conversation','demo'));
    await page.route('**/api/**', async route => {
        const path = new URL(route.request().url()).pathname;
        if (path.includes('/images/')) {
            if (++attempts === 1) {
                await gate;
                return route.fulfill({status:503,body:''});
            }
            return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="250" height="400"/>'});
        }
        if (path.endsWith('/status')) return route.fulfill({json:{connected:true}});
        if (path.endsWith('/conversations')) return route.fulfill({json:[{id:'demo',title:'测试'}]});
        return route.fulfill({json:{conversation:{id:'demo',title:'测试'}, messages:[{seq:1,content:'找高数',media_ids:['a']}],
            replies:[], tasks:[{id:'job',revision:1,title:'高等数学',state:done?'done':'active',action:done?'found':'searching',
                caption:done?final:line,path:done?[line,final]:[line],anchor:{role:'user',seq:1}}]}});
    });
    await page.goto(process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774', {waitUntil:'domcontentloaded'});
    const image = page.locator('.message-image');
    await page.locator('[data-image-state="skeleton"]').waitFor();
    // 首次入场动画只改变位移；用布局尺寸检查是否为图片留出了空间。
    const size = () => image.evaluate(n => [n.offsetWidth,n.offsetHeight]);
    const before = await size();
    assert.ok(before.every(x=>x>0));
    release();
    await page.getByText('重新加载',{exact:true}).click();
    await page.locator('[data-image-state="ready"]').waitFor();
    assert.deepEqual(await size(),before);
    const card = page.locator('article[data-task-key="job"]');
    const surface = card.locator('.task-surface');
    const border = await surface.evaluate(n=>getComputedStyle(n).borderColor);
    await card.hover();
    assert.equal(await surface.evaluate(n=>getComputedStyle(n).borderColor),border);
    await card.locator('.task-summary').click();
    assert.deepEqual(await card.locator('.task-path li').allTextContents(),[line]);
    done = true;
    await page.waitForSelector('#completed-list .task-just-done');
    assert.deepEqual(await card.locator('.task-path li').allTextContents(),[line,final]);
    await page.reload();
    await page.waitForSelector('#completed-list [data-state="done"]');
    assert.equal(await card.evaluate(n=>n.classList.contains('task-just-done')),false);
});

// 保留正在播放的动画，比较接近终点和自然结束后的同一块像素。
// 暂停动画或截取随元素移动的区域，都会掩盖分数缩放下文字像素的跳变。
async function checkHoverEnd(page, card, x, y, clip) {
    await page.mouse.move(x,y);
    const surface = card.locator('.task-surface');
    // 检查实际画面有连续的中间态，避免只测两端而漏掉移动中的阶梯感。
    const frames = new Set();
    for (const fraction of [.15,.32,.5,.7,.999]) {
        await surface.evaluate(async (n,f) => {
            const move = n.getAnimations().find(a=>a.transitionProperty === 'transform');
            if (!move) throw new Error('没有触发卡面平移');
            move.playbackRate = .001;
            move.currentTime = move.effect.getTiming().duration * f;
            await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        },fraction);
        if (fraction < .999) frames.add((await page.screenshot({clip})).toString('base64'));
    }
    assert.equal(frames.size,4,'移动过程中标题应呈现不同的中间帧');
    const nearEnd = await page.screenshot({clip});
    await surface.evaluate(n => Promise.all(n.getAnimations().map(a => {
        a.updatePlaybackRate(1);
        return a.finished;
    })));
    const settled = await page.screenshot({clip});
    assert.ok(nearEnd.equals(settled), '悬浮过渡结束时卡片文字应保持同一画面');
}

test('单卡和堆叠卡悬浮命中稳定，分数缩放下移入和移出末帧文字不跳动', async t => {
    const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
    t.after(() => browser.close());
    for (const count of [1, 6]) {
        const page = await browser.newPage({viewport:{width:1280,height:800},deviceScaleFactor:count === 1 ? 1.25 : 1.5});
        try {
            await page.addInitScript(() => localStorage.setItem('bookfinder-web-conversation','demo'));
            await page.route('**/api/**', route => {
                const path = new URL(route.request().url()).pathname;
                const conversation = {id:'demo',title:'悬浮测试'};
                const tasks = Array.from({length:count}, (_, i) => ({
                    id:'job'+i,title:'测试任务'+i,state:'done',action:'found',caption:'核对完毕',path:[],revision:1
                }));
                const payload = path.endsWith('/status') ? {connected:true} : path.endsWith('/conversations') ?
                    [conversation] : {conversation,messages:[{seq:1,content:'测试',media_ids:[]}],replies:[],tasks};
                return route.fulfill({json:payload});
            });
            await page.goto(process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774');
            const card = page.locator('#completed-list .task-card').first();
            await card.waitFor();
            await page.evaluate(()=>document.fonts.ready);
            // 待抽屉就位后，指针停在卡片底边内一像素，检查动效全程的命中对象。
            await page.locator('.task-stack').evaluate(n => Promise.all(n.getAnimations().map(a=>a.finished)));
            // 首张任务可能与抽屉同时入场，等它落定后再取底边坐标。
            await card.evaluate(n => Promise.all(n.getAnimations().map(a=>a.finished)));
            const box = await card.boundingBox();
            const x = Math.floor(box.x + box.width/2), y = Math.floor(box.y + box.height - 1);
            await page.mouse.move(x,y);
            const result = await card.evaluate(async (n,{x,y}) => {
                const samples = [];
                const start = performance.now();
                do {
                    await new Promise(requestAnimationFrame);
                    samples.push({hit:n.contains(document.elementFromPoint(x,y)),top:n.querySelector('.task-summary').getBoundingClientRect().top});
                } while (performance.now() - start < 500);
                return {misses:samples.filter(v=>!v.hit).length, end:samples.at(-1).top};
            }, {x,y});
            assert.equal(result.misses,0, count+' 张卡片，悬浮期间鼠标离开了卡片范围');
            assert.ok(result.end < box.y, '卡面仍有上浮效果');
            await page.mouse.move(5,5);
            await page.waitForFunction(() => {
                const n = document.querySelector('#completed-list .task-card');
                return !n.matches(':hover') && Math.abs(n.firstElementChild.getBoundingClientRect().top - n.getBoundingClientRect().top) < .05;
            }, null, {timeout:3000});
            const title = await card.locator('.task-title').boundingBox();
            const clip = {x:Math.floor(title.x),y:Math.floor(title.y)-3,width:Math.ceil(title.width),height:Math.ceil(title.height)+5};
            // 拉长时间方便在负载较高的测试机上捕捉过渡，两端仍使用页面自己的样式。
            await card.locator('.task-surface').evaluate(n=>n.style.transitionDuration='1s');
            await checkHoverEnd(page,card,x,box.y+box.height/2,clip);
            await checkHoverEnd(page,card,5,5,clip);
        } finally { await page.close(); }
    }
});

test('任务角标、原位展开入口和定位按钮', async t => {
    const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
    t.after(()=>browser.close());
    for (const mobile of [false,true]) {
        const page = await browser.newPage({viewport:{width:mobile?390:1280,height:800},hasTouch:mobile,isMobile:mobile});
        try {
            const conversation = {id:'demo', title:'示例'};
            const states = [['active','searching','Working'],['waiting','need_input','Waiting'],['done','found','Done'],
                ['closed','not_found','Done'],['closed','cancelled','Closed'],['closed','unavailable','Unavailable']];
            await page.addInitScript(()=>localStorage.setItem('bookfinder-web-conversation','demo'));
            await page.route('**/api/**',r=>{
                const p=new URL(r.request().url()).pathname;
                return r.fulfill({json:p.endsWith('/status')?{connected:true}:p.endsWith('/conversations')?[conversation]:{
                    conversation,messages:[{seq:1,content:'列出任务',media_ids:[]}],replies:[],
                    tasks:states.map(([state,action],i)=>({id:'t'+i,title:'核对教材',state,action,revision:1,
                        caption:'',path:['核对书名'],anchor:{role:'user',seq:1}}))
                }});
            });
            await page.goto(process.env.BOOKFINDER_TEST_ORIGIN || 'http://127.0.0.1:8774');
            if (mobile) await page.locator('#toggle-tasks').click();
            const toggle = page.locator('#task-panel-toggle');
            await toggle.waitFor();
            const cards = page.locator('[data-task-key]');
            for (let i=0;i<states.length;i++)
                assert.equal(await cards.locator('.task-label').nth(i).textContent(),states[i][2]);
            assert.equal(await page.locator('[data-task-key="t3"] .task-action').textContent(),'未找到匹配结果');
            await cards.first().locator('.task-summary').click();
            const jump=cards.first().locator('.task-jump');
            await jump.waitFor();
            await page.evaluate(()=>document.fonts.ready);
            await cards.first().locator('.task-details').evaluate(n=>Promise.all(n.getAnimations().map(a=>a.finished)));
            const lineOffset=await jump.evaluate(b=>{
                const r=document.createRange(); r.selectNodeContents(b);
                const line=r.getBoundingClientRect(), box=b.getBoundingClientRect();
                return (line.top+line.bottom-box.top-box.bottom)/2;
            });
            assert.ok(Math.abs(lineOffset)<=2,'定位按钮文本行垂直居中');
            const details=cards.first().locator('.task-details');
            if (!mobile) {
                const resting=await jump.evaluate(n=>getComputedStyle(n).backgroundColor);
                await jump.hover();
                await jump.evaluate(n=>Promise.all(n.getAnimations().map(a=>a.finished)));
                assert.notEqual(await jump.evaluate(n=>getComputedStyle(n).backgroundColor),resting);
                // 在收起过半时重新展开，检查动画起点、交互状态和恢复后的高度。
                const heights=await details.evaluate(async n=>{
                    const button=n.previousElementSibling, height=()=>n.getBoundingClientRect().height;
                    const full=height();
                    button.click();
                    const slide=n.getAnimations().find(a=>a.transitionProperty==='grid-template-rows');
                    if (!slide || !n.inert) throw new Error('缺少收起过渡或仍可点击');
                    slide.currentTime=slide.effect.getTiming().duration/2;
                    const mid=height();
                    button.click();
                    const reversed=height();
                    await Promise.all(n.getAnimations().map(a=>a.finished));
                    return [full,mid,reversed,height()];
                });
                assert.ok(heights[1]>0 && heights[1]<heights[0]);
                assert.ok(Math.abs(heights[2]-heights[1])<=1 && Math.abs(heights[3]-heights[0])<=1);
            } else await page.emulateMedia({reducedMotion:'reduce'});
            await cards.first().locator('.task-summary').click();
            await details.evaluate(n=>Promise.all(n.getAnimations().map(a=>a.finished)));
            assert.ok(await details.evaluate(n=>n.inert && n.getBoundingClientRect().height===0));
            const before=await toggle.boundingBox();
            if (!mobile) {
                // 用真实点击反转尚未结束的滑动，逐帧检查同一个按钮与鼠标的命中位置。
                await toggle.evaluate(n=>{
                    const initial=n.getBoundingClientRect(), x=initial.x+initial.width/2, y=initial.y+initial.height/2;
                    window.cornerSamples=[];
                    function frame() {
                        const r=n.getBoundingClientRect();
                        window.cornerSamples.push([r.x-initial.x,r.y-initial.y,n.contains(document.elementFromPoint(x,y))]);
                        window.cornerFrame=requestAnimationFrame(frame);
                    }
                    frame();
                });
                for (const expanded of [false,true]) {
                    await page.mouse.click(before.x+before.width/2,before.y+before.height/2);
                    assert.equal(await toggle.getAttribute('aria-expanded'),String(expanded));
                    await page.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done))));
                }
                const samples=await page.evaluate(()=>{cancelAnimationFrame(window.cornerFrame);return window.cornerSamples;});
                assert.ok(samples.length >= 3 && samples.every(([dx,dy,hit])=>dx===0 && dy===0 && hit));
            }
            await toggle.click();
            if (mobile) {
                assert.equal(await toggle.isVisible(),false);
                await page.locator('#toggle-tasks').click();
                await toggle.waitFor();
                continue;
            }
            await page.mouse.move(200,400);
            const opacity = v=>page.waitForFunction(v=>+getComputedStyle(document.getElementById('task-panel-toggle')).opacity===v,v);
            await opacity(0);
            const after=await toggle.boundingBox();
            assert.ok(Math.abs(before.x-after.x)<1 && Math.abs(before.y-after.y)<1);
            await page.mouse.move(after.x-5,after.y+after.height/2);
            await opacity(1);
            await toggle.click();
            assert.equal(await toggle.getAttribute('aria-label'),'收起任务');
            // 用键盘收起后，焦点应落在原位置可见的展开入口。
            await page.mouse.move(200,400);
            await toggle.focus();
            await page.keyboard.press('Enter');
            assert.equal(await toggle.evaluate(n=>n===document.activeElement),true);
            await opacity(1);
            await page.keyboard.press('Enter');
            assert.equal(await toggle.evaluate(n=>n===document.activeElement),true);
            await page.locator('#brand').click();
            assert.equal(await toggle.isVisible(),false);
        } finally { await page.close(); }
    }
});
