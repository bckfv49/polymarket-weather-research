import json,collections,statistics,math,re,sys
from pathlib import Path
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
sys.stdout.reconfigure(encoding='utf-8')
ROOT=Path(__file__).resolve().parent.parent/'outputs/wallet_research'
TZ={'nyc':'America/New_York','new-york-city':'America/New_York','chicago':'America/Chicago','miami':'America/New_York','dallas':'America/Chicago','houston':'America/Chicago','austin':'America/Chicago','atlanta':'America/New_York','seattle':'America/Los_Angeles','los-angeles':'America/Los_Angeles','san-francisco':'America/Los_Angeles','denver':'America/Denver','boston':'America/New_York','london':'Europe/London','paris':'Europe/Paris','munich':'Europe/Berlin','berlin':'Europe/Berlin','madrid':'Europe/Madrid','rome':'Europe/Rome','milan':'Europe/Rome','warsaw':'Europe/Warsaw','ankara':'Europe/Istanbul','istanbul':'Europe/Istanbul','tel-aviv':'Asia/Jerusalem','tokyo':'Asia/Tokyo','seoul':'Asia/Seoul','busan':'Asia/Seoul','shanghai':'Asia/Shanghai','beijing':'Asia/Shanghai','shenzhen':'Asia/Shanghai','hong-kong':'Asia/Hong_Kong','taipei':'Asia/Taipei','singapore':'Asia/Singapore','bangkok':'Asia/Bangkok','hanoi':'Asia/Ho_Chi_Minh','ho-chi-minh-city':'Asia/Ho_Chi_Minh','lucknow':'Asia/Kolkata','new-delhi':'Asia/Kolkata','delhi':'Asia/Kolkata','mumbai':'Asia/Kolkata','sydney':'Australia/Sydney','melbourne':'Australia/Melbourne','wellington':'Pacific/Auckland','toronto':'America/Toronto','buenos-aires':'America/Argentina/Buenos_Aires','sao-paulo':'America/Sao_Paulo','sao-paulo-brazil':'America/Sao_Paulo','cape-town':'Africa/Johannesburg','johannesburg':'Africa/Johannesburg','dubai':'Asia/Dubai','manila':'Asia/Manila','jakarta':'Asia/Jakarta','karachi':'Asia/Karachi','lahore':'Asia/Karachi','dhaka':'Asia/Dhaka'}
TZ.update({'amsterdam':'Europe/Amsterdam','panama-city':'America/Panama','chongqing':'Asia/Shanghai','kuala-lumpur':'Asia/Kuala_Lumpur','moscow':'Europe/Moscow','mexico-city':'America/Mexico_City','guangzhou':'Asia/Shanghai','chengdu':'Asia/Shanghai','helsinki':'Europe/Helsinki','jeddah':'Asia/Riyadh','wuhan':'Asia/Shanghai','qingdao':'Asia/Shanghai'})
def weather(r):return 'temperature' in r.get('event_slug','') or 'temperature' in r.get('title','').lower()
def city(r):
    m=re.match(r'(?:highest|lowest)-temperature-in-(.+)-on-',r.get('event_slug',''))
    return m[1] if m else 'unknown'
def iso(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def quant(a):
    if not a:return {}
    a=sorted(a)
    return {str(p):round(a[round((len(a)-1)*p)],5) for p in (0,.1,.25,.5,.75,.9,.99,1)}
def brief(r):return {k:r.get(k) for k in ('timestamp','title','event_slug','type','side','outcome','size','price','usdc_size','transaction_hash')}
def analyze(folder):
    rows=json.loads((folder/'activity.json').read_text(encoding='utf-8'))
    trades=sorted([r for r in rows if r['type']=='TRADE'],key=lambda r:r['timestamp'])
    w=[r for r in trades if weather(r)];buys=[r for r in w if r['side']=='BUY'];sells=[r for r in w if r['side']=='SELL']
    byevent=collections.defaultdict(list);bytoken=collections.defaultdict(list)
    for r in w:byevent[r['event_slug']].append(r);bytoken[r['token_id']].append(r)
    amounts=lambda rs:sum(float(r.get('usdc_size',0)) for r in rs)
    gross=lambda rs:sum(float(r['size'])*float(r['price']) for r in rs)
    side={}
    for name in ['Yes','No']:
        rs=[r for r in buys if r['outcome']==name]
        side[name]={'rows':len(rs),'amount':amounts(rs),'weighted_price':gross(rs)/sum(r['size'] for r in rs) if rs else None,'price_quantiles':quant([r['price'] for r in rs])}
    days=collections.Counter(datetime.fromtimestamp(r['timestamp'],timezone.utc).date().isoformat() for r in w)
    hours=collections.Counter(r['timestamp']//3600 for r in w)
    lag=collections.Counter();localhours=collections.Counter();unknown=collections.Counter()
    for r in buys:
        slug=r['event_slug'];m=re.search(r'-on-([a-z]+)-(\d+)-(\d{4})$',slug);zone=TZ.get(city(r))
        if not m or not zone:unknown[city(r)]+=1;continue
        d=datetime.strptime('-'.join(m.groups()),'%B-%d-%Y').date();local=datetime.fromtimestamp(r['timestamp'],ZoneInfo(zone))
        lead=(d-local.date()).days;lag[lead]+=1
        if lead==0:localhours[local.hour]+=1
    repeats=[];opposite=0;exitdur=[];bursts=[]
    for token,rs in bytoken.items():
        bs=[r for r in rs if r['side']=='BUY'];ss=[r for r in rs if r['side']=='SELL']
        if bs:
            repeats.append(len(bs))
            later=[r for r in ss if r['timestamp']>=bs[0]['timestamp']]
            if later:exitdur.append((later[0]['timestamp']-bs[0]['timestamp'])/3600)
        group=[]
        for r in rs:
            if group and (r['side']!=group[-1]['side'] or r['timestamp']-group[-1]['timestamp']>60):bursts.append(group);group=[]
            group.append(r)
        if group:bursts.append(group)
    events=[]
    for event,rs in byevent.items():
        bs=[r for r in rs if r['side']=='BUY'];ss=[r for r in rs if r['side']=='SELL']
        markets=collections.defaultdict(set)
        for r in bs:markets[r['condition_id']].add(r['outcome'])
        if any(len(x)>1 for x in markets.values()):opposite+=1
        events.append({'event':event,'buy_rows':len(bs),'sell_rows':len(ss),'buy_amount':amounts(bs),'sell_amount':amounts(ss),'tokens':len({r['token_id'] for r in bs}),'markets':len(markets),'outcomes':sorted({r['outcome'] for r in bs}),'first':iso(rs[0]['timestamp']),'last':iso(rs[-1]['timestamp'])})
    positions={};statuscounts={}
    for status in ['OPEN','CLOSED','REDEEMABLE','REDEEMABLE_LOST']:
        f=folder/('positions_'+status+'.json')
        if not f.exists():continue
        ps=json.loads(f.read_text(encoding='utf-8'));statuscounts[status]=len(ps)
        for p in ps:positions.setdefault(p['token_id'],p)
    pw=[p for p in positions.values() if weather(p)];closed=[p for p in pw if p['status']=='CLOSED']
    summary={'all_activity':len(rows),'types':dict(collections.Counter(r['type'] for r in rows)),'all_trade_rows':len(trades),'weather_trade_rows':len(w),'weather_share_of_trade_gross':gross(w)/gross(trades) if trades else 0,'first':iso(min(r['timestamp'] for r in rows)),'last':iso(max(r['timestamp'] for r in rows)),'buy_rows':len(buys),'sell_rows':len(sells),'buy_cash':amounts(buys),'sell_cash':amounts(sells),'sides':side,'cities':dict(collections.Counter(city(r) for r in w).most_common()),'events':len(events),'tokens':len(bytoken),'days':dict(sorted(days.items())),'active_hour_trade_quantiles':quant(list(hours.values())),'buy_cash_quantiles':quant([r['usdc_size'] for r in buys]),'buy_shares_quantiles':quant([r['size'] for r in buys]),'common_buy_sizes':collections.Counter(round(r['size'],4) for r in buys).most_common(12),'same_token_buy_rows_quantiles':quant(repeats),'tokens_rebought':sum(x>1 for x in repeats),'tokens_bought':len(repeats),'events_with_multiple_buy_tokens':sum(e['tokens']>1 for e in events),'events_with_both_outcomes':sum(len(e['outcomes'])>1 for e in events),'events_bought_both_sides_same_contract':opposite,'event_buy_amount_quantiles':quant([e['buy_amount'] for e in events if e['buy_rows']]),'local_lead_days':dict(lag),'same_day_local_hours':dict(localhours),'timezone_unknown':dict(unknown),'tokens_with_later_sale':len(exitdur),'first_buy_to_first_sale_hours':quant(exitdur),'heuristic_60s_bursts':len(bursts),'bursts_multiple_rows':sum(len(g)>1 for g in bursts),'largest_bursts':[{'rows':len(g),'cash':amounts(g),'first':brief(g[0]),'last':brief(g[-1])} for g in sorted(bursts,key=len,reverse=True)[:5]],'largest_events':sorted(events,key=lambda e:e['buy_amount'],reverse=True)[:10],'positions_source_status_counts':statuscounts,'unique_weather_positions':len(pw),'closed_weather_positions':len(closed),'closed_reported_realized_pnl':sum(p['realized_pnl'] for p in closed),'all_weather_positions_reported_realized_pnl':sum(p['realized_pnl'] for p in pw),'open_weather_current_value':sum(p['current_value'] for p in pw if p['status']!='CLOSED'),'open_reported_unrealized_pnl':sum(p['unrealized_pnl'] for p in pw if p['status']!='CLOSED'),'closed_positive':sum(p['realized_pnl']>0 for p in closed),'closed_negative':sum(p['realized_pnl']<0 for p in closed),'largest_closed_gains':[ {k:p.get(k) for k in ('title','outcome','avg_price','realized_pnl','total_size')} for p in sorted(closed,key=lambda p:p['realized_pnl'],reverse=True)[:3]],'largest_closed_losses':[{k:p.get(k) for k in ('title','outcome','avg_price','realized_pnl','total_size')} for p in sorted(closed,key=lambda p:p['realized_pnl'])[:3]]}
    (folder/'analysis.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    (folder/'event_groups.json').write_text(json.dumps(events,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary
if __name__=='__main__':
    profiles = ('weatherclown', '241532532432', 'third')
    summaries = {name: analyze(ROOT / name) for name in profiles}
    (ROOT/'ANALYSIS.json').write_text(json.dumps(summaries,ensure_ascii=False,indent=2),encoding='utf-8')
    for name,s in summaries.items():print(name,json.dumps({k:v for k,v in s.items() if k not in ('largest_bursts','largest_events','days')},ensure_ascii=False,indent=2))
