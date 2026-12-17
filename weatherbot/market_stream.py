"""Read-only CLOB public WebSocket. Disconnects invalidate paper maker queues."""
import json,time,uuid,threading,sqlite3,hashlib,math,logging
from datetime import datetime,timezone
from .core import now,stamp,dt,dump
from .storage import meta

def record(db,message,generation,received=None,books=None):
    received=received or now();books=books if books is not None else {}
    if isinstance(message,list):
        for item in message:record(db,item,generation,received,books)
        return
    kind=message.get('event_type');token=str(message.get('asset_id',''))
    if kind not in ('book','price_change','last_trade_price','tick_size_change'):return
    source=datetime.fromtimestamp(float(message['timestamp'])/1000,timezone.utc)
    # Initial books carry the time of the last book change. Quiet tokens
    # still need that baseline before their first incremental update.
    age = (received-source).total_seconds()
    if age < 0 or (kind != 'book' and age > 15):
        return
    if kind=='tick_size_change':raise ValueError('Tick changed; reset subscription and paper queues')
    if kind=='last_trade_price':
        price=float(message['price']);qty=float(message['size']);side=message['side']
        if not math.isfinite(price) or not math.isfinite(qty) or not 0<price<1 or qty<=0 or side not in ('BUY','SELL'):return
        key=hashlib.sha256(dump({k:message.get(k) for k in ('asset_id','timestamp','price','size','side','transaction_hash')}).encode()).hexdigest()
        with db:db.execute('INSERT OR IGNORE INTO v_tape(fingerprint,token,time,received,side,price,qty,generation,body) VALUES(?,?,?,?,?,?,?,?,?)',
                           (key,token,stamp(source),stamp(received),side,price,qty,generation,dump(message)))
        return
    changed=set()
    if kind=='book':
        book={s:{str(float(x['price'])):float(x['size']) for x in message.get(s,[])
                 if float(x['size'])!=0} for s in ('bids','asks')}
        books[token]=book;changed.add(token)
        # Older baselines may seed future deltas, but cannot be quoted now.
        if age > 180:
            with db:
                db.execute('DELETE FROM v_ws_books WHERE token=? AND generation=?',(token,generation))
            return
    else:
        for x in message.get('price_changes',[]):
            tok=str(x['asset_id'])
            if tok not in books:continue  # Never manufacture a book from deltas alone.
            side={'BUY':'bids','SELL':'asks'}[x['side']];price=str(float(x['price']));qty=float(x['size'])
            if qty==0:books[tok][side].pop(price,None)
            else:books[tok][side][price]=qty
            changed.add(tok)
    with db:
        for tok in changed:
            raw={s:[{'price':p,'size':q} for p,q in levels.items()] for s,levels in books[tok].items()}
            if any(not math.isfinite(float(x[k])) for s in raw.values() for x in s for k in ('price','size')):raise ValueError('Invalid stream book')
            # Keep changes to the first five levels, bounded across all tokens.
            levels=dump({side:sorted(((float(k),v) for k,v in values.items()),
                                     reverse=side=='bids')[:5] for side,values in books[tok].items()})
            prev=db.execute('SELECT generation,levels FROM v_depth WHERE token=? ORDER BY id DESC LIMIT 1',(tok,)).fetchone()
            if not prev or tuple(prev)!=(generation,levels):
                seq=db.execute('INSERT INTO v_depth(token,received,time,generation,levels) VALUES(?,?,?,?,?)',
                               (tok,stamp(received),stamp(source),generation,levels)).lastrowid
                if seq%5000==0:
                    db.execute('DELETE FROM v_depth WHERE id<=?',(seq-1000000,))
            db.execute('INSERT OR REPLACE INTO v_ws_books VALUES(?,?,?,?,?)',(tok,stamp(received),stamp(source),generation,dump(raw)))

class MarketStream:
    def __init__(self,path):self.path=path;self.stop_event=threading.Event();self.thread=None
    def start(self):
        self.thread=threading.Thread(target=self.run,name='public-market-stream',daemon=True);self.thread.start();return self
    def stop(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=8)
    def tokens(self,db):
        result=set()
        for row in db.execute('SELECT parsed FROM events'):
            e=json.loads(row[0])
            if e['skip'] or e['closed']:continue
            if abs((datetime.fromisoformat(e['day']).date()-now().date()).days)>3:continue
            for b in e['bins']:
                if b['tradable']:result.update((b['yes'],b['no']))
        return result
    def run(self):
        import websocket
        db=sqlite3.connect(self.path,timeout=30);db.row_factory=sqlite3.Row
        while not self.stop_event.is_set():
            ws=None;generation=uuid.uuid4().hex
            try:
                tokens=self.tokens(db)
                if not tokens:self.stop_event.wait(3);continue
                meta(db,'v_feed',dump({'connected':False,'generation':generation,'time':stamp()}))
                ws=websocket.create_connection('wss://ws-subscriptions-clob.polymarket.com/ws/market',timeout=5)
                ws.send(dump({'assets_ids':sorted(tokens),'type':'market','custom_feature_enabled':True}))
                books={};last_ping=0;last_rx=time.monotonic();last_tokens=time.monotonic()
                while not self.stop_event.is_set():
                    clock=time.monotonic()
                    if clock-last_ping>=10:ws.send('PING');last_ping=clock
                    if clock-last_rx>25:raise TimeoutError('No stream heartbeat')
                    if clock-last_tokens>=30:
                        if self.tokens(db)!=tokens:break  # Reconnect: lose queue priority explicitly.
                        last_tokens=clock
                    try:raw=ws.recv()
                    except websocket.WebSocketTimeoutException:continue
                    if not raw:raise ConnectionError('Stream closed')
                    last_rx=time.monotonic()
                    if raw!='PONG':record(db,json.loads(raw),generation,books=books)
                    meta(db,'v_feed',dump({'connected':True,'generation':generation,'time':stamp(),'tokens':len(tokens)}))
            except Exception as exc:
                logging.warning('Public stream: %s',exc)
            finally:
                meta(db,'v_feed',dump({'connected':False,'generation':generation,'time':stamp()}))
                if ws:
                    try:ws.close()
                    except Exception:pass
            self.stop_event.wait(3)
        db.close()
