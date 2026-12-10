import json,time,urllib.request,urllib.parse,urllib.error,concurrent.futures,sys
from pathlib import Path
from datetime import datetime,timezone
sys.stdout.reconfigure(encoding='utf-8')
ROOT=Path(__file__).resolve().parent.parent/'outputs'/'wallet_research';ROOT.mkdir(parents=True,exist_ok=True)
ACCOUNTS={'weatherclown':'0xf393323ccc3136b4d385eb5e2d80db2aea890459','241532532432':'0xce0b1054a2adb61a3efe8bcd42acc8d40154b974','third':'0x65f7226a82e093e5115e47ec2f4f7e733cd28b98'}
CUTOFF=int(time.time())
def get(url):
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=40) as r:return json.load(r)
        except Exception:
            if attempt==3:raise
            time.sleep(2*(attempt+1))
def pages(name,route,params,label):
    folder=ROOT/name;folder.mkdir(exist_ok=True)
    rows=[];cursor=None;seen=set();count=0
    while True:
        q={**params,'limit':500}
        if cursor:q['cursor']=cursor
        url='https://data-api.polymarket.com/v2/'+route+'?'+urllib.parse.urlencode(q)
        data=get(url);count+=1
        (folder/f'{label}_page_{count:04}.json').write_text(json.dumps({'url':url,'received':datetime.now(timezone.utc).isoformat(),'response':data},ensure_ascii=False),encoding='utf-8')
        rows.extend(data['data'] or []);nxt=data.get('pagination',{}).get('next_cursor')
        if count%10==0:print(name,label,count,len(rows),flush=True)
        if not nxt:break
        if nxt in seen:raise RuntimeError('Cursor repeated')
        seen.add(nxt);cursor=nxt
        time.sleep(.10)
    (folder/(label+'.json')).write_text(json.dumps(rows,ensure_ascii=False),encoding='utf-8')
    print(name,label,'COMPLETE',len(rows),flush=True)
    return {'rows':len(rows),'pages':count,'cursor_exhausted':True}
def account(item):
    name,address=item;result={'address':address,'cutoff':CUTOFF,'started':datetime.now(timezone.utc).isoformat()}
    try:
        result['activity']=pages(name,'activity',{'user':address,'start':0,'end':CUTOFF,'exclude_deposits_withdrawals':'false'},'activity')
        for status in ['OPEN','CLOSED','REDEEMABLE','REDEEMABLE_LOST']:
            result[status]=pages(name,'positions',{'user':address,'status':status},'positions_'+status)
    except Exception as e:result['error']=str(e);print(name,'ERROR',e,flush=True)
    (ROOT/name/'manifest.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    return name,result
if __name__=='__main__':
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        result=dict(pool.map(account,ACCOUNTS.items()))
    (ROOT/'manifest.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps(result,indent=2),flush=True)
