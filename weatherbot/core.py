import hashlib
import json
import math
import re
from datetime import datetime, date, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

UTC = timezone.utc
MODEL = "nws_hourly_max_v1"
RULE = "KLGA_routine_METAR_T_F_half_up_v1"


def now():
    return datetime.now(UTC)


def stamp(dt=None):
    return (dt or now()).astimezone(UTC).isoformat(timespec="microseconds")


def dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def current_book(source, received, at, max_age):
    """Include network and processing latency in one freshness limit."""
    return at - timedelta(seconds=max_age) <= dt(source) <= dt(received) <= at


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def array(value):
    return json.loads(value) if isinstance(value, str) else value


def rounded_f(value):
    # Половины к +бесконечности, в том числе -8.5 -> -8 (не round()).
    return int((Decimal(str(value)) + Decimal("0.5")).to_integral_value(rounding=ROUND_FLOOR))


def bounds(label):
    s = label.strip().replace("−", "-").replace("–", "-")
    interval = re.fullmatch(r"(-?\d+)\s*(?:°?F)?\s*(?:-|to)\s*(-?\d+)\s*°?F", s)
    if interval:
        lo, hi = map(int, interval.groups())
        if lo > hi:
            raise ValueError('Перевёрнутый диапазон')
        return lo, hi
    single = re.fullmatch(r"(-?\d+)\s*°?F(?:\s+or\s+(below|higher))?", s)
    if not single:
        raise ValueError("Неизвестный температурный диапазон: " + label)
    value = int(single[1])
    return (None if single[2] == 'below' else value,
            None if single[2] == 'higher' else value)


def contains(b, f):
    n = rounded_f(f)
    return (b['lo'] is None or n >= b['lo']) and (b['hi'] is None or n <= b['hi'])


def validate_bins(bins):
    if len(bins) < 2 or bins[0]['lo'] is not None or bins[-1]['hi'] is not None:
        raise ValueError("Нет полного набора диапазонов с двумя хвостами")
    for i, b in enumerate(bins):
        if b['lo'] is not None and b['hi'] is not None and b['lo'] > b['hi']:
            raise ValueError("Перевёрнутый диапазон")
        if i and (bins[i-1]['hi'] is None or b['lo'] != bins[i-1]['hi'] + 1):
            raise ValueError("Разрыв или пересечение диапазонов")


def parse_event(raw, cfg):
    desc = raw.get('description') or ''
    result = {'id': str(raw['id']), 'slug': raw['slug'], 'title': raw.get('title'),
              'url': 'https://polymarket.com/event/' + raw['slug'], 'rules': desc,
              'rules_hash': hashlib.sha256(desc.encode()).hexdigest(),
              'closed': bool(raw.get('closed')), 'skip': None, 'bins': [], 'day': None}
    try:
        if not raw['slug'].startswith('highest-temperature-in-nyc-on-'):
            raise ValueError('Не серия NYC')
        match = re.search(r"on (\d{1,2}) ([A-Z][a-z]{2}) '(\d{2})", desc)
        if not match:
            raise ValueError('В правилах не найдена локальная дата')
        months = dict(zip('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split(), range(1,13)))
        result['day'] = date(2000+int(match[3]), months[match[2]], int(match[1])).isoformat()
        required = ['LaGuardia Airport (KLGA)', 'routine', 'SPECI', 'exactly eight digits',
                    'whole degrees Fahrenheit', 'exactly half rounded up', "station's local time",
                    'aviationweather.gov/api/data/metar']
        if any(s not in desc for s in required):
            raise ValueError('Правила не соответствуют поддержанному протоколу METAR; требуется проверка')
        if cfg['station'] != 'KLGA' or cfg['timezone'] != 'America/New_York' or cfg['city'] != 'NYC':
            raise ValueError('Первая версия поддерживает только NYC/KLGA/America/New_York')
        result.update(station='KLGA', timezone='America/New_York', unit='F', rule_version=RULE,
                      station_evidence='LaGuardia Airport (KLGA) — полный текст правил события',
                      rounding='floor(F + 0.5)', fallback='Weather Underground; затем нижний диапазон по правилам')
        tokens_seen = set()
        market_ids = set()
        for m in raw['markets']:
            if m.get('description') != desc:
                raise ValueError('Правила контрактов отличаются от правил события')
            outcomes = array(m['outcomes'])
            tokens = array(m.get('positionIds') or m.get('clobTokenIds'))
            if not isinstance(outcomes, list) or sorted(outcomes) != ['No', 'Yes']:
                raise ValueError('Ожидалась пара исходов Yes/No')
            if not isinstance(tokens, list) or len(tokens) != 2 or not all(tokens):
                raise ValueError('Нет двух идентификаторов исходов')
            token_ids = set(map(str, tokens))
            if len(token_ids) != 2 or tokens_seen & token_ids or str(m['id']) in market_ids:
                raise ValueError('Повтор идентификатора рынка или исхода')
            tokens_seen.update(token_ids)
            market_ids.add(str(m['id']))
            yi, ni = outcomes.index('Yes'), outcomes.index('No')
            lo, hi = bounds(m['groupItemTitle'])
            fees = m.get('feeSchedule') if m.get('feesEnabled') else None
            if m.get('feesEnabled') is False:
                fees = {'rate': 0, 'exponent': 1, 'takerOnly': True}
            if not fees or fees.get('exponent') != 1 or not 0 <= float(fees['rate']) <= 1:
                raise ValueError('Неизвестная комиссия рынка')
            source = m.get('resolutionSource', '')
            if (not isinstance(source, str) or not source.startswith('https://aviationweather.gov/api/data/metar?')
                    or parse_qs(urlsplit(source).query).get('ids') != ['KLGA']):
                raise ValueError('Неизвестный источник расчёта')
            minimum = float(m.get('orderMinSize', 5))
            tick = float(m.get('orderPriceMinTickSize', .001))
            if not math.isfinite(minimum) or minimum <= 0 or not 0 < tick < 1:
                raise ValueError('Некорректный размер заявки или шаг цены')
            result['resolution_source'] = source
            result['bins'].append({'id': str(m['id']), 'label': m['groupItemTitle'], 'lo': lo, 'hi': hi,
                                   'yes': str(tokens[yi]), 'no': str(tokens[ni]), 'fee': fees,
                                   'min_size': minimum, 'tick': tick,
                                   'tradable': bool(m.get('acceptingOrders')) and not m.get('closed', False)})
        result['bins'].sort(key=lambda b: -math.inf if b['lo'] is None else b['lo'])
        validate_bins(result['bins'])
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        result['skip'] = str(exc)
    return result


def matches_holding(event, holding, winner, bounds_at_entry=None):
    """A missing/replaced market is not a losing YES or a winning NO."""
    bins = {b['id']: b for b in event['bins']}
    b = bins.get(holding['market_id'])
    if not b or winner not in bins or holding['side'] not in ('YES', 'NO'):
        return False
    return (b[holding['side'].lower()] == holding['token']
            and (bounds_at_entry is None or bounds_at_entry == [b['lo'], b['hi']]))


def official_winner(raw):
    winners = []
    seen = set()
    for m in raw.get('markets') or []:
        if not isinstance(m, dict) or not m.get('id') or str(m['id']) in seen:
            return None
        seen.add(str(m['id']))
        if not m.get('closed') or (m.get('resolutionStatus') != 'resolved' and m.get('umaResolutionStatus') != 'resolved'):
            return None
        try:
            prices = [Decimal(str(x)) for x in array(m.get('outcomePrices'))]
            outcomes = array(m.get('outcomes'))
        except (InvalidOperation, ValueError, TypeError):
            return None
        if outcomes not in (['Yes', 'No'], ['No', 'Yes']):
            return None
        if len(prices) != 2 or not all(p.is_finite() for p in prices) or sorted(prices) != [0, 1]:
            return None
        if prices[outcomes.index('Yes')] == 1:
            winners.append(str(m['id']))
    return winners[0] if len(winners) == 1 else None


def cutoff(day, cfg):
    d = date.fromisoformat(day) - timedelta(days=1)
    return datetime.combine(d, time.fromisoformat(cfg['decision_local_time']), ZoneInfo(cfg['timezone'])).astimezone(UTC)


def probabilities(forecast, errors, bins):
    if not errors:
        raise ValueError('Нет независимых дней ошибок')
    result = {b['id']: sum(contains(b, forecast + e) for e in errors)/len(errors) for b in bins}
    if abs(sum(result.values())-1) > 1e-10:
        raise ValueError('Вероятности не образуют полное распределение')
    return result


def fee_per_share(price, schedule):
    return float(schedule['rate']) * price * (1-price)


def fill(asks, budget, limit, schedule):
    """Cash fee, no rebates. Visible asks only, no invented liquidity."""
    levels, spent, fees, shares = [], 0.0, 0.0, 0.0
    for level in sorted(asks, key=lambda a: float(a['price'])):
        p, available = float(level['price']), float(level['size'])
        if not 0 < p < 1 or available <= 0 or p > limit + 1e-12:
            continue
        f = fee_per_share(p, schedule)
        q = math.floor(min(available, max(0, budget-spent)/(p+f))*1e6)/1e6
        if q <= 0:
            continue
        levels.append({'price': p, 'shares': q, 'fee': q*f})
        shares += q
        fees += q*f
        spent += q*(p+f)
    return {'levels': levels, 'shares': shares, 'cost': spent, 'fee': fees}


def metar_temp(raw):
    if raw.strip().startswith('SPECI'):
        return None
    m = re.search(r'\bT([01])(\d{3})[01]\d{3}\b', raw)
    if m:
        return (-1 if m[1] == '1' else 1)*int(m[2])/10
    body = raw.split(' RMK ', 1)[0]
    m = re.search(r'(?<!\S)(M?\d{2})/(?:M?\d{2}|//)?(?=\s|=|$)', body)
    return float(m[1].replace('M', '-')) if m else None


def observed_day(rows, day, tzname):
    tz = ZoneInfo(tzname)
    day_obj = date.fromisoformat(day)
    start = datetime.combine(day_obj, time(), tz).astimezone(UTC)
    end = datetime.combine(day_obj+timedelta(days=1), time(), tz).astimezone(UTC)
    # Keep final correction returned by source for each observation timestamp.
    by_time = {}
    next_day = False
    for row in sorted(rows, key=lambda r: r.get('receiptTime', '')):
        if row.get('icaoId') != 'KLGA':
            continue
        t = datetime.fromtimestamp(row['obsTime'], UTC)
        c = metar_temp(row.get('rawOb', ''))
        if c is None:
            continue
        if end <= t < end+timedelta(days=1):
            next_day = True
        if start <= t < end:
            by_time[t] = c
    expected = int((end-start).total_seconds()/3600)
    hours = {int((t-start).total_seconds()//3600) for t in by_time}
    if not next_day or len(hours) != expected:
        return None
    return {'f': max(by_time.values())*1.8+32, 'hours': len(hours), 'observations': len(by_time)}


def brier(probs, winner):
    return sum((p - (key == winner))**2 for key, p in probs.items())


def log_loss(probs, winner):
    """Natural-log categorical loss, without hiding zero-probability failures."""
    p = probs[winner]
    return -math.log(p) if p > 0 else math.inf
