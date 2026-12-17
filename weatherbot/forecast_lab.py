"""Replay then follow the recorded intraday forecast stream, using a separate database."""
import argparse
import json
import logging
import math
import sqlite3
import time
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from .body_codec import weather_row
from .core import MODEL, RULE, contains, dt, dump, now, stamp
from .forecast_candidate import VERSION, check_probs, forecast, horizon
from .forecast_scores import REFERENCE_HOURS, quote, report
from .intraday_model import FAMILIES, VERSION as BASELINE, member_paths


def open_source(path):
    source = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=10)
    source.row_factory = weather_row
    source.execute('PRAGMA query_only=ON')
    return source


def open_lab(path, started=None):
    lab = sqlite3.connect(path)
    lab.row_factory = sqlite3.Row
    lab.executescript('''
        CREATE TABLE IF NOT EXISTS experiment(
            id INTEGER PRIMARY KEY CHECK(id=1), baseline TEXT, candidate TEXT, started TEXT);
        CREATE TABLE IF NOT EXISTS forecasts(
            source_id TEXT PRIMARY KEY, event_id TEXT, created TEXT, recorded TEXT, phase TEXT,
            day TEXT, lead INTEGER, hour INTEGER, rules TEXT, levels TEXT, models TEXT,
            baseline TEXT, candidate TEXT, evidence TEXT);
        CREATE INDEX IF NOT EXISTS forecast_samples ON forecasts(lead,hour,day,created);
        CREATE INDEX IF NOT EXISTS forecast_created ON forecasts(created);
        CREATE TABLE IF NOT EXISTS skipped(source_id TEXT PRIMARY KEY, created TEXT, reason TEXT);
        CREATE INDEX IF NOT EXISTS skipped_created ON skipped(created);
    ''')
    with lab:
        lab.execute('INSERT OR IGNORE INTO experiment VALUES(1,?,?,?)',
                    (BASELINE, VERSION, stamp(started)))
    row = lab.execute('SELECT * FROM experiment').fetchone()
    if (row['baseline'],row['candidate']) != (BASELINE, VERSION):
        lab.close()
        raise ValueError('Для новой версии нужна отдельная база сравнения')
    return lab


def confirmed_temperatures(source):
    # Freeze the station/rule check at the time the observation became usable.
    result = {}
    for row in source.execute('''SELECT t.event_id,t.max_f,t.known_at,r.winner,r.known_at AS resolved
                                  FROM truths t JOIN results r ON t.event_id=r.event_id'''):
        known = max(row['known_at'], row['resolved'])
        version = source.execute('''SELECT parsed FROM event_versions
            WHERE event_id=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1''',
            (row['event_id'], known)).fetchone()
        if not version:
            continue
        event = json.loads(version[0])
        winner = next((b for b in event['bins'] if b['id']==row['winner']), None)
        if (not event['skip'] and event['station']=='KLGA' and event['rule_version']==RULE
                and winner and math.isfinite(row['max_f']) and contains(winner,row['max_f'])):
            result[row['event_id']] = (event['rules_hash'], event['day'], known, row['max_f'])
    return result


def history(lab, truths, day, at, lead, hour):
    days = {}
    earliest = (dt(day+'T00:00:00Z') - timedelta(days=60)).date().isoformat()
    for row in lab.execute('''SELECT event_id,day,created,rules,models FROM forecasts
            WHERE lead=? AND hour=? AND day>=? AND day<? AND created<?
            ORDER BY day,created,source_id''', (lead,hour,earliest,day,stamp(at))):
        truth = truths.get(row['event_id'])
        if not truth or row['day'] in days:
            continue
        rules, target, known, actual = truth
        if (row['rules']==rules and target==row['day']
                and dt(row['created']) < dt(known) < at):
            days[target] = dict(day=target, actual=actual, models=json.loads(row['models']))
    return list(days.values())


def nws_at(source, day, at):
    cutoff = stamp(at)
    row = source.execute('''SELECT id,issued,received,generated,max_f FROM forecasts
        WHERE day=? AND model=? AND received<=? AND issued<=? AND generated<=?
          AND received>=? AND issued>=? ORDER BY received DESC,id DESC LIMIT 1''',
        (day, MODEL, cutoff, cutoff, cutoff, stamp(at-timedelta(hours=6)),
         stamp(at-timedelta(hours=6)))).fetchone()
    if row and row['max_f'] is not None and -100 < row['max_f'] < 160:
        return dict(row)
    return None


def store_pair(source, lab, row, truths, get_paths, started, clock):
    p = json.loads(row['payload'])
    if not p.get('probabilities'):
        raise ValueError('Нет исходного прогноза')
    event = p['event']
    at = dt(row['created'])
    lead, hour = horizon(event, at)
    if (p['version']!=BASELINE or row['event_id']!=event['id'] or dt(p['asof'])!=at
            or not 0 <= (at-dt(p['model_received'])).total_seconds() <= 3600):
        raise ValueError('Не совпадает время, версия или событие')
    check_probs(p['probabilities'], event['bins'])
    models = {k:p['models'][k]['mean_high_f'] for k in FAMILIES}
    if not all(-100 < x < 160 for x in models.values()):
        raise ValueError('Недопустимый прогноз температуры')
    received, paths = get_paths(p['model_request'], event['day'])
    if received!=p['model_received']:
        raise ValueError('Не совпадает время получения ансамбля')
    if lead==0:
        receipt = source.execute("""SELECT received FROM requests WHERE id=?
            AND source='AWC_METAR' AND error IS NULL""", (p['observation_request'],)).fetchone()
        if not receipt or not 0 <= (at-dt(receipt[0])).total_seconds() <= 300:
            raise ValueError('Наблюдения станции не были доступны к моменту прогноза')
    samples = history(lab, truths, event['day'], at, lead, hour)
    nws = nws_at(source,event['day'],at) if lead else None
    candidate = forecast(event, at, paths, p.get('observation'), samples, nws)
    probs = candidate.pop('probabilities')
    candidate.update(model_request=p['model_request'],observation_request=p['observation_request'])
    # Keep prices as a separate benchmark. They do not enter either forecast.
    if at >= started and hour in REFERENCE_HOURS:
        candidate['midpoints'] = {}
        for b in event['bins']:
            try:
                mid = quote(source, row['created'], event['id'], b)
            except (TypeError, KeyError, ValueError, OverflowError):
                continue
            if mid is not None:
                candidate['midpoints'][b['id']] = mid
    recorded = clock()
    phase = 'archive' if at < started else 'live'
    if phase=='live' and (not 0 <= (recorded-at).total_seconds() <= 300 or
            source.execute('SELECT 1 FROM results WHERE event_id=?',(event['id'],)).fetchone()):
        phase = 'late'
    levels = {b['id']:[b['lo'],b['hi']] for b in event['bins']}
    lab.execute('INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (row['id'],event['id'],row['created'],stamp(recorded),phase,event['day'],lead,hour,
         event['rules_hash'],dump(levels),dump(models),dump(p['probabilities']),dump(probs),dump(candidate)))


def update(source, lab, clock=now):
    started = dt(lab.execute('SELECT started FROM experiment').fetchone()[0])
    @lru_cache(maxsize=12)
    def paths(request_id, day):
        row = source.execute("""SELECT received,body FROM requests WHERE id=?
            AND source='ENSEMBLE' AND error IS NULL""", (request_id,)).fetchone()
        if not row:
            raise ValueError('Нет архивного ансамбля')
        return row['received'],member_paths(json.loads(row['body']),day)

    last = lab.execute('''SELECT max(t) FROM (SELECT max(created) t FROM forecasts
                            UNION ALL SELECT max(created) FROM skipped)''').fetchone()[0]
    since = stamp(dt(last) - timedelta(hours=1)) if last else ''
    seen = {r[0] for r in lab.execute('''SELECT source_id FROM forecasts WHERE created>=?
            UNION ALL SELECT source_id FROM skipped WHERE created>=?''',(since,since))}
    truths = confirmed_temperatures(source)
    added = 0
    # Release the source WAL snapshot between batches, even on the first replay.
    cursor = ''
    while True:
        batch = source.execute('''SELECT id,event_id,created,payload FROM i_predictions
            WHERE created>=? AND (created,id)>(?,?) ORDER BY created,id LIMIT 128''',
            (since,since,cursor)).fetchall()
        if not batch:
            break
        with lab:
            for row in batch:
                if row['id'] in seen:
                    continue
                try:
                    store_pair(source,lab,row,truths,paths,started,clock)
                    added += 1
                except (KeyError,ValueError,TypeError,IndexError) as exc:
                    lab.execute('INSERT INTO skipped VALUES(?,?,?)',(row['id'],row['created'],str(exc)))
        since,cursor = batch[-1]['created'],batch[-1]['id']
    return added


def main():
    parser = argparse.ArgumentParser(description='Сравнение прогнозов NYC без заявок')
    parser.add_argument('mode', choices=['once','watch'])
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    args.output.mkdir(exist_ok=True,parents=True)
    destination = args.output / 'FORECAST_COMPARISON.md'
    tmp = destination.with_suffix('.md.tmp')
    db_path = args.output / 'comparison.sqlite3'
    if args.source.resolve() in (db_path.resolve(),destination.resolve(),tmp.resolve()):
        raise ValueError('Нужна отдельная папка для результатов')
    source = open_source(args.source)
    lab = open_lab(db_path)
    try:
        while True:
            added = update(source, lab)
            tmp.write_text(report(source,lab,now()),encoding='utf-8')
            tmp.replace(destination)
            if added or args.mode=='once':
                logging.info('New paired forecasts: %d',added)
            if args.mode=='once':
                break
            time.sleep(30)
    finally:
        lab.close()
        source.close()


if __name__=='__main__':
    main()
