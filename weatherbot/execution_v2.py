"""Paper execution only. FIFO basis, durable orders, conservative maker queue.

No wallet or exchange mutation is implemented here. Legacy purchases are imported
without changing cash or rewriting their historical execution assumptions.
"""
import json,math,hashlib
from datetime import timedelta
from zoneinfo import ZoneInfo
from .core import now,stamp,dt,dump,fee_per_share,official_winner,current_book,matches_holding
from .storage import balance,meta
from .portfolio import scenarios,target_increment
from .intraday_model import predict,kelly_budget,day_bounds

SCHEMA='''
CREATE TABLE IF NOT EXISTS v_orders(id TEXT PRIMARY KEY,event_id TEXT,market_id TEXT,token TEXT,side TEXT,
 action TEXT,created TEXT,active_after TEXT,expires TEXT,status TEXT,reason TEXT,payload TEXT,
 quantity REAL,filled REAL DEFAULT 0,spent REAL DEFAULT 0,queue REAL DEFAULT 0,last_tape INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS v_lots(id TEXT PRIMARY KEY,event_id TEXT,market_id TEXT,token TEXT,side TEXT,
 created TEXT,original_qty REAL,original_cost REAL,qty REAL,basis REAL,rules_hash TEXT);
CREATE TABLE IF NOT EXISTS v_fills(id TEXT PRIMARY KEY,order_id TEXT,time TEXT,qty REAL,cash REAL,fee REAL,evidence TEXT);
CREATE TABLE IF NOT EXISTS v_disposals(id TEXT PRIMARY KEY,lot_id TEXT,time TEXT,kind TEXT,qty REAL,basis REAL,proceeds REAL,evidence TEXT);
CREATE TABLE IF NOT EXISTS v_tape(id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE,
 token TEXT,time TEXT,received TEXT,side TEXT,price REAL,qty REAL,generation TEXT,body TEXT);
CREATE INDEX IF NOT EXISTS v_tape_token ON v_tape(token,id);
CREATE TABLE IF NOT EXISTS v_depth(id INTEGER PRIMARY KEY AUTOINCREMENT,token TEXT,received TEXT,time TEXT,generation TEXT,levels TEXT);
CREATE INDEX IF NOT EXISTS v_depth_token ON v_depth(token,id);
CREATE TABLE IF NOT EXISTS v_ws_books(token TEXT PRIMARY KEY,received TEXT,time TEXT,generation TEXT,body TEXT);
'''
EPS=1e-7
def init(db):
    db.executescript(SCHEMA)
    if db.execute("SELECT 1 FROM meta WHERE key='execution_v2_migrated'").fetchone():return
    with db:
        db.execute('BEGIN IMMEDIATE')
        for r in db.execute("SELECT * FROM i_orders WHERE status='filled'").fetchall():
            p=json.loads(r['payload'])
            db.execute('INSERT OR IGNORE INTO v_lots VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       ('legacy:'+r['id'],r['event_id'],r['market_id'],r['token'],r['side'],r['created'],r['shares'],r['cost'],r['shares'],r['cost'],p['rules_hash']))
        db.execute("UPDATE i_orders SET status='skip',reason='Отмена неисполненной заявки при переходе на v2' WHERE status='pending'")
        db.execute("INSERT INTO meta VALUES('execution_v2_migrated',?)",(stamp(),))

def lots(db,event=None,token=None):
    q='SELECT * FROM v_lots WHERE qty>1e-7';params=[]
    if event:q+=' AND event_id=?';params.append(event)
    if token:q+=' AND token=?';params.append(token)
    return db.execute(q+' ORDER BY created,id',params).fetchall()

def active(db):return db.execute("SELECT * FROM v_orders WHERE status='pending' ORDER BY created,id").fetchall()
def reserve(r):
    if r['action']=='SELL':return 0.
    p=json.loads(r['payload']);return max(0,r['quantity']-r['filled'])*(p['limit']+fee_per_share(p['limit'],p['fee']))

def realized(db):
    old=db.execute("SELECT coalesce(sum(payout-cost),0) FROM i_orders WHERE status='settled'").fetchone()[0]
    return old+db.execute('SELECT coalesce(sum(proceeds-basis),0) FROM v_disposals').fetchone()[0]

def room(db,cfg,event,at,exclude=None):
    pending=[r for r in active(db) if r['id']!=exclude]
    reserved=sum(reserve(r) for r in pending)
    start,_=day_bounds(at.astimezone(ZoneInfo(cfg['timezone'])).date().isoformat())
    daily=db.execute('SELECT coalesce(sum(proceeds-basis),0) FROM v_disposals WHERE time>=?',(stamp(start),)).fetchone()[0]
    daily+=db.execute("SELECT coalesce(sum(payout-cost),0) FROM i_orders WHERE status='settled' AND settled>=?",(stamp(start),)).fetchone()[0]
    if daily<=-20 or realized(db)<=-50:return 0.
    # Lifetime entry spending is retained after sales: exits do not recycle the $10 cap.
    used=db.execute('SELECT coalesce(sum(original_cost),0) FROM v_lots WHERE event_id=?',(event,)).fetchone()[0]
    used+=db.execute("SELECT coalesce(sum(cost),0) FROM i_orders WHERE event_id=? AND status='settled'",(event,)).fetchone()[0]
    used+=sum(reserve(r) for r in pending if r['event_id']==event and r['action']=='BUY')
    opened=sum(r['basis'] for r in lots(db))+reserved
    return max(0,min(balance(db)-reserved,cfg['event_budget']-used,50-opened))

FEED_TIMEOUT_SECONDS = 25


def feed_snapshot(db):
    r=db.execute("SELECT value FROM meta WHERE key='v_feed'").fetchone()
    return json.loads(r[0]) if r else None


def market_snapshot(db):
    # Read the heartbeat and books from one SQLite snapshot. The stream can
    # keep writing in WAL mode while both paper accounts use these copies.
    with db:
        db.execute('BEGIN')
        heartbeat = feed_snapshot(db)
        generation = heartbeat.get('generation') if heartbeat else None
        books = {r['token']: r for r in db.execute('SELECT * FROM v_ws_books WHERE generation=?', (generation,))}
        return now(), (heartbeat, books)


def feed(db,at,market=None):
    p = feed_snapshot(db) if market is None else market[0]
    if p and p.get('connected') and 0 <= (at-dt(p['time'])).total_seconds() <= FEED_TIMEOUT_SECONDS:
        return p
    return None

def quote(db,token,at,ws=False,market=None,required='both'):
    if ws:
        r = (db.execute('SELECT * FROM v_ws_books WHERE token=?',(token,)).fetchone()
             if market is None else market[1].get(token))
        f = feed(db,at,market)
        if not r or not f or f['generation']!=r['generation']:return None
        source=r['time'];received=r['received'];raw=json.loads(r['body']);evidence={'ws':dict(r)}
    else:
        r=db.execute('SELECT * FROM books WHERE token=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1',(token,stamp(at))).fetchone()
        if not r:return None
        source=r['source_time'];received=r['received'];raw=json.loads(r['body']);evidence={'book_id':r['id']}
    if not current_book(source, received, at, 180):
        return None
    for side in ('bids','asks'):
        if any(not math.isfinite(float(x[k])) for x in raw.get(side,[]) for k in ('price','size')):return None
        if any(not 0<float(x['price'])<1 or float(x['size'])<0 for x in raw.get(side,[])):return None
    bid = max((float(x['price']) for x in raw.get('bids',[]) if float(x['size'])>0), default=None)
    ask = min((float(x['price']) for x in raw.get('asks',[]) if float(x['size'])>0), default=None)
    if bid is None and required!='asks':return None
    if ask is None and required!='bids':return None
    if bid is not None and ask is not None and bid>ask:return None
    return raw,bid,ask,evidence

def sell_depth(levels,quantity,limit,schedule):
    q=cash=fees=0.;used=[]
    for x in sorted(levels,key=lambda x:float(x['price']),reverse=True):
        p=float(x['price']);size=float(x['size'])
        if p+EPS<limit or not 0<p<1 or size<=0:continue
        amount=math.floor(min(size,quantity-q)*1e6)/1e6
        if amount<=0:break
        fee=amount*fee_per_share(p,schedule);q+=amount;cash+=amount*p-fee;fees+=fee
        used.append({'price':p,'qty':amount})
    return {'qty':q,'cash':cash,'fee':fees,'levels':used}

def opposite_depth(levels,quantity,limit,schedule,cash):
    q=cost=fees=0.;used=[]
    for x in sorted(levels,key=lambda x:float(x['price'])):
        p=float(x['price']);size=float(x['size'])
        if p>limit+EPS or not 0<p<1 or size<=0:continue
        unit=p+fee_per_share(p,schedule)
        amount=math.floor(min(size,quantity-q,max(0,cash-cost)/unit)*1e6)/1e6
        if amount<=0:continue
        q+=amount;cost+=amount*unit;fees+=amount*(unit-p);used.append({'price':p,'qty':amount})
    return {'qty':q,'cash':q-cost,'cost':cost,'fee':fees,'levels':used}

def dispose(db,token,qty,cash,at,kind,key,evidence):
    """Called in the same transaction as the cash ledger entry."""
    held=lots(db,token=token);total=sum(r['qty'] for r in held)
    if qty<=0 or qty>total+EPS:raise ValueError('Insufficient inventory')
    left=qty
    for r in held:
        take=min(left,r['qty'])
        if take<=EPS:break
        basis=r['basis']*take/r['qty'];proceeds=cash*take/qty
        db.execute('INSERT INTO v_disposals VALUES(?,?,?,?,?,?,?,?)',(key+':'+r['id'],r['id'],stamp(at),kind,take,basis,proceeds,dump(evidence)))
        db.execute('UPDATE v_lots SET qty=max(0,qty-?),basis=max(0,basis-?) WHERE id=?',(take,basis,r['id']))
        left-=take

def cancel(db,oid,reason):db.execute("UPDATE v_orders SET status='cancelled',reason=? WHERE id=? AND status='pending'",(reason,oid))

def submit(db,cfg,event,b,side,token,action,price,qty,at,model_received,reason,extra=None,market=None):
    if action not in ('BUY','SELL','HEDGE_MERGE') or not math.isfinite(price) or not math.isfinite(qty) or not 0<price<1 or qty<=0:return False
    if side not in ('YES','NO') or token!=b['yes' if side=='YES' else 'no']:return False
    if abs(price/b['tick']-round(price/b['tick']))>1e-6:return False
    # One durable outstanding operation per held token, avoiding shared tape/inventory reuse.
    if db.execute("SELECT 1 FROM v_orders WHERE token=? AND status='pending'",(token,)).fetchone():return False
    qty=math.floor(qty*1e6)/1e6
    if qty<b['min_size'] or price<=0:return False
    oid='v2:'+event['id']+':'+token+':'+action+':'+str(int(at.timestamp())//900)
    if db.execute('SELECT 1 FROM v_orders WHERE id=?',(oid,)).fetchone():return False
    p={'limit':price,'fee':b['fee'],'rules_hash':event['rules_hash'],'model_received':model_received,
       'tick':b['tick'],'min_size':b['min_size'],'bounds':[b['lo'],b['hi']],**(extra or {})}
    queue=0.
    if action=='BUY':
        q=quote(db,token,at,ws=True,market=market)
        if not q or price>=q[2]-EPS:return False
        if cfg.get('paired_execution'):
            p['paired_token']=b['no' if side=='YES' else 'yes']
            p['seen_tx']=[]
            p['trade_volume']={'direct':0.,'mirror':0.,'applied':0.}
        p['generation']=q[3]['ws']['generation']
        # All displayed bids at or above our quote are ahead; no cancellation credit.
        queue=sum(float(x['size']) for x in q[0]['bids'] if float(x['price'])>=price-EPS)
        p['queue_initial']=queue;p['activation_checked']=False;p['quote_evidence']=q[3]
        available=min(5.,room(db,cfg,event['id'],at))
        qty=min(qty,math.floor(available/(price+fee_per_share(price,b['fee']))*1e6)/1e6)
        if qty<b['min_size']:return False
    else:
        if qty>sum(r['qty'] for r in lots(db,token=token))+EPS:return False
        if action=='HEDGE_MERGE':
            if p.get('opposite_token')!=b['no' if side=='YES' else 'yes']:return False
            available=max(0,balance(db)-sum(reserve(r) for r in active(db)))
            qty=min(qty,math.floor(available/(price+fee_per_share(price,b['fee']))*1e6)/1e6)
            if qty<b['min_size']:return False
    tape=db.execute('SELECT coalesce(max(id),0) FROM v_tape').fetchone()[0]
    with db:
        db.execute('INSERT INTO v_orders(id,event_id,market_id,token,side,action,created,active_after,expires,status,reason,payload,quantity,queue,last_tape) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
          (oid,event['id'],b['id'],token,side,action,stamp(at),stamp(at+timedelta(seconds=30)),stamp(at+timedelta(seconds=600 if action=='BUY' else 330)), 'pending',reason,dump(p),qty,queue,tape))
    return True

def event_for_order(db,r,at):
    er=db.execute('SELECT * FROM events WHERE id=?',(r['event_id'],)).fetchone()
    if not er or not 0<=(at-dt(er['received'])).total_seconds()<=300:return None
    e=json.loads(er['parsed']);p=json.loads(r['payload'])
    b=next((x for x in e['bins'] if x['id']==r['market_id']),None)
    if e['skip'] or e['closed'] or e['rules_hash']!=p['rules_hash'] or not b or not b['tradable'] or b['tick']!=p['tick'] or b['fee']!=p['fee'] or b['min_size']!=p['min_size']:return None
    if 'bounds' in p and p['bounds'] != [b['lo'],b['hi']]:return None
    own, other = (b['yes'],b['no']) if r['side']=='YES' else (b['no'],b['yes'])
    if r['token'] != own or p.get('paired_token',other) != other or p.get('opposite_token',other) != other:
        return None
    return e,b

def process_pending(db, cfg, order_id, checked_at, paused):
    """Run inside the writer transaction that established checked_at."""
    order = db.execute("SELECT * FROM v_orders WHERE id=? AND status='pending'", (order_id,)).fetchone()
    if not order:
        return
    if paused:
        cancel(db, order_id, 'Пауза оператора')
        return
    payload = json.loads(order['payload'])
    expired = checked_at >= dt(order['expires'])
    if expired and order['action'] == 'BUY' and not payload.get('activation_checked'):
        cancel(db, order_id, 'Истёк срок заявки')
        return
    if not event_for_order(db, order, checked_at):
        cancel(db, order_id, 'Изменились условия или свежесть рынка')
        return
    if not 0 <= (checked_at - dt(payload['model_received'])).total_seconds() <= 3600:
        cancel(db, order_id, 'Устарел прогноз')
        return
    if checked_at < dt(order['active_after']):
        return
    if order['action'] == 'BUY':
        execute_maker(db, cfg, order, payload, checked_at)
    else:
        execute_exit(db, order, payload, checked_at)
    if expired:
        # Process eligible evidence received before the deadline, then expire
        # only a still-open remainder.
        cancel(db, order_id, 'Истёк срок заявки')


def tick_accounts(accounts, at=None, paused=False):
    """All accounts share a SQLite connection, market snapshot and clock."""
    pending = [(account, cfg, row['id']) for account, cfg in accounts for row in active(account)]
    checked_at = at
    if pending:
        connection = accounts[0][0]
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            # The stream can update while waiting for the lock. Read the clock
            # only once, after the feed and tape are stable for both accounts.
            if checked_at is None:
                checked_at = now()
            for account, cfg, order_id in pending:
                process_pending(account, cfg, order_id, checked_at, paused)
    if checked_at is None:
        checked_at = now()
    for account, _ in accounts:
        settle(account, checked_at)


def tick(db, cfg, at=None, paused=False):
    tick_accounts([(db, cfg)], at, paused)


def paired_volume(payload, trade, mirror):
    tx = json.loads(trade['body']).get('transaction_hash')
    seen = payload.setdefault('seen_tx', [])
    if 'trade_volume' not in payload:
        if not tx or tx in seen:
            return 0.
        seen.append(tx)
        return trade['qty']
    if tx and tx in seen:
        return 0.
    if tx:
        seen.append(tx)

    volume = payload['trade_volume']
    leg = 'mirror' if mirror else 'direct'
    volume[leg] += trade['qty']
    if not tx:
        volume['missing_hash'] = True
    if volume.get('missing_hash'):
        # Without a common trade ID, either leg may describe the same trades.
        # Count only the increase in the larger cumulative volume.
        attributable = max(volume['direct'], volume['mirror'])
    else:
        attributable = volume['direct'] + volume['mirror']
    increment = max(0., attributable - volume['applied'])
    volume['applied'] += increment
    return increment


def execute_maker(db,cfg,r,p,at):
    f = feed_snapshot(db)
    if not f:
        cancel(db, r['id'], 'Нет состояния ленты')
        return
    age = (at - dt(f['time'])).total_seconds()
    if age < 0:
        # A newer snapshot cannot be used at this timestamp. Try on the next tick.
        return
    if f['generation'] != p['generation']:
        cancel(db, r['id'], 'Лента переподключилась')
        return
    if not f.get('connected'):
        cancel(db, r['id'], 'Соединение с лентой закрыто')
        return
    if age > FEED_TIMEOUT_SECONDS:
        cancel(db, r['id'], f'Нет сообщений ленты дольше {FEED_TIMEOUT_SECONDS} секунд')
        return
    if not p.get('activation_checked'):
        q=quote(db,r['token'],at,ws=True)
        if not q:
            cancel(db,r['id'],'Нет свежего двустороннего стакана при активации')
            return
        if p['limit']>=q[2]-EPS:cancel(db,r['id'],'Post-only: цена пересекла продажу до активации');return
        # Re-estimate conservatively after simulated submission latency.
        ahead=max(r['queue'],sum(float(x['size']) for x in q[0]['bids'] if float(x['price'])>=p['limit']-EPS))
        last=db.execute('SELECT coalesce(max(id),0) FROM v_tape').fetchone()[0]
        p['activation_checked']=True
        p['activated']=stamp(at)
        p['queue_active']=ahead
        if p.get('paired_token'):
            p['activation_book']=q[3]
        db.execute('UPDATE v_orders SET queue=?,last_tape=?,payload=? WHERE id=?',(ahead,last,dump(p),r['id']))
        return
    pair=p.get('paired_token')
    rows=db.execute('SELECT * FROM v_tape WHERE token IN (?,?) AND id>? AND received<=? ORDER BY id',
                    (r['token'],pair,r['last_tape'],stamp(at))).fetchall()
    queue=r['queue'];filled=r['filled'];spent=r['spent']
    for t in rows:
        db.execute('UPDATE v_orders SET last_tape=? WHERE id=?',(t['id'],r['id']))
        if t['generation']!=p['generation'] or t['time']<p.get('activated',r['active_after']):continue
        if t['time']>=r['expires'] or t['received']>=r['expires']:continue
        if not 0<=(dt(t['received'])-dt(t['time'])).total_seconds()<=15 or (at-dt(t['received'])).total_seconds()>180:continue
        mirror=t['token']!=r['token']
        if t['side']!=('BUY' if mirror else 'SELL'):continue
        price=1-t['price'] if mirror else t['price']
        touch=abs(price-p['limit'])<=EPS
        if price>p['limit']+EPS or (touch and not pair):continue
        volume=t['qty']
        if pair:
            volume=paired_volume(p,t,mirror)
            db.execute('UPDATE v_orders SET payload=? WHERE id=?',(dump(p),r['id']))
        available=max(0,volume-queue);queue=max(0,queue-volume)
        # Only 25% of residual observed volume is attributed to us.
        q=min(available*.25,r['quantity']-filled,room(db,cfg,r['event_id'],at,r['id'])/p['limit'])
        q=math.floor(q*1e6)/1e6
        if q<=EPS:continue
        cost=q*p['limit'];key=r['id']+':tape:'+str(t['id'])
        db.execute('INSERT INTO v_fills VALUES(?,?,?,?,?,?,?)',(key,r['id'],stamp(at),q,-cost,0,dump({'tape_id':t['id'],'queue_after':queue,'policy':'paired_queue_25pct' if pair else 'strict_through_25pct','mirror':mirror,'touch':touch,'effective_price':price})))
        db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('v-fill:'+key,stamp(at),-cost,'maker paper BUY'))
        db.execute('INSERT INTO v_lots VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET original_qty=original_qty+excluded.qty,original_cost=original_cost+excluded.basis,qty=qty+excluded.qty,basis=basis+excluded.basis',
             (r['id'],r['event_id'],r['market_id'],r['token'],r['side'],stamp(at),q,cost,q,cost,p['rules_hash']))
        filled+=q;spent+=cost
        if filled>=r['quantity']-EPS:break
    db.execute('UPDATE v_orders SET queue=?,filled=?,spent=?,status=? WHERE id=?',(queue,filled,spent,'filled' if filled>=r['quantity']-EPS else 'pending',r['id']))

def execute_exit(db,r,p,at):
    token=p.get('opposite_token') if r['action']=='HEDGE_MERGE' else r['token']
    book=db.execute('SELECT * FROM books WHERE token=? AND received>=? AND received<=? ORDER BY received,id LIMIT 1',(token,r['active_after'],stamp(at))).fetchone()
    if not book:return
    if book['received']>=r['expires'] or not 0<=(dt(book['received'])-dt(book['source_time'])).total_seconds()<=180:
        cancel(db,r['id'],'Первый следующий стакан устарел');return
    raw=json.loads(book['body']);qty=min(r['quantity'],sum(x['qty'] for x in lots(db,token=r['token'])))
    if r['action']=='SELL':matched=sell_depth(raw.get('bids',[]),qty,p['limit'],p['fee'])
    else:
        cash=max(0,balance(db)-sum(reserve(x) for x in active(db) if x['id']!=r['id']))
        matched=opposite_depth(raw.get('asks',[]),qty,p['limit'],p['fee'],cash)
        matched['cash']-=matched['qty']*p['merge_cost_per_share']
    if matched['qty']<=EPS:cancel(db,r['id'],'Нет объёма по лимиту в следующем стакане');return
    if matched['cash']/matched['qty']+EPS<p['min_net_per_share']:cancel(db,r['id'],'Выход больше не покрывает минимальную цену');return
    key=r['id']+':exit';cash=matched['cash']
    if r['action']=='HEDGE_MERGE':
        # Original token inventory secures every paired share. Credit only on merge.
        db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('v-hedge:'+key,stamp(at),-matched['cost'],'paper opposite BUY'))
        db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('v-merge:'+key,stamp(at),matched['qty']*(1-p['merge_cost_per_share']),'paper paired MERGE'))
    else:db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('v-sell:'+key,stamp(at),cash,'paper SELL'))
    dispose(db,r['token'],matched['qty'],cash,at,r['action'],key,{'book_id':book['id'],**matched})
    db.execute('INSERT INTO v_fills VALUES(?,?,?,?,?,?,?)',(key,r['id'],stamp(at),matched['qty'],cash,matched['fee'],dump({'book_id':book['id'],**matched})))
    db.execute("UPDATE v_orders SET status='filled',filled=?,spent=?,reason='Выход исполнен; неисполненный остаток отменён' WHERE id=?",(matched['qty'],-cash,r['id']))

def settlement_matches(db, event, lot, winner):
    if lot['rules_hash'] != event['rules_hash']:
        return False
    entry = db.execute('SELECT payload FROM v_orders WHERE id=?',(lot['id'],)).fetchone()
    bounds = json.loads(entry[0]).get('bounds') if entry else None
    return matches_holding(event,lot,winner,bounds)


def settle(db,at):
    for event_id in {r['event_id'] for r in lots(db)}:
        er=db.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()
        if not er:continue
        e=json.loads(er['parsed']);winner=official_winner(json.loads(er['raw']))
        if e['skip'] or not winner:continue
        recorded=db.execute('SELECT winner FROM results WHERE event_id=?',(event_id,)).fetchone()
        if recorded and recorded[0]!=winner:continue
        with db:
            db.execute('BEGIN IMMEDIATE')
            for token in {r['token'] for r in lots(db,event=event_id)}:
                held=lots(db,token=token)
                if not all(settlement_matches(db,e,lot,winner) for lot in held):continue
                qty=sum(r['qty'] for r in held);won=(held[0]['market_id']==winner)==(held[0]['side']=='YES')
                cash=qty if won else 0;key='settle:'+token
                db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('v-'+key,stamp(at),cash,dump({'winner':winner})))
                dispose(db,token,qty,cash,at,'SETTLE',key,{'winner':winner})
            for r in active(db):
                if r['event_id']==event_id:cancel(db,r['id'],'Событие рассчитано')

def evaluate(db,cfg,at=None,paused=False,market=None):
    from .intraday import latest_request
    at=at or now();today=at.astimezone(ZoneInfo(cfg['timezone'])).date();summary=[]
    forecast=latest_request(db,'ENSEMBLE',at,3600);obs=latest_request(db,'AWC_METAR',at,300)
    for er in db.execute('SELECT * FROM events WHERE day>=? AND day<=?',(today.isoformat(),(today+timedelta(days=2)).isoformat())).fetchall():
        e=json.loads(er['parsed']);pid='v2:'+e['id']+':'+str(int(at.timestamp())//900)
        if e['skip'] or e['closed'] or not 0<=(at-dt(er['received'])).total_seconds()<=300:continue
        if db.execute('SELECT 1 FROM i_predictions WHERE id=?',(pid,)).fetchone():continue
        payload={'event':e,'asof':stamp(at),'model_request':forecast['id'],'model_received':forecast['received'],'observation_request':obs['id'],'execution_version':3 if cfg.get('paired_execution') else 2}
        try:
            model=predict(json.loads(forecast['body']),e,at,json.loads(obs['body']));payload.update(model)
            result=plan(db,cfg,e,model,at,forecast['received'],paused,market=market);payload.update(result)
        except (ValueError,TypeError,KeyError) as exc:payload['reason']=str(exc)
        with db:db.execute('INSERT OR IGNORE INTO i_predictions VALUES(?,?,?,?)',(pid,e['id'],stamp(at),dump(payload)))
        summary.append({'day':e['day'],'reason':payload['reason']})
    return summary

def plan(db,cfg,e,model,at,model_received,paused,market=None):
    if paused:return {'reason':'Пауза оператора'}
    mids={};candidates=[];actions=[]
    equity=balance(db)+sum(r['basis'] for r in lots(db))
    for b in e['bins']:
        if not b['tradable']:continue
        yesquote=quote(db,b['yes'],at)
        if yesquote:mids[b['id']]=(yesquote[1]+yesquote[2])/2
        for side,token,other,lower,upper in [('YES',b['yes'],b['no'],model['yes_lower'][b['id']],1-model['no_lower'][b['id']]),('NO',b['no'],b['yes'],model['no_lower'][b['id']],1-model['yes_lower'][b['id']])]:
            if db.execute("SELECT 1 FROM v_orders WHERE token=? AND status='pending'",(token,)).fetchone():continue
            held=lots(db,token=token);quantity=sum(r['qty'] for r in held);basis=sum(r['basis'] for r in held)
            if quantity>EPS:
                # Selling needs a bid. A covered merge only needs an ask on the
                # opposite outcome. Near resolution the other side is often empty.
                q=quote(db,token,at,required='bids')
                opp=quote(db,other,at,required='asks')
                # Max half the holding per review; small lots may be closed entirely.
                amount=quantity/2 if quantity/2>=b['min_size'] else quantity
                choices=[]
                if q:
                    sell=sell_depth(q[0]['bids'],amount,q[1],b['fee'])
                    if sell['qty']>=b['min_size']:
                        choices.append(('SELL',sell['cash']/sell['qty'],q[1],sell['qty'],{}))
                if opp:
                    available=max(0,balance(db)-sum(reserve(r) for r in active(db)))
                    hedged=opposite_depth(opp[0]['asks'],amount,opp[2],b['fee'],available)
                    if hedged['qty']>=b['min_size']:choices.append(('HEDGE_MERGE',hedged['cash']/hedged['qty']-.002,opp[2],hedged['qty'],{'opposite_token':other,'merge_cost_per_share':.002}))
                if choices:
                    action,net,price,size,extra=max(choices,key=lambda x:x[1])
                    # Exit only above the most optimistic model probability, or lock
                    # a material profit at nearly certain market prices.
                    threshold=min(.98,max(upper+.02,basis/quantity+.02))
                    if net>=threshold:
                        if submit(db,cfg,e,b,side,token,action,price,size,at,model_received,'Частичный выход по выгодной чистой цене',{'min_net_per_share':threshold,**extra}):actions.append(action)
                        continue
            # Never initiate a naked opposite entry: it is reserved for covered exits.
            if lots(db,token=other) or db.execute("SELECT 1 FROM v_orders WHERE token=? AND status='pending'",(other,)).fetchone():continue
            ws=quote(db,token,at,ws=True,market=market)
            if not ws or ws[2]-ws[1]>.08:continue
            price=math.floor(min(.90,ws[1]+b['tick'],ws[2]-b['tick'])/b['tick']+1e-8)*b['tick']
            if price<.03 or lower-price<.05:continue
            # No repeat entry shortly after a fill or a disposal.
            last=db.execute('SELECT max(time) FROM v_fills f JOIN v_orders o ON o.id=f.order_id WHERE o.token=?',(token,)).fetchone()[0]
            if last and (at-dt(last)).total_seconds()<1800:continue
            committed=db.execute('SELECT coalesce(sum(original_cost),0) FROM v_lots WHERE token=?',(token,)).fetchone()[0]
            target=min(cfg['event_budget'],kelly_budget(lower,price,equity))
            budget=target_increment(target,committed,room(db,cfg,e['id'],at),5.)
            size=math.floor(budget/(price+fee_per_share(price,b['fee']))*1e6)/1e6
            if size<b['min_size']:continue
            held_event=[{'market_id':r['market_id'],'side':r['side'],'shares':r['qty'],'cost':r['basis']} for r in lots(db,event=e['id'])]
            outcomes=scenarios(e['bins'],held_event+[{'market_id':b['id'],'side':side,'shares':size,'cost':size*price}])
            if min(outcomes.values()) < -cfg['event_budget']-EPS:continue
            candidates.append((size*(lower-price),b,side,token,price,size,{'target_cost':target,'already_committed':committed,'scenario_pnl_after':outcomes,'probability_lower':lower}))
    if candidates:
        _,b,side,token,price,size,extra=max(candidates,key=lambda x:x[0])
        if submit(db,cfg,e,b,side,token,'BUY',price,size,at,model_received,'Пассивная лимитная покупка',extra,market=market):actions.append('BUY')
    baseline={k:v/sum(mids.values()) for k,v in mids.items()} if len(mids)==len(e['bins']) and sum(mids.values())>0 else None
    return {'reason':', '.join(actions) if actions else 'Нет подходящей цены, лимита риска или непрерывной ленты','candidates':len(candidates),'market_probabilities':baseline}

def audit(db):
    """Reconcile every dollar after migration; fail visibly on accounting drift."""
    migration=db.execute("SELECT value FROM meta WHERE key='execution_v2_migrated'").fetchone()
    if not migration:return
    for r in db.execute('SELECT * FROM v_lots'):
        d=db.execute('SELECT coalesce(sum(qty),0),coalesce(sum(basis),0) FROM v_disposals WHERE lot_id=?',(r['id'],)).fetchone()
        if abs(r['original_qty']-r['qty']-d[0])>1e-5 or abs(r['original_cost']-r['basis']-d[1])>1e-5:raise ValueError('Inventory reconciliation failed')
    original=db.execute("SELECT coalesce(sum(amount),0) FROM ledger WHERE key NOT LIKE 'v-%'").fetchone()[0]
    delta=db.execute('SELECT coalesce(sum(cash),0) FROM v_fills').fetchone()[0]
    delta+=db.execute("SELECT coalesce(sum(proceeds),0) FROM v_disposals WHERE kind='SETTLE'").fetchone()[0]
    if abs(balance(db)-original-delta)>1e-5:raise ValueError('Cash reconciliation failed')

def report(db,cfg):
    opened=lots(db);orders=db.execute('SELECT * FROM v_orders ORDER BY created DESC LIMIT 20').fetchall()
    good=db.execute("SELECT value FROM meta WHERE key='i_success'").fetchone()
    cycle=db.execute("SELECT value FROM meta WHERE key='i_cycle'").fetchone()
    buys=db.execute('SELECT count(*) FROM v_lots').fetchone()[0]
    olddone=db.execute("SELECT count(*) FROM i_orders WHERE status='settled'").fetchone()[0]
    done=db.execute('SELECT count(*) FROM v_lots WHERE qty<=1e-7').fetchone()[0]+olddone
    f=feed(db,now())
    lines=['# Внутридневной бот — исполнение v2, только виртуальные деньги','Тип: внутридневной ансамбль',
        f'Свободный баланс: ${balance(db):.4f}.',f"В открытых позициях по себестоимости с комиссией: ${sum(r['basis'] for r in opened):.4f}; позиций: {len(opened)}.",
        f'Реализованный результат после комиссии: ${realized(db):+.4f}.',f'Покупок: {buys+olddone}; рассчитано: {done}; ожидают исполнения: {len(active(db))}.',
        f"Последний полностью успешный сбор: {good[0] if good else 'ещё не было'}",f"Лента сделок: {'подключена' if f else 'нет свежего соединения — пассивные входы запрещены'}.",
        f"Зарезервировано под заявки: ${sum(reserve(r) for r in active(db)):.4f}.",
        'Модель не калибрована; прибыльность не доказана. Сегодня, завтра и послезавтра; пересмотр каждые 15 минут.',
        'Последний цикл: '+(cycle[0] if cycle else 'ещё не было'),'','## Заявки и выходы']
    for r in orders:
        er=db.execute('SELECT parsed FROM events WHERE id=?',(r['event_id'],)).fetchone();e=json.loads(er[0]) if er else {}
        label=next((b['label'] for b in e.get('bins',[]) if b['id']==r['market_id']),r['market_id'])
        action={'BUY':'Лимитная покупка','SELL':'Продажа','HEDGE_MERGE':'Противоположная покупка + объединение'}[r['action']]
        status={'pending':'ожидает','filled':'исполнена','cancelled':'остаток отменён'}[r['status']]
        when=dt(r['created']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M МСК')
        lines.append(f"{when} | {e.get('day','')} {label} {r['side']} | {action} | {status} | {r['filled']:.4f}/{r['quantity']:.4f} долей | {r['reason']}")
    lines+=['','## Открытые позиции']
    for r in opened:
        er=db.execute('SELECT parsed FROM events WHERE id=?',(r['event_id'],)).fetchone();e=json.loads(er[0]) if er else {}
        label=next((b['label'] for b in e.get('bins',[]) if b['id']==r['market_id']),r['market_id'])
        lines.append(f"{e.get('day','')} | {label} {r['side']} | {r['qty']:.4f} долей | оставшаяся себестоимость ${r['basis']:.4f}")
    # Reuse the paired scoring implementation; do not silently lose model evaluation
    # when replacing the order/inventory accounting subsystem.
    from .intraday import report as legacy_report
    base=legacy_report(db,{**cfg,'execution_v2':False})
    scoring=base.split('## Качество на одинаковых событиях и часах',1)[1].split('## Ограничения',1)[0]
    lines+=['','## Качество на одинаковых событиях и часах',scoring.strip()]
    lines+=['','## Ограничения исполнения',
      '- BUY: post-only, задержка минимум 30 с, срок 10 минут. Очередь: весь видимый объём по нашей цене и выше. Отмены чужих заявок не продвигают нашу очередь.',
      '- Исполнение только после SELL-сделок строго ниже нашего лимита, исчерпания очереди и с долей участия 25%. Касание цены не считается исполнением. Maker-комиссия 0; rebates не начисляются.',
      '- Разрыв ленты или перезапуск отменяет остаток заявки. Фактическая очередь биржи неизвестна; это консервативная симуляция, не доказательство реального исполнения.',
      '- SELL и HEDGE_MERGE: первый следующий REST-стакан после 30 с, реальная глубина, лимит, комиссия. Неисполненный остаток отменяется. Объединение в paper атомарно; реальные две операции несут дополнительный риск.',
      '- MERGE: покупка противоположных долей только под уже имеющиеся, с резервированием денег и условным запасом 0.2¢ на долю. Этот запас не является оценкой фактической сетевой комиссии.',
      '- До $5 на вход, $10 суммарно потраченных на входы одного события, $50 открытого риска с резервами. Продажа не обнуляет бюджет события. Дневной реализованный убыток $20 или суммарный $50 запрещает новые входы.',
      '- Выход за один пересмотр: до половины позиции; маленькая позиция может закрыться целиком. Цель выхода сравнивается с верхней оценкой вероятности и себестоимостью.',
      '- Пауза outputs/PAUSE_INTRADAY отменяет ожидающие заявки; официальные расчёты продолжаются. Кошелька и реальной торговли нет.']
    return '\n'.join(lines)+'\n'
