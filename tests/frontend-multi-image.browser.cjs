// 启动临时 SQLite 实例并暂停测试会话，真实上传与回显不调用外部模型。
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const {createInterface} = require('node:readline');
const path = require('node:path');
const {chromium} = require('playwright');

test('四个附件经真实上传、预览和刷新后仍保持顺序', {timeout:60000}, async t => {
    const root = path.resolve(__dirname,'..');
    const python = process.env.PYTHON || path.join(root,'.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python');
    const script = `
import socket, tempfile, threading, sys
from pathlib import Path
import uvicorn
from bookfinder_shop.agent.settings import Settings
from bookfinder_shop.agent.web import create_app
with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
    root = Path(temp)
    settings = Settings(None, "test-only", storage_root=root, log_root=root/"logs", sqlite_path=root/"web.sqlite3")
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    server = uvicorn.Server(uvicorn.Config(create_app(settings), log_level="error"))
    def stop_on_eof():
        sys.stdin.read()
        server.should_exit = True
    threading.Thread(target=stop_on_eof, daemon=True).start()
    print(sock.getsockname()[1], flush=True)
    server.run(sockets=[sock])
`;
    const env = {...process.env};
    for (const key of Object.keys(env)) {
        if (/^(FEISHU_|ZLIBRARY_|LIBGEN_MCP_|BOOKFINDER_|DEEPSEEK_|API_KEY_DEEPSEEK$)/.test(key)) delete env[key];
    }
    const child = spawn(python,['-c',script],{cwd:root, env, windowsHide:true, stdio:['pipe','pipe','inherit']});
    const done = once(child,'exit');
    t.after(async () => { child.stdin.end(); await done; });
    const lines = createInterface({input:child.stdout});
    const [port] = await Promise.race([once(lines,'line'),done.then(()=>{throw Error('测试服务启动失败');})]);
    const origin = 'http://127.0.0.1:'+port;
    const browser = await chromium.launch({channel:process.env.BROWSER_CHANNEL || 'msedge'});
    t.after(()=>browser.close());
    const page = await browser.newPage();
    await page.goto(origin);
    const res = await page.request.post(origin+'/api/conversations');
    assert.ok(res.ok());
    const cid = (await res.json()).id, api = origin+'/api/conversations/'+cid;
    assert.ok((await page.request.post(api+'/mode',{data:{paused:true}})).ok());
    await page.evaluate(id=>localStorage.setItem('bookfinder-web-conversation',id),cid);
    await page.reload();
    await page.locator('#resume').waitFor();
    const files = await page.evaluate(()=>{
        const canvas=document.createElement('canvas');
        const ctx=canvas.getContext('2d');
        return ['red','blue','red','green'].map(color=>{
            canvas.width=color==='blue' ? 1200 : 600; canvas.height=800;
            ctx.fillStyle=color; ctx.fillRect(0,0,canvas.width,canvas.height);
            return canvas.toDataURL('image/png').split(',')[1];
        });
    });
    const inputFiles = files.map((f,i)=>({
        name:i+'.png',mimeType:'image/png',buffer:Buffer.from(f,'base64')
    }));
    await page.locator('#image-files').setInputFiles([...inputFiles,inputFiles[0]]);
    await page.getByText(/这批未添加/).waitFor();
    assert.equal(await page.locator('#attachments img').count(),0);
    await page.locator('#image-files').setInputFiles(inputFiles);
    assert.equal(await page.locator('#attachments img').count(),4);
    await page.locator('#input').fill('请看这四张图');
    await page.locator('#send').click();
    const images = page.locator('.message.user .message-gallery img');
    await images.nth(3).waitFor();
    const data = (await (await page.request.get(api)).json()).messages[0];
    const ids = data.media_ids;
    assert.equal(ids.length,4);
    assert.equal(ids[0],ids[2]);
    assert.equal(new Set(ids).size,3);
    for (const width of [1280,390]) {
        await page.setViewportSize({width,height:800});
        await page.reload();
        await images.nth(3).waitFor();
        assert.deepEqual(await images.evaluateAll(nodes=>nodes.map(n=>n.src.split('/').pop())),ids);
        const boxes=await images.evaluateAll(nodes=>nodes.map(n=>n.getBoundingClientRect().toJSON()));
        assert.ok(boxes[0].width<=140 && boxes[0].top===boxes[1].top && boxes[2].top>boxes[0].top);
        for (let i=0;i<ids.length;i++) {
            assert.ok(await images.nth(i).evaluate(n=>{
                const box=n.parentElement.getBoundingClientRect(), img=n.getBoundingClientRect();
                return getComputedStyle(n).objectFit==='cover' && Math.abs(box.width-box.height)<1 &&
                    Math.abs(img.width-box.width)<1 && Math.abs(img.height-box.height)<1;
            }));
            await images.nth(i).click();
            await page.waitForFunction(id=>{const n=document.querySelector('#preview-photo');return n.src.endsWith('/'+id) && n.complete && n.naturalHeight===800;},ids[i]);
            assert.ok(await page.locator('#preview-photo').evaluate(n=>
                Math.abs(n.clientWidth/n.clientHeight - n.naturalWidth/n.naturalHeight)<.01));
            await page.keyboard.press('Escape');
        }
    }
});
