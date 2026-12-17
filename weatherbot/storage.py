from .body_codec import weather_row
import json
import sqlite3
from pathlib import Path
from .core import dump, stamp

SCHEMA = '''
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, source TEXT, url TEXT, received TEXT,
 source_time TEXT, status INTEGER, error TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS request_source ON requests(source, received);
CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, day TEXT, received TEXT, parsed TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS event_versions(id INTEGER PRIMARY KEY, event_id TEXT, received TEXT, parsed TEXT);
CREATE INDEX IF NOT EXISTS event_version_cutoff ON event_versions(event_id,received);
CREATE TABLE IF NOT EXISTS forecasts(id INTEGER PRIMARY KEY, day TEXT, received TEXT, issued TEXT,
 generated TEXT, initialized TEXT, model TEXT, max_f REAL, request_id INTEGER);
CREATE INDEX IF NOT EXISTS forecast_cutoff ON forecasts(day, received);
CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, event_id TEXT, market_id TEXT, token TEXT,
 received TEXT, source_time TEXT, body TEXT, request_id INTEGER);
CREATE INDEX IF NOT EXISTS book_cutoff ON books(token, received);
CREATE TABLE IF NOT EXISTS results(event_id TEXT PRIMARY KEY, winner TEXT, known_at TEXT, raw_request INTEGER);
CREATE TABLE IF NOT EXISTS truths(event_id TEXT PRIMARY KEY, max_f REAL, known_at TEXT, evidence TEXT);
CREATE TABLE IF NOT EXISTS decisions(event_id TEXT PRIMARY KEY, cutoff TEXT, created TEXT, status TEXT,
 reason TEXT, forecast_id INTEGER, payload TEXT);
CREATE TABLE IF NOT EXISTS positions(event_id TEXT PRIMARY KEY, market_id TEXT, shares REAL, cost REAL,
 fee REAL, opened TEXT, book_id INTEGER, fills TEXT, settled TEXT, payout REAL);
CREATE TABLE IF NOT EXISTS ledger(key TEXT PRIMARY KEY, time TEXT, amount REAL, detail TEXT);
'''


def connect(path, initial):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = weather_row
    db.executescript(SCHEMA)
    with db:
        db.execute("INSERT OR IGNORE INTO ledger VALUES('initial',?,?,?)", (stamp(), initial, 'Стартовый виртуальный баланс'))
        db.execute("INSERT OR IGNORE INTO meta VALUES('schema','1')")
    return db


def balance(db):
    return db.execute('SELECT coalesce(sum(amount),0) FROM ledger').fetchone()[0]


def meta(db, key, value):
    with db:
        db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)', (key, value))


def settle(db, when=None):
    with db:
        db.execute('BEGIN IMMEDIATE')
        for p in db.execute('''SELECT p.*,r.winner,e.parsed,d.payload FROM positions p
                                JOIN results r ON r.event_id=p.event_id
                                JOIN events e ON e.id=p.event_id
                                JOIN decisions d ON d.event_id=p.event_id
                                WHERE p.settled IS NULL''').fetchall():
            event = json.loads(p['parsed'])
            planned = json.loads(p['payload'])['event']
            if event['skip'] or event['rules_hash'] != planned['rules_hash']:
                continue
            current = {b['id']: b for b in event['bins']}
            original = {b['id']: b for b in planned['bins']}
            market = p['market_id']
            if (market not in original or market not in current or p['winner'] not in current
                    or any(original[market][k] != current[market][k] for k in ('yes','no','lo','hi'))):
                continue
            payout = p['shares'] if p['market_id'] == p['winner'] else 0.0
            t = when or stamp()
            db.execute('INSERT OR IGNORE INTO ledger VALUES(?,?,?,?)', ('settle:'+p['event_id'], t, payout, dump({'winner': p['winner']})))
            db.execute('UPDATE positions SET settled=?,payout=? WHERE event_id=? AND settled IS NULL', (t, payout, p['event_id']))
