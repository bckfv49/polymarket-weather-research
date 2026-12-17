"""Paired scoring: one prediction per local hour and equal weight per settlement day."""
import json
import math
from collections import defaultdict
from statistics import fmean
from zoneinfo import ZoneInfo

from .core import brier, current_book, dt, log_loss, official_winner, stamp

MSK = ZoneInfo('Europe/Moscow')
LEADS = ('В день события','За день','За два дня')


REFERENCE_HOURS = (9,12,15)


def quote(source, at, event, contract):
    row=source.execute('''SELECT event_id,market_id,received,source_time,body FROM books
          WHERE token=? AND received<=? ORDER BY received DESC,id DESC LIMIT 1''',
          (contract['yes'],at)).fetchone()
    if (not row or not contract['tradable'] or row['event_id']!=event
            or row['market_id']!=contract['id']
            or not current_book(row['source_time'],row['received'],dt(at),180)):
        return None
    data=json.loads(row['body'])
    if str(data.get('asset_id'))!=contract['yes']:
        return None
    levels={}
    for side in ('bids','asks'):
        values=[(float(x['price']),float(x['size'])) for x in data.get(side,[])]
        if any(not 0<p<1 or not math.isfinite(q) or q<0 for p,q in values):
            return None
        levels[side]=[p for p,q in values if q>0]
        if not levels[side]:
            return None
    bid,ask=max(levels['bids']),min(levels['asks'])
    return (bid+ask)/2 if bid<=ask else None


def moscow(value):
    return dt(value).astimezone(MSK).strftime('%d.%m.%Y %H:%M:%S')


def resolutions(source):
    answers = {}
    for r in source.execute('''SELECT e.id,e.parsed,e.raw,r.winner,r.known_at
                               FROM events e JOIN results r ON e.id=r.event_id'''):
        e=json.loads(r['parsed'])
        if e['skip'] or official_winner(json.loads(r['raw'])) != r['winner']:
            continue
        levels = {b['id']:[b['lo'],b['hi']] for b in e['bins']}
        if r['winner'] in levels:
            answers[r['id']] = (r['winner'],r['known_at'],e['rules_hash'],levels,e['day'])
    return answers


def metric(probs, winner):
    top = max(probs, key=probs.get)
    return (brier(probs,winner), log_loss(probs,winner), float(top==winner), probs[top])


def average(rows):
    return tuple(map(fmean,zip(*rows)))


def scores(lab, answers, phase, benchmark=None):
    started = lab.execute('SELECT started FROM experiment').fetchone()[0]
    grouped = defaultdict(dict)
    rejected = set()
    for r in lab.execute('''SELECT * FROM forecasts WHERE phase=? ORDER BY created,source_id''',(phase,)):
        if r['event_id'] not in answers:
            continue
        winner,known,rules,levels,day = answers[r['event_id']]
        # Freeze the retrospective sample at launch. Never move a pre-launch
        # prediction into the forward sample just because it settles later.
        if phase=='archive' and known>started:
            continue
        if (r['rules']!=rules or json.loads(r['levels'])!=levels or day!=r['day']
                or r['created']>=known or (phase=='live' and r['recorded']>=known)):
            rejected.add(r['event_id'])
            continue
        hours=grouped[r['lead'],day]
        if r['hour'] in hours:
            continue
        old,new=json.loads(r['baseline']),json.loads(r['candidate'])
        hours[r['hour']] = metric(old,winner)+metric(new,winner)
        if benchmark is not None and r['hour'] in REFERENCE_HOURS:
            mids=json.loads(r['evidence']).get('midpoints',{})
            errors=[tuple((v-int(k==winner))**2 for v in (old[k],new[k],q))
                    for k,q in mids.items() if k in levels]
            if errors:
                benchmark[r['lead'],day][r['hour']]=average(errors)+(len(errors),)
    return grouped, rejected


def daily(grouped, lead):
    return {day:average(hours.values()) for (k,day),hours in sorted(grouped.items()) if k==lead}


def comparison(grouped):
    for lead,title in enumerate(LEADS):
        days = daily(grouped,lead)
        if not days:
            yield title+' — пока нет общих рассчитанных дней.'
            continue
        s = average(days.values())
        wins = sum(m[4]<m[0] for m in days.values())
        yield (f'{title} — дней {len(days)}, Brier {s[0]:.4f} → {s[4]:.4f}, '
               f'лог. ошибка {s[1]:.4f} → {s[5]:.4f}, попадания {s[2]:.1%} → {s[6]:.1%}. '
               f'Новая точнее по Brier в {wins} из {len(days)}.')


def best(probs, bounds):
    k = max(probs,key=probs.get)
    lo,hi = bounds[k]
    if lo is None:
        name = f'≤{hi}'
    elif hi is None:
        name = f'≥{lo}'
    else:
        name = str(lo) if lo==hi else f'{lo}–{hi}'
    return f'{name} °F ({probs[k]:.1%})'


def report(source, lab, at):
    exp=lab.execute('SELECT * FROM experiment').fetchone()
    answers=resolutions(source)
    benchmark=defaultdict(dict)
    live,bad_live=scores(lab,answers,'live',benchmark)
    replay,bad_archive=scores(lab,answers,'archive')
    counts=dict(lab.execute('SELECT phase,count(*) FROM forecasts GROUP BY phase'))
    first = lab.execute('SELECT min(created) FROM forecasts').fetchone()[0]
    latest = lab.execute('SELECT max(created) FROM forecasts').fetchone()[0]
    days = len({d for _,d in live})
    skipped=lab.execute('SELECT count(*) FROM skipped WHERE created>=?',(exp['started'],)).fetchone()[0]
    start=moscow(exp['started'])
    lines=['# Сравнение точности прогнозов KLGA',
           f'Обновлено {moscow(stamp(at))} МСК.',
           f'Запуск {start} МСК. Модели {exp["baseline"]} и {exp["candidate"]}.',
           'Прогнозы без заявок. Слева прежняя модель V2 и V3, справа новая. Меньше Brier и логарифмическая ошибка — лучше.',
           '', '## Наблюдение после запуска',
           f'После запуска пар прогнозов {counts.get("live",0)}, рассчитанных дат {days}. '
           f'Опоздали {counts.get("late",0)}, пропущено {skipped}.',
           *comparison(live)]
    if latest:
        lines += ['', '## Последние пары',f'Последний исходный прогноз {moscow(latest)} МСК.']
        for r in lab.execute('SELECT * FROM forecasts WHERE created=? ORDER BY day',(latest,)):
            bounds=json.loads(r['levels'])
            old=best(json.loads(r['baseline']),bounds)
            new=best(json.loads(r['candidate']),bounds)
            info=json.loads(r['evidence'])
            phase={'live':'после запуска','archive':'до запуска','late':'опоздание'}[r['phase']]
            lines.append(f'{r["day"]} по Нью-Йорку, {phase} — {old} → {new}. '
                         f'Дней для поправки {len(info["training_days"])}.')
    lines += ['', '## Новые прогнозы против цен отдельных контрактов',
              'В 09, 12 и 15 часов Нью-Йорка берём только диапазоны со свежими ценами покупки и продажи. '
              'Здесь Brier измеряет ошибку одного ответа YES, поэтому его нельзя сравнивать с Brier за всё событие.']
    if not benchmark:
        lines.append('Ещё нет рассчитанных пар с подходящими ценами.')
    for lead,title in enumerate(LEADS):
        pairs=daily(benchmark,lead)
        if pairs:
            old,new,market,_=average(pairs.values())
            n=sum(s[-1] for (k,_),g in benchmark.items() if k==lead for s in g.values())
            lines.append(f'{title} — оценок {n} за {len(pairs)} дн. '
                         f'Brier прежней модели {old:.5f}, новой {new:.5f}, рынка {market:.5f}.')
    lines += ['', '## Архив до запуска',
              'Эти данные использовались при разработке. Отдельная проверка идёт на новых днях.',
              *comparison(replay)]
    if first:
        lines.append(f'Начало архива {moscow(first)} МСК. Архивных пар {counts.get("archive",0)}. '
                     'Результаты, неизвестные при запуске, в архивную оценку не входят.')
    for title,group in [('После запуска',live),('Архив',replay)]:
        if not group:
            continue
        lines+=['', '## '+title+' по дням','Дата в Нью-Йорке | Когда сделан прогноз | Общих часов | Brier раньше | Brier теперь',
                '---|---|---:|---:|---:']
        for lead in range(3):
            for day,s in daily(group,lead).items():
                lines.append(f'{day} | {LEADS[lead]} | {len(group[lead,day])} | {s[0]:.4f} | {s[4]:.4f}')
    lines += ['', '## Как читать результаты',
              'Один и тот же момент прогноза и одни и те же контракты. Для каждого часа Нью-Йорка берётся первая подходящая пара, затем часы усредняются за день. Каждая дата имеет равный вес внутри своего горизонта.',
              'Попадание означает, что самым вероятным был выигравший диапазон. Brier учитывает вероятности всех диапазонов. Логарифмическая ошибка сильнее штрафует за уверенные промахи.',
              'Исход проверяется по официальному расчёту Polymarket. Для обучения нужны также полные наблюдения KLGA. Данные разных горизонтов за один день зависимы.',
              'Прогноз с задержкой более пяти минут или после публикации результата не участвует в новом сравнении.',
              f'Исключено из-за несовпадения контракта или времени событий {len(bad_archive|bad_live)}.']
    for r in lab.execute('SELECT reason,count(*) AS n FROM skipped GROUP BY reason ORDER BY n DESC LIMIT 8'):
        lines.append(f'Пропуски за всё время — {r["reason"]} ({r["n"]}).')
    return '\n'.join(lines)+'\n'
