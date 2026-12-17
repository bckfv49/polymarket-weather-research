import json
import logging
import math
from datetime import datetime, date, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from .core import MODEL, UTC, now, stamp, dt, dump, parse_event, official_winner, observed_day, contains
from .network import HTTP
from .storage import meta, settle

LOG = logging.getLogger(__name__)
GAMMA = 'https://gamma-api.polymarket.com'


def slug_for(day):
    months = 'january february march april may june july august september october november december'.split()
    return f'highest-temperature-in-nyc-on-{months[day.month-1]}-{day.day}-{day.year}'


def save_event(db, cfg, raw, received, rid):
    event = parse_event(raw, cfg)
    with db:
        db.execute('INSERT OR REPLACE INTO events VALUES(?,?,?,?,?)', (event['id'],event['day'],received,dump(event),dump(raw)))
        db.execute('INSERT INTO event_versions(event_id,received,parsed) VALUES(?,?,?)', (event['id'],received,dump(event)))
        winner = None if event['skip'] else official_winner(raw)
        if winner:
            old = db.execute('SELECT winner FROM results WHERE event_id=?', (event['id'],)).fetchone()
            if old and old['winner'] != winner:
                LOG.error('Официальный исход %s изменился; требуется отдельный аудит', event['id'])
            db.execute('INSERT OR IGNORE INTO results VALUES(?,?,?,?)', (event['id'],winner,received,rid))
    return event


def collect_forecast(db, http, cfg):
    # Station metadata and NWS grid may change; refresh every day.
    cached = db.execute("SELECT value FROM meta WHERE key='station_cache'").fetchone()
    cache = json.loads(cached[0]) if cached else None
    if not cache or (now()-dt(cache['received'])).total_seconds() > 86400:
        station, received, _ = http.get('NWS_station', 'https://api.weather.gov/stations/'+cfg['station'])
        lon, lat = station['geometry']['coordinates'][:2]
        if station['properties']['stationIdentifier'] != cfg['station'] or station['properties']['timeZone'] != cfg['timezone']:
            raise ValueError('Метаданные станции не соответствуют правилам')
        point, _, _ = http.get('NWS_points', f'https://api.weather.gov/points/{lat:.4f},{lon:.4f}')
        cache = {'received':received,'lat':lat,'lon':lon,'timezone':station['properties']['timeZone'],
                 'hourly_url':point['properties']['forecastHourly'],'station':station}
        meta(db, 'station_cache', dump(cache))
    raw, received, rid = http.get('NWS_forecast', cache['hourly_url'])
    p = raw['properties']
    issued = stamp(dt(p['updateTime']))
    generated = stamp(dt(p['generatedAt']))
    if max(dt(issued),dt(generated)) > dt(received)+timedelta(minutes=1):
        raise ValueError('Время прогноза находится в будущем относительно компьютера')
    tz = ZoneInfo(cfg['timezone'])
    groups = {}
    for period in p['periods']:
        start, end = dt(period['startTime']), dt(period['endTime'])
        if end-start != timedelta(hours=1) or period.get('temperature') is None:
            continue
        value = float(period['temperature'])
        if not math.isfinite(value):
            continue
        if period['temperatureUnit'] == 'C':
            value = value*1.8+32
        elif period['temperatureUnit'] != 'F':
            continue
        day = start.astimezone(tz).date()
        groups.setdefault(day, {})[start] = value
    count = 0
    with db:
        for day, values in groups.items():
            start = datetime.combine(day, time(), tz).astimezone(UTC)
            end = datetime.combine(day+timedelta(days=1), time(), tz).astimezone(UTC)
            expected = {start+timedelta(hours=h) for h in range(int((end-start).total_seconds()/3600))}
            if set(values) != expected:
                continue  # Incomplete day must not be called a daily maximum.
            db.execute('INSERT INTO forecasts(day,received,issued,generated,initialized,model,max_f,request_id) VALUES(?,?,?,?,?,?,?,?)',
                       (day.isoformat(),received,issued,generated,None,MODEL,max(values.values()),rid))
            count += 1
    return count


def normalize_book(raw, token, depth):
    """Keep only executable levels, consistently for YES and NO."""
    if str(raw.get('asset_id')) != token:
        raise ValueError('Стакан другого токена')
    source_time = stamp(datetime.fromtimestamp(int(raw['timestamp'])/1000, UTC))
    for side in ('asks', 'bids'):
        levels = []
        for item in raw.get(side, []):
            price, size = float(item['price']), float(item['size'])
            if not 0 < price < 1 or not math.isfinite(size) or size < 0:
                raise ValueError('Некорректный уровень стакана')
            if size > 0:
                levels.append(item)
        levels.sort(key=lambda x: float(x['price']), reverse=side=='bids')
        raw[side] = levels[:depth]
    if raw['asks'] and raw['bids'] and float(raw['asks'][0]['price']) < float(raw['bids'][0]['price']):
        raise ValueError('Цена покупки выше цены продажи')
    return source_time


def collect_books(db, http, cfg, events):
    count, errors = 0, 0
    for event in events:
        if event['skip'] or event['closed']:
            continue
        for b in event['bins']:
            if not b['tradable']:
                continue
            try:
                raw, received, rid = http.get('CLOB', 'https://clob.polymarket.com/book?'+urlencode({'token_id': b['yes']}))
                source_time = normalize_book(raw,b['yes'],cfg['book_levels'])
                with db:
                    db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',
                               (event['id'],b['id'],b['yes'],received,source_time,dump(raw),rid))
                count += 1
            except (RuntimeError, ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
                errors += 1
                LOG.warning('%s: %s', b['label'], exc)
    return count, errors


def learn_truths(db, observations, received, rid, cfg):
    # Only officially resolved days, complete hourly coverage, same winning bucket.
    for row in db.execute('SELECT e.*,r.winner,r.known_at FROM events e JOIN results r ON r.event_id=e.id LEFT JOIN truths t ON t.event_id=e.id WHERE t.event_id IS NULL').fetchall():
        e = json.loads(row['parsed'])
        if e['skip'] or not e['day']:
            continue
        truth = observed_day(observations,e['day'],cfg['timezone'])
        if truth is None:
            continue
        winner = next((b for b in e['bins'] if b['id'] == row['winner']), None)
        if not winner or not contains(winner,truth['f']):
            LOG.warning('METAR и официальный исход расходятся для %s: ошибка не идёт в обучение', e['id'])
            continue
        with db:
            db.execute('INSERT OR IGNORE INTO truths VALUES(?,?,?,?)', (e['id'],truth['f'],max(received,row['known_at']),
                       dump({'request_id':rid,**truth,'assumption':'Первый сохранённый полный снимок после официального расчёта; возможны поздние исправления в пределах того же диапазона'})))


def collect(db, cfg):
    http = HTTP(db,cfg)
    errors = []
    events = {}
    today = now().astimezone(ZoneInfo(cfg['timezone'])).date()
    try:
        data, received, rid = http.get('Gamma_search', GAMMA+'/public-search?'+urlencode({'q':'highest temperature in nyc','limit_per_type':20,'events_status':'active'}))
        for raw in data.get('events', []):
            if raw.get('slug','').startswith('highest-temperature-in-nyc-on-'):
                event = save_event(db,cfg,raw,received,rid)
                events[event['id']] = event
    except (RuntimeError,ValueError,KeyError) as exc:
        errors.append(str(exc))
    # Refresh unresolved known events even when absent from search; also yesterday for debugging.
    slugs = {slug_for(today+timedelta(days=i)) for i in (-2,-1,0,1,2)}
    slugs.update(row[0] for row in db.execute("SELECT json_extract(e.parsed,'$.slug') FROM events e LEFT JOIN results r ON e.id=r.event_id WHERE r.event_id IS NULL"))
    slugs -= {e['slug'] for e in events.values()}
    for slug in sorted(slugs):
        try:
            data, received, rid = http.get('Gamma_events', GAMMA+'/events?'+urlencode({'slug':slug}))
            for raw in data:
                event = save_event(db,cfg,raw,received,rid)
                events[event['id']] = event
        except (RuntimeError,ValueError,KeyError) as exc:
            errors.append(str(exc))
    forecasts = 0
    try:
        forecasts = collect_forecast(db,http,cfg)
    except (RuntimeError,ValueError,KeyError) as exc:
        errors.append(str(exc))
    books, book_errors = collect_books(db,http,cfg,list(events.values()))
    try:
        observations, received, rid = http.get('AWC_METAR', 'https://aviationweather.gov/api/data/metar?ids=KLGA&format=json&hours=72')
        learn_truths(db,observations,received,rid,cfg)
    except (RuntimeError,ValueError,KeyError) as exc:
        errors.append(str(exc))
    settle(db)
    summary = {'time':stamp(),'events':len(events),'forecasts':forecasts,'books':books,'book_errors':book_errors,'errors':errors}
    meta(db,'last_collection',dump(summary))
    if not errors and not book_errors and forecasts and books:
        meta(db,'last_success',summary['time'])
    for error in errors:
        LOG.warning(error)
    print(f"Сбор: событий {len(events)}, дневных прогнозов {forecasts}, стаканов {books}; ошибок {len(errors)+book_errors}.")
    return summary
