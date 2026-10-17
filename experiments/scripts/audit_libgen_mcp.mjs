// 实测公开发布的 MCP 二进制；凭据不继承，输出与临时文件限定在本项目。
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { writeFile, mkdir } from 'node:fs/promises';
import path from 'node:path';
const root = path.resolve(import.meta.dirname, '../..');
const env = { ...process.env };
for (const key of Object.keys(env)) if (/^(LIBGEN_|OTEL_|ZLIBRARY_|ANNAS_)/.test(key)) delete env[key];
Object.assign(env, { LIBGEN_MCP_TIMEOUT:'5s', LIBGEN_MCP_ACTION_TIMEOUT:'50s',
  LIBGEN_MCP_RETRY_ATTEMPTS:'1', LIBGEN_MCP_LOG_LEVEL:'error' });
const folder = path.join(root, 'var/runs/mcp');
await mkdir(folder, {recursive:true});
const transport = new StdioClientTransport({
  command:path.join(root,'var/tools/libgen-mcp/libgen-mcp.exe'),
  args:['--transport','stdio','--download-dir',path.join(root,'var/tmp/mcp-downloads')],
  env, cwd:root, stderr:'pipe'
});
const client = new Client({name:'bookshop-source-audit',version:'0.1.0'});
const downloadMode=process.argv.includes('--download');
const extraMode=process.argv.includes('--additional');
const recordName=downloadMode?'libgen-mcp-download.json':extraMode?'libgen-mcp-additional.json':'libgen-mcp-live.json';
const result = {checked_at:new Date().toISOString(), credentials:false, calls:[]};
let diagnostics='';
try {
  transport.stderr?.on('data',chunk=>{diagnostics+=String(chunk)});
  await client.connect(transport);
  result.server=client.getServerVersion();
  result.tools=(await client.listTools()).tools;
  if(!downloadMode) await writeFile(path.join(folder,'libgen-mcp-tools.json'),JSON.stringify(result,null,2));
  console.log(JSON.stringify({server:{name:result.server.name,version:result.server.version},tools:result.tools.map(t=>t.name)}));
  const scenarios=downloadMode?[
    {name:'download',arguments:{md5:'ca720410bb83c58f930a30e6e0947963',source:'libgen',filename:'legal-reasoning-libgen.pdf'}},
    {name:'download',arguments:{md5:'ca720410bb83c58f930a30e6e0947963',source:'annas',annas_member:false,filename:'legal-reasoning-anna-ipfs.pdf'}},
  ]:extraMode?[
    {name:'search',arguments:{query:'国际组织',results_per_page:25,extra_sources:'always',search_in:['title']}},
    {name:'search',arguments:{query:'9787040592849',results_per_page:25,extra_sources:'always',search_in:['isbn']}},
    {name:'search',arguments:{query:'Artificial Intelligence Legal Issues Policy Practical Strategies',results_per_page:25,extra_sources:'always',search_in:['title']}},
    {name:'search',arguments:{query:'Research Handbook on Intellectual Property Licensing',results_per_page:25,extra_sources:'always',search_in:['title']}},
  ]:process.argv.includes('--search') ? [
    {name:'search',arguments:{query:'9787040500974',results_per_page:25,extra_sources:'always',search_in:['isbn']}},
    {name:'search',arguments:{query:'Advanced Introduction to Legal Reasoning',results_per_page:25,extra_sources:'always',search_in:['title']}},
  ]:[];
  for (const call of scenarios) {
    const start=Date.now();
    try {result.calls.push({...call,response:await client.callTool(call,undefined,{timeout:60000}),elapsed_ms:Date.now()-start});}
    catch(error){result.calls.push({...call,error:error.message,elapsed_ms:Date.now()-start});}
    await writeFile(path.join(folder,recordName),JSON.stringify(result,null,2));
    const latest=result.calls.at(-1);
    console.log(JSON.stringify({name:call.name,arguments:call.arguments,error:latest.error,isError:latest.response?.isError,
      results:latest.response?.structuredContent?.results?.map(r=>({title:r.title,md5:r.md5,year:r.year,extension:r.extension})),
      structuredContent:downloadMode?latest.response?.structuredContent:undefined,elapsed_ms:latest.elapsed_ms}));
  }
} catch(error) {result.error=error.message;console.log(JSON.stringify({error:result.error}));}
finally {await client.close();result.stderr_tail=diagnostics.slice(-3000);await writeFile(path.join(folder,recordName),JSON.stringify(result,null,2));}
