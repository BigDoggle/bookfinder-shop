"""只读付款核验探针；会话、订单标识与筛选后的样本仅加密保存。"""
import asyncio,json,re
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
import websockets
from bookfinder_shop.channels.xianyu.session import Session,atomic_private
from bookfinder_shop.channels.xianyu.connection import Connection
from bookfinder_shop.channels.xianyu.protocol import registration,sync_frame,decode,ChannelError
ROOT=Path('.local/xianyu')
def hints(v):
 found=set()
 def walk(x,depth=0):
  if depth>10:return
  if isinstance(x,dict):
   for k,y in x.items():
    if k in ('orderId','bizOrderId','order_id') and re.fullmatch(r'\d{10,32}',str(y)):found.add(str(y))
    walk(y,depth+1)
  elif isinstance(x,list):
   for y in x[:60]:walk(y,depth+1)
  elif isinstance(x,str):
   if len(x)>100000:return
   if x[:1] in ('{','['):
    try:walk(json.loads(x),depth+1)
    except ValueError:pass
   if 'orderId=' in x or 'bizOrderId=' in x or ('order' in x and 'id=' in x):
    u=urlsplit(x)
    if u.scheme=='fleamarket' or u.hostname in ('www.goofish.com','h5.m.goofish.com','h5.m.taobao.com'):
     for k,y in parse_qs(u.query).items():
      if k in ('orderId','bizOrderId') or (k=='id' and 'order' in u.path.lower()):
       found.update(z for z in y if re.fullmatch(r'\d{10,32}',z))
 walk(v);return found
async def main():
 s=Session(ROOT);conn=None;ids=set();snapshots=[]
 async def push(v):
  for e in v.get('body',{}).get('syncPushPackage',{}).get('data',[]):
   try:ids.update(hints(decode(e.get('data'))))
   except ChannelError:pass
 try:
  token=await s.token();cookies='; '.join(f'{c.name}={c.value}' for c in s.client.cookies.jar if c.domain.lstrip('.')=='goofish.com' or c.domain.endswith('.goofish.com'))
  async with websockets.connect('wss://wss-goofish.dingtalk.com/',additional_headers={'Cookie':cookies,'User-Agent':s.user_agent,'Origin':'https://www.goofish.com'},ping_interval=None,proxy=None,open_timeout=15) as ws:
   conn=Connection(ws,push,None);await conn.start();await conn.activate(registration(token,s.device,s.user_agent),sync_frame(s.since));await asyncio.sleep(3)
   print({'order_hint_count':len(ids)},flush=True)
  await conn.close();conn=None
  for oid in sorted(ids):
   try:
    r=await s.signed('mtop.idle.web.trade.order.detail',{'tid':oid});d=r.get('data',{})
    print({'detail_success':True,'data_keys':sorted(d),'status':d.get('status'),'utarg_keys':sorted(d.get('utArgs',{})),'status_name':d.get('utArgs',{}).get('orderStatusName'),'components':[{'render':c.get('render'),'keys':sorted(c.get('data',{}))} for c in d.get('components',[]) if isinstance(c,dict)]},flush=True)
    # 原始响应不保存；去除地址等无关个人信息，只收集开发核验需要的交易字段。
    filtered={k:d[k] for k in ('status','utArgs','orderId','bizOrderId','buyerId','sellerId','itemId','refundStatus') if k in d}
    filtered['components']=[{'render':c.get('render'),'data':{k:v for k,v in c.get('data',{}).items() if k in ('buyerId','sellerId','buyerInfo','sellerInfo','itemInfo','priceInfo','orderInfo','tradeInfo')}} for c in d.get('components',[]) if isinstance(c,dict)]
    snapshots.append({'order_id':oid,'data':filtered})
   except ChannelError as e:print({'detail_success':False,'code':e.code},flush=True)
  atomic_private(ROOT/'payment-probe.enc',s.cipher.encrypt(json.dumps(snapshots,ensure_ascii=False).encode()))
 except Exception as e:print({'error_type':type(e).__name__,'code':e.code if isinstance(e,ChannelError) else 'PROBE_FAILED'},flush=True)
 finally:
  if conn:await conn.close()
  await s.close()
asyncio.run(main())
