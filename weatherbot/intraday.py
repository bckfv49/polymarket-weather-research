"""Independent paper account; no wallet, signatures, or exchange writes."""
import argparse
from collections import deque
import hashlib
import json
import logging
import math
import time
from datetime import datetime, date, timezone, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from .__main__ import ROOT,load_config
from .collector import collect, normalize_book
from .core import now,stamp,dt,dump,fill,fee_per_share,official_winner,brier,log_loss,current_book,matches_holding
from .storage import connect,balance,meta
from .network import HTTP
from .intraday_model import predict,kelly_budget,day_bounds,VERSION
from .portfolio import scenarios,target_increment

SCHEMA='''
CREATE TABLE IF NOT EXISTS i_predictions(id TEXT PRIMARY KEY,event_id TEXT,created TEXT,payload TEXT);
CREATE INDEX IF NOT EXISTS i_prediction_time ON i_predictions(created,id);
CREATE TABLE IF NOT EXISTS i_orders(id TEXT PRIMARY KEY,event_id TEXT,market_id TEXT,token TEXT,side TEXT,
 created TEXT,execute_after TEXT,expires TEXT,status TEXT,reason TEXT,payload TEXT,
 shares REAL DEFAULT 0,cost REAL DEFAULT 0,fee REAL DEFAULT 0,book_id INTEGER,settled TEXT,payout REAL);
CREATE INDEX IF NOT EXISTS i_order_event ON i_orders(event_id,status);
'''
MAX_OPEN=50.
MAX_DAILY_LOSS=20.
MAX_DRAWDOWN=50.
ORDER_CAP=5.
EDGE=.05


def open_db(cfg):
    db=connect(cfg['database'],cfg['initial_balance']);db.executescript(SCHEMA)
    if cfg.get('execution_v2'):
        from .execution_v2 import init
        init(db)
        if cfg.get('parallel_v3'):
            from .parallel import start
            start(db)
    return db


def latest_request(db,source,at,max_age):
    row=db.execute('SELECT * FROM requests WHERE source=? AND error IS NULL AND received<=? ORDER BY received DESC,id DESC LIMIT 1',
                   (source,stamp(at))).fetchone()
    if not row or (at-dt(row['received'])).total_seconds()>max_age:raise ValueError('Нет свежих данных '+source)
    return row


def ensemble(db,cfg):
    last=db.execute("SELECT received FROM requests WHERE source='ENSEMBLE' AND error IS NULL ORDER BY received DESC,id DESC LIMIT 1").fetchone()
    if last and (now()-dt(last[0])).total_seconds()<1800:return
    cache=json.loads(db.execute("SELECT value FROM meta WHERE key='station_cache'").fetchone()[0])
    params={'latitude':cache['lat'],'longitude':cache['lon'],'hourly':'temperature_2m',
            'models':'ecmwf_ifs025,ncep_gefs025,icon_seamless','temperature_unit':'fahrenheit',
            'forecast_days':3,'timezone':'America/New_York','timeformat':'unixtime'}
    HTTP(db,cfg).get('ENSEMBLE','https://ensemble-api.open-meteo.com/v1/ensemble?'+urlencode(params))


def collect_no_books(db,cfg):
    http=HTTP(db,cfg);today=now().astimezone(ZoneInfo(cfg['timezone'])).date()
    errors=[]
    for row in db.execute('SELECT parsed FROM events WHERE day>=? AND day<=?',(today.isoformat(),(today+timedelta(days=2)).isoformat())).fetchall():
        e=json.loads(row[0])
        if e['skip'] or e['closed']:continue
        for b in e['bins']:
            if not b['tradable']:continue
            try:
                raw,received,rid=http.get('CLOB_NO','https://clob.polymarket.com/book?'+urlencode({'token_id':b['no']}))
                source_time=normalize_book(raw,b['no'],cfg['book_levels'])
                with db:db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',
                    (e['id'],b['id'],b['no'],received,source_time,dump(raw),rid))
            except Exception as exc:errors.append(str(exc))
    return errors


def safe_book(db,token,at):
    row=db.execute('SELECT * FROM books WHERE token=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1',(token,stamp(at))).fetchone()
    if not row or not valid_book_age(row,at):return None
    raw=json.loads(row['body']);asks=raw.get('asks',[]);bids=raw.get('bids',[])
    if not asks or not bids:return None
    ask=min(float(x['price']) for x in asks);bid=max(float(x['price']) for x in bids)
    if not 0<bid<=ask<1 or ask-bid>.08:return None
    return row,asks,(ask+bid)/2,ask


def valid_book_age(row,at):
    return current_book(row['source_time'],row['received'],at,180)


def risk_room(db,event_id,cfg,at,exclude=None):
    orders=db.execute("SELECT * FROM i_orders WHERE status IN ('pending','filled','settled')").fetchall()
    cash=balance(db);event_spent=0.;open_risk=0.;reserved=0.;count=0
    daily=0.;realized=0.
    start,_=day_bounds(at.astimezone(ZoneInfo(cfg['timezone'])).date().isoformat())
    for r in orders:
        if r['id']==exclude:continue
        pending=r['status']=='pending'
        cost=json.loads(r['payload'])['budget'] if pending else r['cost']
        if pending:reserved+=cost
        if r['status']!='settled':open_risk+=cost
        else:
            pnl=r['payout']-r['cost'];realized+=pnl
            if dt(r['settled'])>=start:daily+=pnl
        if r['event_id']==event_id:
            event_spent+=cost;count+=1
    if daily<=-MAX_DAILY_LOSS or realized<=-MAX_DRAWDOWN or count>=3:return 0.
    return max(0.,min(cash-reserved,cfg['event_budget']-event_spent,MAX_OPEN-open_risk))


def settle_orders(db,at=None):
    at=at or now()
    for order in db.execute("SELECT * FROM i_orders WHERE status='filled'").fetchall():
        row=db.execute('SELECT * FROM events WHERE id=?',(order['event_id'],)).fetchone()
        if not row:continue
        event=json.loads(row['parsed']);payload=json.loads(order['payload'])
        if event['skip'] or event['rules_hash']!=payload['rules_hash']:continue
        winner=official_winner(json.loads(row['raw']))
        if not winner or not matches_holding(event,order,winner):continue
        won=(winner==order['market_id']) == (order['side']=='YES')
        payout=order['shares'] if won else 0.
        with db:
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT status FROM i_orders WHERE id=?',(order['id'],)).fetchone()[0]
            if current!='filled':continue
            db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('i-settle:'+order['id'],stamp(at),payout,dump({'winner':winner})))
            db.execute("UPDATE i_orders SET status='settled',settled=?,payout=? WHERE id=?",(stamp(at),payout,order['id']))


def execute_orders(db,cfg,at=None,paused=False):
    at=at or now()
    for order in db.execute("SELECT * FROM i_orders WHERE status='pending'").fetchall():
        p=json.loads(order['payload']);reason=None
        eventrow=db.execute('SELECT * FROM events WHERE id=?',(order['event_id'],)).fetchone()
        e=json.loads(eventrow['parsed']) if eventrow else None
        book=db.execute('SELECT * FROM books WHERE token=? AND received>=? AND received<=? ORDER BY received,id LIMIT 1',
            (order['token'],order['execute_after'],stamp(at))).fetchone()
        if paused:reason='Пауза оператора'
        elif not e or e['skip'] or e['closed'] or e['rules_hash']!=p['rules_hash']:reason='Правила или состояние события изменились'
        elif not 0<=(at-dt(eventrow['received'])).total_seconds()<=300:reason='Метаданные рынка устарели или получены позже решения'
        elif not 0<=(at-dt(p['model_received'])).total_seconds()<=3600:reason='Ансамбль устарел или получен позже исполнения'
        elif not any(b['id']==order['market_id'] and b['tradable'] for b in e['bins']):reason='Контракт больше не принимает заявки'
        elif not book and at<=dt(order['expires']):continue
        elif not book or book['received']>order['expires']:reason='Нет следующего стакана до истечения заявки'
        elif not valid_book_age(book,dt(book['received'])):reason='Первый следующий стакан устарел'
        if reason:
            with db:db.execute("UPDATE i_orders SET status='skip',reason=? WHERE id=? AND status='pending'",(reason,order['id']))
            continue
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT status FROM i_orders WHERE id=?',(order['id'],)).fetchone()[0]!='pending':continue
            budget=min(p['budget'],risk_room(db,order['event_id'],cfg,at,order['id']))
            matched=fill(json.loads(book['body']).get('asks',[]),budget,p['limit'],p['fee'])
            intended=budget/(p['limit']+fee_per_share(p['limit'],p['fee']))
            if matched['shares']<=0 or intended<p['min_size']:
                db.execute("UPDATE i_orders SET status='skip',reason='Лимит риска, минимальный размер или нет ликвидности' WHERE id=?",(order['id'],));continue
            db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('i-buy:'+order['id'],book['received'],-matched['cost'],dump(matched)))
            p['fills']=matched
            db.execute("UPDATE i_orders SET status='filled',reason='Виртуальное исполнение по следующему стакану',shares=?,cost=?,fee=?,book_id=?,payload=? WHERE id=?",
                (matched['shares'],matched['cost'],matched['fee'],book['id'],dump(p),order['id']))


def evaluate(db,cfg,at=None,paused=False):
    at=at or now();today=at.astimezone(ZoneInfo(cfg['timezone'])).date()
    forecasts=latest_request(db,'ENSEMBLE',at,3600)
    obs=latest_request(db,'AWC_METAR',at,300)
    body=json.loads(forecasts['body']);observations=json.loads(obs['body'])
    summary=[]
    for row in db.execute('SELECT * FROM events WHERE day>=? AND day<=? ORDER BY day',(today.isoformat(),(today+timedelta(days=1)).isoformat())).fetchall():
        e=json.loads(row['parsed']);slot=str(int(at.timestamp())//900);pid=e['id']+':'+slot
        if e['skip'] or e['closed'] or not 0<=(at-dt(row['received'])).total_seconds()<=300:continue
        if db.execute('SELECT 1 FROM i_predictions WHERE id=?',(pid,)).fetchone():continue
        payload={'event':e,'asof':stamp(at),'model_request':forecasts['id'],'model_received':forecasts['received'],
                 'observation_request':obs['id'],'market_probabilities':None,'config':cfg}
        candidates=[];mids={};reason='Нет устойчивого преимущества после издержек'
        try:
            result=predict(body,e,at,observations);payload.update(result)
            # Filled cost is an accounting proxy, not a liquidation mark.
            equity=balance(db)+db.execute("SELECT coalesce(sum(cost),0) FROM i_orders WHERE status='filled'").fetchone()[0]
            room=risk_room(db,e['id'],cfg,at)
            for b in e['bins']:
                if not b['tradable']:continue
                for side,token,prob in [('YES',b['yes'],result['yes_lower'][b['id']]),('NO',b['no'],result['no_lower'][b['id']])]:
                    quote=safe_book(db,token,at)
                    if quote is None:continue
                    book,asks,mid,ask=quote
                    if side=='YES':mids[b['id']]=mid
                    if ask<.03 or ask>.90:continue
                    previous=db.execute("SELECT created FROM i_orders WHERE token=? AND status IN ('pending','filled','settled') ORDER BY created DESC LIMIT 1",(token,)).fetchone()
                    if previous and (at-dt(previous[0])).total_seconds()<1800:continue
                    # Do not pay the spread on both sides of the same bucket.
                    if db.execute("SELECT 1 FROM i_orders WHERE event_id=? AND market_id=? AND side!=? AND status IN ('pending','filled')",(e['id'],b['id'],side)).fetchone():continue
                    limit=math.floor(min(.90,ask+.01)/b['tick']+1e-8)*b['tick']
                    effective=limit+fee_per_share(limit,b['fee'])
                    if prob-effective<EDGE:continue
                    existing=db.execute("SELECT status,cost,payload FROM i_orders WHERE token=? AND status IN ('pending','filled','settled')",(token,)).fetchall()
                    committed=sum(json.loads(r['payload'])['budget'] if r['status']=='pending' else r['cost'] for r in existing)
                    target=min(cfg['event_budget'],kelly_budget(prob,effective,equity))
                    budget=target_increment(target,committed,room,ORDER_CAP)
                    estimated=fill(asks,budget,limit,b['fee'])
                    if estimated['shares']<b['min_size']:continue
                    ev=prob*estimated['shares']-estimated['cost']
                    held=[dict(r) for r in db.execute("SELECT market_id,side,shares,cost FROM i_orders WHERE event_id=? AND status='filled'",(e['id'],))]
                    after=scenarios(e['bins'],held+[{'market_id':b['id'],'side':side,'shares':estimated['shares'],'cost':estimated['cost']}])
                    if min(after.values()) < -cfg['event_budget']-1e-8:continue
                    candidates.append({'market_id':b['id'],'token':token,'side':side,'probability_lower':prob,
                        'target_cost':target,'already_committed':committed,'scenario_pnl_after':after,
                        'budget':budget,'limit':limit,'fee':b['fee'],'min_size':b['min_size'],'ev':ev,'book_id':book['id'],
                        'rules_hash':e['rules_hash'],'model_received':forecasts['received'],'prediction_id':pid})
            if len(mids)==len(e['bins']) and sum(mids.values())>0:payload['market_probabilities']={k:v/sum(mids.values()) for k,v in mids.items()}
            if paused:reason='Пауза оператора'
            elif room<=0:reason='Общий лимит риска или числа входов достигнут'
            elif candidates:reason='Выбран сигнал по осторожной оценке вероятности'
        except (ValueError,KeyError,TypeError) as exc:reason=str(exc);candidates=[]
        payload['reason']=reason;payload['candidates']=candidates
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM i_predictions WHERE id=?',(pid,)).fetchone():continue
            db.execute('INSERT INTO i_predictions VALUES(?,?,?,?)',(pid,e['id'],stamp(at),dump(payload)))
            if candidates and not paused:
                chosen=max(candidates,key=lambda x:x['ev'])
                # All pending budgets reserve exposure until execution/cancellation.
                chosen['budget']=min(chosen['budget'],risk_room(db,e['id'],cfg,at))
                oid=pid+':'+chosen['token']
                if chosen['budget']>0:
                    db.execute('INSERT INTO i_orders(id,event_id,market_id,token,side,created,execute_after,expires,status,reason,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                        (oid,e['id'],chosen['market_id'],chosen['token'],chosen['side'],stamp(at),stamp(at+timedelta(seconds=30)),
                         stamp(at+timedelta(seconds=330)),'pending',reason,dump(chosen)))
        summary.append({'day':e['day'],'reason':reason,'candidates':len(candidates)})
    return summary


def report(db,cfg):
    if cfg.get('execution_v2'):
        from .execution_v2 import report as report_v2
        text=report_v2(db,cfg)
        if cfg.get('parallel_v3'):
            from .parallel import summary
            text+='\n## Параллельное исполнение\n'+summary(db)+'\n'
            text+='V3 учитывает парные покупки и продажи по лимиту после очереди. Результат включает закрытие ранее открытых позиций.\n'
        return text
    orders=db.execute('SELECT * FROM i_orders ORDER BY created').fetchall()
    done=[r for r in orders if r['status']=='settled'];opened=[r for r in orders if r['status']=='filled']
    last=db.execute("SELECT value FROM meta WHERE key='i_cycle'").fetchone();cycle=json.loads(last[0]) if last else {}
    good=db.execute("SELECT value FROM meta WHERE key='i_success'").fetchone()
    predictions=deque(maxlen=6)
    verified = {}
    for row in db.execute("""SELECT e.id,e.parsed,e.raw,r.winner,r.known_at FROM events e
                              JOIN results r ON r.event_id=e.id"""):
        event = json.loads(row['parsed'])
        if not event['skip'] and official_winner(json.loads(row['raw'])) == row['winner']:
            verified[row['id']] = (event['rules_hash'], row['winner'], dt(row['known_at']))
    groups={};seen=set();coverage={}
    for r in db.execute('SELECT * FROM i_predictions ORDER BY created,id'):
        predictions.append(r)
        if r['event_id'] not in verified:
            continue
        rules,win,known_at = verified[r['event_id']]
        if dt(r['created']) >= known_at:
            continue
        p=json.loads(r['payload'])
        if not p.get('probabilities') or rules!=p['event']['rules_hash'] or win not in p['probabilities']:continue
        local=dt(r['created']).astimezone(ZoneInfo(cfg['timezone']))
        lead=(date.fromisoformat(p['event']['day'])-local.date()).days
        days, matched = coverage.setdefault(lead, (set(), set()))
        days.add(r['event_id'])
        if not p.get('market_probabilities') or p['probabilities'].keys()!=p['market_probabilities'].keys():continue
        matched.add(r['event_id'])
        # One forecast per event/local hour; never call correlated snapshots independent days.
        key=(r['event_id'],lead,local.hour)
        if key in seen:continue
        seen.add(key);g=groups.setdefault((lead,local.hour),[])
        g.append((brier(p['probabilities'],win),brier(p['market_probabilities'],win),log_loss(p['probabilities'],win),log_loss(p['market_probabilities'],win)))
    lines=['# Внутридневной бот NYC — виртуальные сделки','Тип: внутридневной ансамбль',f'Создан: {stamp()} (UTC).',
           'Модель: ECMWF + GEFS + ICON + наблюдения KLGA; пересчёт каждые 15 минут.',
           'Статус модели: не калибрована на независимой истории; прибыльность не доказана.',
           f"Свободный баланс: ${balance(db):.4f}.",
           f"В открытых позициях по себестоимости с комиссией: ${sum(r['cost'] for r in opened):.4f}; позиций: {len(opened)}.",
           f"Реализованный результат после комиссии: ${sum(r['payout']-r['cost'] for r in done):+.4f}.",
           f"Покупок: {len(opened)+len(done)}; рассчитано: {len(done)}; ожидают исполнения: {sum(r['status']=='pending' for r in orders)}.",
           f"Последний полностью успешный сбор: {good[0] if good else 'ещё не было'}",
           f"Последний цикл: {cycle.get('time','—')}; ошибки: {dump(cycle.get('errors',[]))}.",
           '', '## Решения']
    for r in predictions:
        p=json.loads(r['payload'])
        lines.append(f"{r['created']} | {p['event']['day']} | {p['reason']}")
        if p.get('models'):lines.append('Модели: '+dump(p['models']))
        if p.get('observation'):lines.append('Наблюдения: '+dump(p['observation']))
    lines+=['','## Сделки']
    for r in orders[-20:]:
        eventrow=db.execute('SELECT parsed FROM events WHERE id=?',(r['event_id'],)).fetchone()
        e=json.loads(eventrow[0]) if eventrow else {}
        label=next((b['label'] for b in e.get('bins',[]) if b['id']==r['market_id']),r['market_id'])
        state={'pending':'ожидает исполнения','filled':'открыта','settled':'рассчитана','skip':'пропущена'}.get(r['status'],r['status'])
        when=dt(r['created']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M МСК')
        lines.append(f"{when} | NYC {e.get('day',r['event_id'])} | {label} — {r['side']} | {state} | стоимость ${r['cost']:.4f} | {r['reason']}")
    lines+=['','## Качество на одинаковых событиях и часах',
            'Разные часы одного дня зависимы. В каждой группе одно событие учитывается один раз. Меньше ошибка — лучше.']
    if coverage:
        lines.append('Для сравнения нужны цены всех диапазонов в момент прогноза хотя бы один раз за день.')
    for lead,(days,matched) in sorted(coverage.items()):
        horizon = {0:'В день события', 1:'За день', 2:'За два дня'}.get(lead,f'За {lead} дн.')
        lines.append(f'{horizon} — событий с полными ценами рынка {len(matched)} из {len(days)} с прогнозом.')
    for (lead,hour),g in sorted(groups.items()):
        means=[sum(x[i] for x in g)/len(g) for i in range(4)]
        lines.append(f'За {lead} дн., {hour:02}:00 NYC: событий {len(g)}, Brier модель/рынок {means[0]:.5f}/{means[1]:.5f}; log-loss {means[2]:.5f}/{means[3]:.5f}.')
    if not groups:lines.append('Завершённых сравнений пока нет.')
    lines+=['','## Ограничения',
        '- 10% Келли от осторожной вероятности; до $5 на вход, до $10 на событие вместе со всеми входами; до $50 открытого риска. До 3 входов на событие. Повтор одного токена не чаще 30 минут.',
        '- Дневной реализованный убыток $20 или суммарный $50 останавливает новые входы. Открытые позиции остаются до расчёта. Пауза: файл outputs/PAUSE_INTRADAY.',
        '- Используются реальные отдельные YES/NO стаканы, комиссия, задержка 30 секунд и первый следующий снимок. Нет очереди и собственного влияния заявки; это не подтверждение live-fill.',
        '- Распределение: равные веса семейств, сглаживание 1/2/3 °F, проверка привязки к последнему наблюдению, 2% примесь на ошибку. Это заранее заданные допущения, не доказанная калибровка.',
        '- Open-Meteo не передаёт здесь время инициализации каждого участника. Сохраняются сырой ответ и received; свежесть получения не равна свежести запуска модели.',
        '- Дневной максимум ограничен снизу наблюдениями, но возможны коррекции источника. Пропуски часов, неизвестные правила, устаревшие/неполные данные запрещают сигнал.',
        '- Только NYC/KLGA и поддержанные правила. Исторический reanalysis не выдаётся за прогноз, доступный в прошлом. Кошелька и live-режима нет.']
    return '\n'.join(lines)+'\n'


def cycle(db,cfg):
    errors=[];paused=(ROOT/'outputs/PAUSE_INTRADAY').exists()
    if not cfg.get('execution_v2'):settle_orders(db)
    try:
        collected=collect(db,cfg)
        errors+=collected['errors']
        if collected['book_errors']:errors.append('Ошибки YES-стаканов: '+str(collected['book_errors']))
    except Exception as exc:errors.append(str(exc))
    errors+=collect_no_books(db,cfg)
    try:ensemble(db,cfg)
    except Exception as exc:errors.append('ENSEMBLE: '+str(exc))
    if cfg.get('execution_v2'):
        from .execution_v2 import evaluate as evaluate_v2, market_snapshot
        from .parallel import tick_both,Shadow
        tick_both(db,cfg,paused)
    else:
        execute_orders(db,cfg,paused=paused)
        settle_orders(db)
    try:
        if cfg.get('execution_v2'):
            at, market = market_snapshot(db)
            decisions = evaluate_v2(db,cfg,at=at,paused=paused,market=market)
            if cfg.get('parallel_v3'):
                evaluate_v2(Shadow(db),{**cfg,'paired_execution':True},at=at,paused=paused,market=market)
        else:
            decisions = evaluate(db,cfg,paused=paused)
    except Exception as exc:errors.append('MODEL: '+str(exc));decisions=[]
    data={'time':stamp(),'errors':errors,'decisions':decisions}
    meta(db,'i_cycle',dump(data))
    if not errors:meta(db,'i_success',data['time'])
    target=ROOT/'outputs/REPORT.md';tmp=target.with_suffix('.md.tmp')
    tmp.write_text(report(db,cfg),encoding='utf-8');tmp.replace(target)
    print(dump(data),flush=True)


def main():
    if hasattr(__import__('sys').stdout,'reconfigure'):__import__('sys').stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser();parser.add_argument('command',choices=['once','watch','report'])
    args=parser.parse_args();cfg=load_config(ROOT/'config.toml')
    if not cfg.get('intraday_paper_only'):raise ValueError('Требуется отдельная конфигурация intraday_paper_only=true')
    (ROOT/'outputs').mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO,handlers=[logging.FileHandler(ROOT/'outputs/bot.log',encoding='utf-8'),logging.StreamHandler()])
    db=open_db(cfg)
    stream=None
    if cfg.get('execution_v2') and args.command!='report':
        from .market_stream import MarketStream
        stream=MarketStream(cfg['database']).start()
    try:
        if args.command=='report':print(report(db,cfg));return
        while True:
            try:cycle(db,cfg)
            except Exception:logging.exception('Ошибка цикла внутридневного бота')
            if args.command=='once':break
            wait=30 if db.execute("SELECT 1 FROM i_orders WHERE status='pending'").fetchone() else 120
            for second in range(wait):
                time.sleep(1)
                if cfg.get('execution_v2') and second%2==0:
                    from .parallel import tick_both
                    try:
                        tick_both(db,cfg,(ROOT/'outputs/PAUSE_INTRADAY').exists())
                    except Exception:logging.exception('Ошибка проверки исполнения v2')
    except KeyboardInterrupt:print('Остановлен; счёт сохранён.',flush=True)
    finally:
        if stream:stream.stop()
        db.close()


if __name__=='__main__':main()
