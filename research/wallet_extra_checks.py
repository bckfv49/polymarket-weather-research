import json,collections,datetime,urllib.request,urllib.parse,concurrent.futures,sys
from pathlib import Path
sys.stdout.reconfigure(encoding='utf-8')
ROOT=Path(__file__).resolve().parent.parent/'outputs/wallet_research'
def account(name):
    folder=ROOT/name;rows=json.loads((folder/'activity.json').read_text(encoding='utf-8'));manifest=json.loads((folder/'manifest.json').read_text())
    assert manifest['activity']['cursor_exhausted']
    earliest=min(r['timestamp'] for r in rows)
    url='https://data-api.polymarket.com/v2/activity?'+urllib.parse.urlencode({'user':manifest['address'],'start':1,'end':earliest-1,'limit':1,'exclude_deposits_withdrawals':'false'})
    data=json.load(urllib.request.urlopen(urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0'}),timeout=30))
    assert not data['data'],'Earlier history exists'
    (folder/'older_history_check.json').write_text(json.dumps({'url':url,'result':data}),encoding='utf-8')
    trades=[r for r in rows if r['type']=='TRADE'];buys=[r for r in trades if r['side']=='BUY'];token_qty=collections.defaultdict(float)
    for r in buys:token_qty[r['token_id']]+=r['size']
    exact=collections.Counter(json.dumps(r,sort_keys=True) for r in rows)
    types=collections.defaultdict(float)
    for r in rows:types[r['type']]+=r['usdc_size']
    out={'all_rows':len(rows),'all_trade_rows':len(trades),'unique_trade_transaction_hashes':len({r['transaction_hash'] for r in trades}),'exact_duplicate_rows':sum(v-1 for v in exact.values()),'no_earlier_public_activity':True,'timestamp_mod300_120_to135_buy_share':sum(120<=r['timestamp']%300<=135 for r in buys)/len(buys),'total_bought_shares_per_token_common':collections.Counter(round(v,2) for v in token_qty.values()).most_common(10),'amount_fields_by_type_not_pnl':dict(types)}
    (folder/'extra_checks.json').write_text(json.dumps(out,indent=2),encoding='utf-8');return name,out
if __name__=='__main__':
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        for n,r in pool.map(account,['weatherclown','241532532432','third']):print(n,json.dumps(r))
