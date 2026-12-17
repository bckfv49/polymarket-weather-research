import json
from datetime import timedelta
from .core import MODEL, RULE, stamp, now, dt, dump, cutoff, probabilities, fill, fee_per_share, current_book
from .storage import balance, settle

COMPARISON_HOURS = (3, 6)

def eligible_forecast(db, day, at, cfg):
    earliest = stamp(at-timedelta(hours=cfg['max_forecast_age_hours']))
    return db.execute('''SELECT * FROM forecasts WHERE day=? AND model=? AND received<=?
                         AND issued<=? AND generated<=? AND issued>=? ORDER BY received DESC,id DESC LIMIT 1''',
                      (day,MODEL,stamp(at),stamp(at),stamp(at),earliest)).fetchone()


def training(db, event, at, forecast, cfg):
    rows = db.execute('''SELECT e.day,e.parsed,t.max_f,t.known_at,d.cutoff,d.payload,f.max_f AS predicted,f.issued
                         FROM truths t JOIN events e ON e.id=t.event_id JOIN decisions d ON d.event_id=e.id
                         JOIN forecasts f ON f.id=d.forecast_id
                         WHERE t.known_at<=? AND e.day<? AND e.day>=? AND f.model=?
                           AND f.day=e.day AND f.received<=d.cutoff AND f.issued<=d.cutoff
                           AND f.generated<=d.cutoff AND d.created<=?
                         ORDER BY e.day''',
                      (stamp(at),event['day'],(at-timedelta(days=cfg['training_lookback_days'])).date().isoformat(),MODEL,stamp(at))).fetchall()
    samples = {}
    current_age = (at-dt(forecast['issued'])).total_seconds()/3600
    for row in rows:
        old = json.loads(row['parsed'])
        payload = json.loads(row['payload'])
        age = (dt(row['cutoff'])-dt(row['issued'])).total_seconds()/3600
        if old.get('skip') or old.get('rule_version') != RULE or old.get('station') != event['station']:
            continue
        if payload.get('event',old).get('rules_hash') != old.get('rules_hash'):
            continue
        if payload.get('config',{}).get('decision_local_time') != cfg['decision_local_time']:
            continue
        if abs(age-current_age) > cfg['horizon_tolerance_hours']:
            continue
        samples[row['day']] = {'day':row['day'],'error':row['max_f']-row['predicted'],
                               'actual_f':row['max_f'],'known_at':row['known_at']}
    return list(samples.values())


def fresh_book(row, at, cfg):
    if row is None:
        return False
    return current_book(row['source_time'],row['received'],at,cfg['max_book_age_seconds'])


def latest_book(db, token, at):
    return db.execute('SELECT * FROM books WHERE token=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1', (token,stamp(at))).fetchone()


def save_decision(db, e, at, created, status, reason, forecast, payload):
    with db:
        db.execute('INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?,?)',
                   (e['id'],stamp(at),stamp(created),status,reason,forecast['id'] if forecast else None,dump(payload)))


def decide(db,cfg,clock=None):
    current = clock or now()
    for row in db.execute('SELECT * FROM events ORDER BY day,id').fetchall():
        e = json.loads(row['parsed'])
        if db.execute('SELECT 1 FROM decisions WHERE event_id=?',(e['id'],)).fetchone():
            continue
        if not e['day']:
            save_decision(db,e,current,current,'skip','Не определена дата: '+str(e['skip']),None,{'event':e,'config':cfg})
            continue
        at = cutoff(e['day'],cfg)
        if current < at:
            continue
        payload = {'event':e,'config':cfg,'model':MODEL,'samples':[]}
        f = None
        reason = e['skip']
        if not reason and (current-at).total_seconds() > cfg['decision_grace_seconds']:
            reason = 'Пропущено время решения; поздний вход запрещён'
        if not reason and e['closed']:
            reason = 'Событие уже закрыто'
        if not reason:
            version = db.execute('SELECT parsed FROM event_versions WHERE event_id=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1',
                                 (e['id'],stamp(at))).fetchone()
            if not version:
                reason = 'Правила события впервые получены после времени решения'
            else:
                old_event = json.loads(version['parsed'])
                if old_event['rules_hash'] != e['rules_hash'] or old_event['skip']:
                    reason = 'Правила изменились или не были распознаны к моменту решения'
                e = old_event
                payload['event'] = e
        if not reason:
            f = eligible_forecast(db,e['day'],at,cfg)
            if not f:
                reason = 'Нет полного свежего прогноза, полученного до времени решения'
        if not reason:
            samples = training(db,e,at,f,cfg)
            payload['samples'] = samples
            payload['forecast'] = dict(f)
            # Freeze both forecasts in the same decision, even during trade warm-up.
            comparison = {}
            for hours in COMPARISON_HOURS:
                history = samples if hours == cfg['horizon_tolerance_hours'] else training(
                    db, e, at, f, {**cfg, 'horizon_tolerance_hours': hours})
                comparison[str(hours)] = {
                    'days': [sample['day'] for sample in history],
                    'probabilities': probabilities(
                        f['max_f'], [sample['error'] for sample in history], e['bins']) if history else None,
                }
            payload['freshness_comparison'] = comparison
            if len(samples) < cfg['min_training_days']:
                reason = f"Недостаточно подходящих дней ошибок: {len(samples)}/{cfg['min_training_days']}"
        if reason:
            save_decision(db,e,at,current,'skip',reason,f,payload)
            continue
        p = probabilities(f['max_f'],[s['error'] for s in samples],e['bins'])
        baseline = probabilities(0,[s['actual_f'] for s in samples],e['bins'])
        payload.update(probabilities=p,baseline=baseline,quotes={},candidates=[])
        mids = {}
        budget = min(cfg['event_budget'],balance(db))
        for b in e['bins']:
            book = latest_book(db,b['yes'],at)
            if not fresh_book(book,at,cfg) or not b['tradable']:
                payload['quotes'][b['id']] = {'reason':'Нет свежего доступного стакана'}
                continue
            book_data = json.loads(book['body'])
            asks, bids = book_data.get('asks',[]),book_data.get('bids',[])
            payload['quotes'][b['id']] = {'book_id':book['id'],'received':book['received'],'asks':asks,'bids':bids}
            if asks and bids:
                ask, bid = min(float(x['price']) for x in asks),max(float(x['price']) for x in bids)
                if bid <= ask:
                    mids[b['id']] = (ask+bid)/2
            if not asks:
                continue
            best = min(float(x['price']) for x in asks)
            # Price cap additionally guarantees per-share edge after cash fee.
            limit = min(cfg['max_buy_price'],best+cfg['slippage_allowance'])
            while limit > 0 and p[b['id']]-limit-fee_per_share(limit,b['fee']) <= cfg['model_margin']:
                limit -= b['tick']
            limit = max(0,int((limit+1e-10)/b['tick'])*b['tick'])
            estimated = fill(asks,budget,limit,b['fee'])
            ev = p[b['id']]*estimated['shares']-estimated['cost']
            if estimated['shares'] >= b['min_size'] and ev > cfg['model_margin']*estimated['shares']:
                payload['candidates'].append({'market_id':b['id'],'token':b['yes'],'probability':p[b['id']],
                                               'limit':limit,'budget':budget,'ev':ev,'fee':b['fee'],
                                               'min_size':b['min_size'],'estimate':estimated})
        if len(mids) == len(e['bins']) and sum(mids.values()) > 0:
            payload['market_probabilities'] = {k:v/sum(mids.values()) for k,v in mids.items()}
        if not payload['candidates']:
            save_decision(db,e,at,current,'skip','Нет покупки с положительным EV после комиссии, запаса и ограничений ликвидности/баланса',f,payload)
            continue
        payload['selected'] = max(payload['candidates'],key=lambda x:x['ev'])
        payload['execute_after'] = stamp(current+timedelta(seconds=cfg['execution_delay_seconds']))
        payload['expires'] = stamp(current+timedelta(seconds=cfg['execution_delay_seconds']+cfg['execution_timeout_seconds']))
        save_decision(db,e,at,current,'pending','Выбран максимальный EV; ожидание следующего стакана после задержки',f,payload)


def execute_pending(db,cfg,clock=None):
    current = clock or now()
    for row in db.execute("SELECT * FROM decisions WHERE status='pending'").fetchall():
        payload = json.loads(row['payload'])
        chosen = payload['selected']
        # Earliest snapshot AFTER delay, even if a later one would be more attractive.
        book = db.execute('SELECT * FROM books WHERE token=? AND received>=? AND received<=? ORDER BY received,id LIMIT 1',
                          (chosen['token'],payload['execute_after'],stamp(current))).fetchone()
        if not book and current <= dt(payload['expires']):
            continue
        reason = None
        event_row = db.execute('SELECT parsed FROM events WHERE id=?',(row['event_id'],)).fetchone()
        latest_event = json.loads(event_row['parsed']) if event_row else {}
        current_bin = next((b for b in latest_event.get('bins',[]) if b['id']==chosen['market_id']), None)
        planned_bin = next((b for b in payload['event']['bins'] if b['id']==chosen['market_id']), None)
        if (latest_event.get('skip') or latest_event.get('closed')
                or latest_event.get('rules_hash') != payload['event']['rules_hash']
                or not current_bin or not current_bin['tradable'] or not planned_bin
                or any(current_bin[k] != planned_bin[k] for k in ('yes','no','tick','min_size','fee','lo','hi'))):
            reason = 'Изменились условия рынка или приём заявок остановлен'
        if not book or book['received'] > payload['expires']:
            reason = 'Нет стакана в пределах срока исполнения'
        elif not fresh_book(book,dt(book['received']),payload['config']):
            reason = 'Первый стакан после задержки просрочен'
        if reason:
            with db:
                db.execute("UPDATE decisions SET status='skip',reason=? WHERE event_id=? AND status='pending'",(reason,row['event_id']))
            continue
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT status FROM decisions WHERE event_id=?',(row['event_id'],)).fetchone()[0] != 'pending':
                continue
            available_budget = min(chosen['budget'],balance(db))
            actual = fill(json.loads(book['body']).get('asks',[]),available_budget,chosen['limit'],chosen['fee'])
            if actual['shares'] <= 0:
                db.execute("UPDATE decisions SET status='skip',reason='Нет ликвидности по предельной цене или свободного баланса' WHERE event_id=?",(row['event_id'],))
                continue
            # Minimum applies to intended order, not a partial IOC match.
            intended = available_budget/(chosen['limit']+fee_per_share(chosen['limit'],chosen['fee']))
            if intended < chosen['min_size']:
                db.execute("UPDATE decisions SET status='skip',reason='Меньше минимального размера заявки' WHERE event_id=?",(row['event_id'],))
                continue
            db.execute('INSERT INTO positions VALUES(?,?,?,?,?,?,?,?,NULL,NULL)',
                       (row['event_id'],chosen['market_id'],actual['shares'],actual['cost'],actual['fee'],book['received'],book['id'],dump(actual)))
            db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('buy:'+row['event_id'],book['received'],-actual['cost'],dump(actual)))
            db.execute("UPDATE decisions SET status='filled',reason='Виртуальная покупка по доступным уровням следующего стакана; остаток отменён' WHERE event_id=?",(row['event_id'],))
    settle(db)


def simulate(db,cfg,clock=None):
    decide(db,cfg,clock)
    execute_pending(db,cfg,clock)
