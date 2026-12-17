"""Two paper accounts share only market data, forecasts and connection status."""
import re
import json
from zoneinfo import ZoneInfo
from . import execution_v2 as v
from .core import stamp, dt, dump
from .storage import balance

PRIVATE = ('ledger','v_orders','v_lots','v_fills','v_disposals','i_predictions')
NAMES = re.compile(r'\b('+'|'.join(PRIVATE)+r')\b')


class Shadow:
    """Route fixed internal portfolio SQL to sibling tables. Values stay bound."""
    def __init__(self, db):
        self.db = db

    def execute(self, sql, args=()):
        return self.db.execute(NAMES.sub(r'shadow_\1', sql), args)

    def __enter__(self):
        self.db.__enter__()
        return self

    def __exit__(self, *exc):
        return self.db.__exit__(*exc)


def start(db):
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM meta WHERE key='parallel_start'").fetchone():
            return
        if v.active(db):
            raise ValueError('Start comparison between orders')
        v.audit(db)
        for name in PRIVATE:
            ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()[0]
            db.execute(NAMES.sub(r'shadow_\1', ddl))
            db.execute(f'INSERT INTO shadow_{name} SELECT * FROM {name}')
        state = dict(time=stamp(), realized=v.realized(db), cash=balance(db))
        db.execute("INSERT INTO meta VALUES('parallel_start',?)", (dump(state),))
        v.audit(Shadow(db))


def tick_both(db, cfg, paused):
    accounts = [(db, cfg)]
    if cfg.get('parallel_v3'):
        accounts.append((Shadow(db), {**cfg, 'paired_execution': True}))
    v.tick_accounts(accounts, paused=paused)
    for account, _ in accounts:
        v.audit(account)


def paired_orders(db, start):
    # Older V3 orders predate the shared book snapshot and volume counters.
    first = db.execute("""SELECT min(created) FROM shadow_v_orders
        WHERE action='BUY' AND created>=? AND json_type(payload,'$.trade_volume')='object'""",
        (start,)).fetchone()[0]
    if not first:
        return []
    query = """SELECT id,created,event_id,market_id,side,status,filled,spent,quantity,reason,json_extract(payload,'$.limit') AS price
               FROM v_orders WHERE action='BUY' AND created>=? ORDER BY created DESC,id"""
    # IDs identify a 15-minute window. A retry in that window may use a
    # different snapshot, so compare the decision timestamp as well.
    accounts = [{(row['id'],row['created'],row['market_id'],row['side']): row
                 for row in account.execute(query,(first,))}
                for account in (db,Shadow(db))]
    left, right = accounts
    common = [key for key in left.keys() & right.keys()
              if abs(left[key]['price']-right[key]['price']) < v.EPS]
    executed = [sum(rows[key]['filled']>v.EPS for key in common) for rows in accounts]
    when = dt(first).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M')
    lines = [f'С {when} МСК | заявок V2 {len(left)}, V3 {len(right)} | совпали по рынку, времени и цене {len(common)} | из них с исполнением V2 {executed[0]}, V3 {executed[1]}',
             '', '## Последние лимитные покупки V2 и V3']
    keys = sorted(left.keys() | right.keys(),key=lambda key: ((left.get(key) or right[key])['created'],key),reverse=True)
    def describe(order):
        if order is None:
            return 'нет заявки'
        state = {'pending':'ожидает','filled':'исполнена','cancelled':order['reason']}[order['status']]
        if order['filled'] > v.EPS and order['status'] != 'filled':
            if order['status'] == 'pending':
                state = 'частично, остаток ожидает'
            else:
                remainder = ('срок остатка истёк' if order['reason'] == 'Истёк срок заявки'
                             else 'остаток отменён — ' + order['reason'])
                state = f"частично на ${order['spent']:.2f}, {remainder}"
        return f"{100*order['price']:g}¢, {order['filled']:.4f}/{order['quantity']:.4f} долей, {state}"
    for key in keys[:12]:
        order = left.get(key) or right[key]
        at = dt(order['created']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M')
        row = db.execute('SELECT parsed FROM events WHERE id=?',(order['event_id'],)).fetchone()
        event = json.loads(row[0]) if row else {}
        label = next((b['label'] for b in event.get('bins',[]) if b['id']==order['market_id']),order['market_id'])
        lines.append(f"{at} МСК | {event.get('day','')} {label} {order['side']} | V2 {describe(left.get(key))} | V3 {describe(right.get(key))}")
    return lines


def summary(db):
    start = json.loads(db.execute("SELECT value FROM meta WHERE key='parallel_start'").fetchone()[0])
    when = dt(start['time']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M:%S')
    lines = [f'Сравнение с {when} МСК. Одинаковый старт, свободно \u0024{start["cash"]:.2f}.']
    for label, account in [('V2',db),('V3',Shadow(db))]:
        orders = account.execute("SELECT status,filled FROM v_orders WHERE action='BUY' AND created>=?",(start['time'],)).fetchall()
        filled = sum(o['filled']>0 for o in orders)
        full = sum(o['status']=='filled' for o in orders)
        pending = sum(o['status']=='pending' for o in orders)
        pnl = v.realized(account)-start['realized']
        lines.append(f'{label} | заявок {len(orders)} | с исполнением {filled} (полных {full}) | ждут {pending} | закрытый результат \u0024{pnl:+.2f}')
    details = [json.loads(r[0]) for r in db.execute("""SELECT f.evidence FROM shadow_v_fills f
        JOIN shadow_v_orders o ON o.id=f.order_id WHERE o.action='BUY' AND o.created>=?""",(start['time'],))]
    lines.append(f"V3 | частей через противоположный исход {sum(bool(d.get('mirror')) for d in details)}, точно по лимиту {sum(bool(d.get('touch')) for d in details)}. Категории могут пересекаться.")
    lines.extend(paired_orders(db, start['time']))
    return '\n'.join(lines)
