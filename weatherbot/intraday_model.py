"""Versioned, uncalibrated ensemble baseline. Pure functions; no orders or I/O.

Equal weights across model families, not across correlated members. Trading uses
the least favourable probability across families, smoothing widths and anchoring
variants. Widths and observation contamination are assumptions, not fitted skill.
"""
import math
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from .core import UTC, metar_temp, dt

VERSION = 'ensemble_intraday_v1'
FAMILIES = {
    'ECMWF': ('ecmwf_ifs025', 'ecmwf_ifs025_ensemble'),
    'GEFS': ('ncep_gefs025',),
    'ICON': ('icon_seamless', 'icon_seamless_eps'),
}


def day_bounds(day):
    tz=ZoneInfo('America/New_York'); d=date.fromisoformat(day)
    return (datetime.combine(d,time(),tz).astimezone(UTC),
            datetime.combine(d+timedelta(days=1),time(),tz).astimezone(UTC))


def running_observation(rows, day, at):
    start,end=day_bounds(day)
    if at<start:return None
    by_time={}
    for row in sorted(rows,key=lambda x:x.get('receiptTime','')):
        if row.get('icaoId')!='KLGA' or row.get('metarType','').upper()=='SPECI':continue
        t=datetime.fromtimestamp(row['obsTime'],UTC)
        if not start<=t<min(end,at+timedelta(microseconds=1)):continue
        receipt=row.get('receiptTime')
        if receipt and dt(receipt)>at:continue
        c=metar_temp(row.get('rawOb',''))
        if c is not None and math.isfinite(c):by_time[t]=c*1.8+32
    if not by_time:raise ValueError('Нет сегодняшних обычных METAR станции KLGA')
    latest=max(by_time)
    if (at-latest).total_seconds()>5400:raise ValueError('Наблюдения станции старше 90 минут')
    # Do not silently miss a morning maximum when the source has gaps.
    completed=int((min(at,end)-start).total_seconds()//3600)
    covered={int((t-start).total_seconds()//3600) for t in by_time}
    if not set(range(completed)).issubset(covered):raise ValueError('Неполное покрытие наблюдений с начала местного дня')
    return {'max_f':max(by_time.values()),'latest_f':by_time[latest],
            'latest_time':latest.isoformat(),'count':len(by_time)}


def member_paths(body, day):
    h=body['hourly']; times=h['time']; start,end=day_bounds(day)
    if body.get('hourly_units',{}).get('time')!='unixtime':raise ValueError('Ожидалось время Unix UTC')
    if any(not isinstance(t,(int,float)) for t in times) or len(set(times))!=len(times):raise ValueError('Некорректные времена ансамбля')
    expected=list(range(int(start.timestamp()),int(end.timestamp()),3600))
    indexes={int(t):i for i,t in enumerate(times)}
    if any(t not in indexes for t in expected):raise ValueError('Ансамбль не покрывает полный местный день')
    result={}
    for family,aliases in FAMILIES.items():
        paths=[]
        for key,values in h.items():
            if not key.startswith('temperature_2m') or not any(key.endswith(a) for a in aliases):continue
            if body.get('hourly_units',{}).get(key) not in ('°F','fahrenheit'):raise ValueError('Неверные единицы ансамбля')
            if len(values)!=len(times):raise ValueError('Несогласованные длины рядов ансамбля')
            vals=[values[indexes[t]] for t in expected]
            if any(v is None or not isinstance(v,(int,float)) or not math.isfinite(v) or not -100<v<160 for v in vals):continue
            paths.append(vals)
        if len(paths)<10:raise ValueError('Недостаточно полных участников '+family)
        result[family]=paths
    return expected,result


def distribution(highs, bins, sigma, floor=None):
    def cdf(x):
        if floor is not None and x<=floor:return 0.
        return sum(.5*(1+math.erf((x-m)/(sigma*math.sqrt(2)))) for m in highs)/len(highs)
    probs={}
    for b in bins:
        lo=-math.inf if b['lo'] is None else b['lo']-.5
        hi=math.inf if b['hi'] is None else b['hi']+.5
        # A small contamination component admits station corrections/model failure.
        probs[b['id']]=.98*max(0.,cdf(hi)-cdf(lo))+.02/len(bins)
    if abs(sum(probs.values())-1)>1e-8:raise ValueError('Диапазоны не образуют распределение')
    return probs


def predict(body, event, at, observations):
    epochs,families=member_paths(body,event['day'])
    start,end=day_bounds(event['day'])
    if at>=end:raise ValueError('Местный день закончился')
    obs=running_observation(observations,event['day'],at)
    # Include the current hour; future paths may miss a between-hour maximum.
    selected=[i for i,t in enumerate(epochs) if t>=max(int(start.timestamp()),int(at.timestamp())//3600*3600)]
    variants=[]; central=[]; summary={}
    for family,paths in families.items():
        all_highs=[]
        for anchor in (0.,1.):
            highs=[]
            for path in paths:
                delta=0.
                if obs:
                    observed_epoch=dt(obs['latest_time']).timestamp()
                    nearest=min(range(len(epochs)),key=lambda i:abs(epochs[i]-observed_epoch))
                    delta=max(-3.,min(3.,obs['latest_f']-path[nearest]))*anchor
                remaining=[path[i]+delta*math.exp(-max(0,epochs[i]-at.timestamp())/21600) for i in selected]
                high=max(remaining)
                if obs:high=max(high,obs['max_f'])
                highs.append(high)
            all_highs.append(highs)
            for sigma in (1.,2.,3.):
                p=distribution(highs,event['bins'],sigma,obs['max_f'] if obs else None)
                variants.append(p)
                if sigma==2.:central.append(p)
        summary[family]={'members':len(paths),'mean_high_f':sum(all_highs[0])/len(paths)}
    ids=[b['id'] for b in event['bins']]
    return {'version':VERSION,'probabilities':{k:sum(p[k] for p in central)/len(central) for k in ids},
            'yes_lower':{k:min(p[k] for p in variants) for k in ids},
            'no_lower':{k:min(1-p[k] for p in variants) for k in ids},
            'models':summary,'observation':obs,'calibrated':False,
            'assumptions':{'sigma_f':[1,2,3],'anchor_max_f':3,'contamination':.02,'family_weights':'equal'}}


def kelly_budget(probability, price_with_fee, equity, fraction=.10):
    if not 0<price_with_fee<1 or not 0<=probability<=1:return 0.
    return max(0.,equity*fraction*(probability-price_with_fee)/(1-price_with_fee))
