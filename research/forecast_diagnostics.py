"""Reproduce the forecast audit from two read-only databases. Run from the project root."""
import argparse
from collections import Counter, defaultdict
from functools import lru_cache
import json
import sys
from pathlib import Path
from statistics import fmean

from weatherbot.core import brier, dt
from weatherbot.forecast_candidate import forecast
from weatherbot.intraday_model import member_paths
from weatherbot.forecast_lab import open_source, confirmed_temperatures, history
from weatherbot.forecast_scores import LEADS, average, daily, moscow, resolutions, scores, quote, REFERENCE_HOURS


def paired_data(source,lab,answers,truths):
    started=lab.execute('SELECT started FROM experiment').fetchone()[0]
    temps=defaultdict(dict)
    binary=defaultdict(dict)
    whole=defaultdict(dict)
    variants=defaultdict(dict)
    @lru_cache(maxsize=12)
    def paths(rid, day):
        body=source.execute('SELECT body FROM requests WHERE id=?',(rid,)).fetchone()[0]
        return member_paths(json.loads(body),day)
    seen=set()
    eligible=Counter()
    totals=Counter()
    for r in lab.execute("SELECT * FROM forecasts WHERE phase='archive' ORDER BY created,source_id"):
        if r['event_id'] not in answers:
            continue
        winner,known,rules,bounds,day=answers[r['event_id']]
        if (known>started or r['created']>=known or day!=r['day'] or rules!=r['rules']
                or bounds!=json.loads(r['levels'])):
            continue
        lead=r['lead']
        key=(lead,day)
        hour=r['hour']
        totals[lead]+=1
        raw=source.execute('SELECT payload FROM i_predictions WHERE id=?',(r['source_id'],)).fetchone()
        p=json.loads(raw['payload'])
        old,new=json.loads(r['baseline']),json.loads(r['candidate'])
        mp=p.get('market_probabilities')
        if mp and mp.keys()==old.keys() and hour not in whole[key]:
            whole[key][hour]=tuple(brier(m,winner) for m in (old,new,mp))
        if (key,hour) in seen:
            continue
        seen.add((key,hour))
        at=dt(r['created'])
        args=(p['event'],at,paths(p['model_request'],day),p.get('observation'))
        samples=history(lab,truths,day,at,lead,hour)
        info=json.loads(r['evidence'])
        if [s['day'] for s in samples]!=info['training_days']:
            raise ValueError(f'Изменился состав данных для {r["source_id"]}')
        plain=forecast(*args,[])['probabilities']
        adjusted=forecast(*args,samples)['probabilities']
        full=forecast(*args,samples,info['nws'])['probabilities'] if info['nws'] else adjusted
        if max(abs(full[k]-new[k]) for k in full)>1e-9:
            raise ValueError(f'Изменился прогноз {r["source_id"]}')
        variants[key][hour]=tuple(brier(q,winner) for q in (old,plain,adjusted,full))
        truth=truths.get(r['event_id'])
        if truth and truth[0]==rules and truth[1]==day and truth[2]<=started:
            m=json.loads(r['models'])
            errors=[x-truth[3] for x in (fmean(m.values()),m['ECMWF'],m['GEFS'],m['ICON'])]
            temps[key][hour]=(errors[0],*map(abs,errors))
        if hour not in REFERENCE_HOURS:
            continue
        items=[]
        for b in p['event']['bins']:
            eligible[lead]+=1
            q=quote(source,r['created'],r['event_id'],b)
            if q is None:
                continue
            k=b['id']
            items.append(tuple((v-int(k==winner))**2 for v in (old[k],new[k],q)))
        if items:
            binary[key][hour]=average(items)+(len(items),)
    return totals,temps,whole,binary,eligible,variants


def detail(source,lab):
    started=lab.execute('SELECT started FROM experiment').fetchone()[0]
    answers=resolutions(source)
    group,_=scores(lab,answers,'archive')
    totals,temps,whole,binary,eligible,variants=paired_data(source,lab,answers,confirmed_temperatures(source))
    lines=['# Где ошибались прогнозы для аэропорта Ла-Гуардия',
           '',f'Архив зафиксирован {moscow(started)} МСК. В оценку вошло {sum(totals.values())} пар прогнозов с уже известным исходом. Повторные прогнозы одного дня зависимы.',
           '', '## Вероятность правильного диапазона',
           '', 'В каждой строке сначала считается средняя ошибка за день. Каждая дата получает один голос. Внутри часа взят первый прогноз. Чем меньше Brier, тем точнее распределение вероятностей. Попадание означает правильный выбор самого вероятного диапазона.',
           '', '| Срок | Дней | Brier раньше | Brier теперь | Попадания раньше | Попадания теперь | Дней с улучшением |',
           '|---|---:|---:|---:|---:|---:|---:|']
    for lead,title in enumerate(LEADS):
        days=daily(group,lead)
        if days:
            s=average(days.values())
            wins=sum(r[4]<r[0] for r in days.values())
            lines.append(f'| {title} | {len(days)} | {s[0]:.4f} | {s[4]:.4f} | {s[2]:.1%} | {s[6]:.1%} | {wins} |')
    lines+=['','## В какое время менялась точность в день события','',
            '| Время Нью-Йорка | Дней | Brier раньше → теперь | Попадания раньше → теперь | Средняя вероятность первого выбора раньше → теперь |',
            '|---|---:|---:|---:|---:|']
    for start,end in ((0,8),(9,14),(15,23),(12,12),(18,18)):
        entries=[average([v for h,v in hours.items() if start<=h<=end])
                 for (lead,_),hours in group.items() if lead==0 and any(start<=h<=end for h in hours)]
        if entries:
            s=average(entries)
            lines.append(f'| {start:02}:00–{end:02}:59 | {len(entries)} | {s[0]:.4f} → {s[4]:.4f} | {s[2]:.1%} → {s[6]:.1%} | {s[3]:.1%} → {s[7]:.1%} |')
    lines+=['','Последние две строки показывают отдельные часы из интервалов выше. Вечерние прогнозы уже знают большую часть наблюдений дня.',
            '', '## Ошибки температуры до поправки',
            '', 'Только даты с полными наблюдениями KLGA, которые совпали с исходом Polymarket. Сравниваются средние максимумы участников каждой модели с измеренным максимумом. Отрицательное смещение означает занижение. В остальных столбцах показана средняя абсолютная ошибка в °F.',
            '', '| Срок | Дней | Смещение ансамбля | Ошибка ансамбля | ECMWF | GEFS | ICON |',
            '|---|---:|---:|---:|---:|---:|---:|']
    for lead,title in enumerate(LEADS):
        by_day=daily(temps,lead)
        if by_day:
            lines.append(f'| {title} | {len(by_day)} | '+' | '.join(f'{x:.2f}' for x in average(by_day.values()))+' |')
    lines+=['','## Какой вклад дали изменения','',
            'Для одних и тех же часов расчёт повторён по шагам. Сначала изменены расчёт оставшегося максимума и разброс вероятностей. Затем добавлены температурные поправки и веса семейств по прошлым ошибкам. На последнем шаге доступный свежий NWS получает четверть веса на будущие даты. Меньше Brier — лучше.',
            '', '| Срок | Исходная | Новый расчёт без обучения | С поправкой и весами | С учётом NWS |',
            '|---|---:|---:|---:|---:|']
    for lead,title in enumerate(LEADS):
        rows=daily(variants,lead)
        if rows:
            lines.append(f'| {title} | '+' | '.join(f'{x:.4f}' for x in average(rows.values()))+' |')
    lines+=['','## Проверка против рынка','',
            'Для полного события используются сохранённые в момент прогноза нормированные середины цен покупки и продажи всех контрактов. Учитывается первая полная пара в каждом часу. Поэтому состав выборки отличается от таблицы выше.',
            '', '| Срок | Дней | Brier старой | Brier новой | Brier рынка |',
            '|---|---:|---:|---:|---:|']
    for lead,title in enumerate(LEADS):
        rows=daily({k:v for k,v in whole.items() if v},lead)
        values=' | '.join(f'{s:.4f}' for s in average(rows.values())) if rows else '— | — | —'
        lines.append(f'| {title} | {len(rows)} | {values} |')
    lines+=['','### Отдельные контракты с ценами обеих сторон','',
            'В 09, 12 и 15 часов Нью-Йорка проверяется первый прогноз каждого часа. Для каждого диапазона берётся последний доступный до прогноза стакан YES не старше трёх минут. При отсутствии любой стороны контракт исключается для всех трёх оценок.',
            '', 'Здесь Brier — квадрат ошибки для одного ответа YES. Сначала усредняются диапазоны одного часа, затем часы дня, затем дни. Числа нельзя напрямую сравнивать с ошибкой всего события. Середина цен даёт ориентир, но не гарантирует исполнение.',
            '', '| Срок | Дней | Подходящих цен из проверенных | Brier старой | Brier новой | Brier рынка |',
            '|---|---:|---:|---:|---:|---:|']
    for lead,title in enumerate(LEADS):
        rows=daily(binary,lead)
        if rows:
            n=sum(s[-1] for (k,_),g in binary.items() if k==lead for s in g.values())
            lines.append(f'| {title} | {len(rows)} | {n} из {eligible[lead]} | '+' | '.join(f'{s:.5f}' for s in average(rows.values())[:3])+' |')
    lines+=['','## Насколько результат зависит от отдельных дат','',
            'Для каждого горизонта по очереди исключается одна дата. Положительная разница означает меньшую ошибку новой версии. Это проверка чувствительности, не доверительный интервал.']
    for lead,title in enumerate(LEADS):
        differences={d:m[0]-m[4] for d,m in daily(group,lead).items()}
        if len(differences)>1:
            drops=[(sum(differences.values())-x)/(len(differences)-1) for x in differences.values()]
            worst=min(differences,key=differences.get)
            lines.append(f'- {title} — разница Brier от {min(drops):+.4f} до {max(drops):+.4f}. Самая слабая дата относительно старой версии {worst} ({differences[worst]:+.4f}).')
    lines+=['','Правила новой версии выбраны после изучения этого архива. При воспроизведении для каждого прогноза использованы только данные, известные на тот момент. Независимую проверку дают последующие прогнозы на новых датах.']
    return '\n'.join(lines)+'\n'


if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser()
    parser.add_argument('source')
    parser.add_argument('comparison')
    args=parser.parse_args()
    print(detail(open_source(Path(args.source)),open_source(Path(args.comparison))),end='')
