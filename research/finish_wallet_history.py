"""Finish long public history in non-overlapping timestamp ranges."""
import json,concurrent.futures,datetime
from research_wallets import ROOT,ACCOUNTS,pages
name='241532532432';folder=ROOT/name
prefix=[];first=None
for f in sorted(folder.glob('activity_page_*.json')):
    raw=json.loads(f.read_text(encoding='utf-8'))
    if first is None:first=raw
    prefix+=raw['response']['data']
boundary=min(r['timestamp'] for r in prefix)
# Re-fetch the entire boundary second, since a page can end inside that second.
prefix=[r for r in prefix if r['timestamp']>boundary]
cuts=[1]+[int(datetime.datetime(2026,m,1,tzinfo=datetime.timezone.utc).timestamp()) for m in (8,9,10,11)]+[boundary+1]
cuts=sorted({x for x in cuts if x<=boundary+1})
def shard(item):
    i,start,end=item
    label='history_range_'+str(i)
    result=pages(name,'activity',{'user':ACCOUNTS[name],'start':start,'end':end,'exclude_deposits_withdrawals':'false'},label)
    return {'label':label,'start':start,'end':end,**result}
with concurrent.futures.ThreadPoolExecutor(4) as pool:
    results=list(pool.map(shard,[(i,a,b-1) for i,(a,b) in enumerate(zip(cuts,cuts[1:]))]))
for item in results:prefix+=json.loads((folder/(item['label']+'.json')).read_text(encoding='utf-8'))
prefix.sort(key=lambda r:r['timestamp'],reverse=True)
(folder/'activity.json').write_text(json.dumps(prefix,ensure_ascii=False),encoding='utf-8')
manifest={'address':ACCOUNTS[name],'prefix_last_exclusive':boundary,'prefix_source_first_url':first['url'],'activity':{'rows':len(prefix),'cursor_exhausted':True,'older_ranges':results}}
def position(status):return status,pages(name,'positions',{'user':ACCOUNTS[name],'status':status},'positions_'+status)
with concurrent.futures.ThreadPoolExecutor(3) as pool:
    manifest.update(dict(pool.map(position,['OPEN','CLOSED','REDEEMABLE','REDEEMABLE_LOST'])))
(folder/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
print(json.dumps(manifest,indent=2))
