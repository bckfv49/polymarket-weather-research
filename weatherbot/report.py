import json
import math
from collections import Counter
from pathlib import Path
from .core import now, stamp, dt, cutoff, brier, log_loss
from .storage import balance
from .strategy import COMPARISON_HOURS


def freshness_comparison(db, decisions):
    latest = None
    evaluated = {}
    for decision in decisions:
        payload = json.loads(decision['payload'])
        comparison = payload.get('freshness_comparison')
        if not comparison:
            continue
        latest = comparison
        day = payload['event']['day']
        if day in evaluated:
            continue
        result = db.execute('SELECT winner, known_at FROM results WHERE event_id=?',
                            (decision['event_id'],)).fetchone()
        if not result or dt(result['known_at']) <= dt(decision['created']):
            continue
        forecasts = [comparison[str(hours)]['probabilities'] for hours in COMPARISON_HOURS]
        if all(p is not None and result['winner'] in p for p in forecasts):
            evaluated[day] = [brier(p, result['winner']) for p in forecasts]
    metrics = ' | '.join(
        f'{hours} ч — {sum(scores[i] for scores in evaluated.values()) / len(evaluated):.4f}'
        if evaluated else f'{hours} ч — нет оценки'
        for i, hours in enumerate(COMPARISON_HOURS))
    lines = [f'Сравнение 3 и 6 часов: общих завершённых дней {len(evaluated)}. Brier: {metrics}.']
    if latest:
        counts = ' | '.join(f"{hours} ч — {len(latest[str(hours)]['days'])}" for hours in COMPARISON_HOURS)
        lines.append(f'История в последнем параллельном прогнозе: {counts}.')
    else:
        lines.append('История в последнем параллельном прогнозе: ожидается первое решение.')
    lines.append('Меньший Brier лучше. Сравнение начинается с новых прогнозов и учитывает день только при наличии обеих оценок и официального итога. Для сравнения достаточно одного дня истории, торговые пороги 14 и 30 дней действуют отдельно.')
    return lines


def status(db,cfg):
    last = db.execute("SELECT value FROM meta WHERE key='last_success'").fetchone()
    lines = ['Свежесть источников (UTC)', 'Последний полностью успешный сбор: '+(last[0] if last else 'ещё не было')]
    for row in db.execute('SELECT source,max(received) AS latest FROM requests GROUP BY source ORDER BY source'):
        good = db.execute('SELECT received FROM requests WHERE source=? AND error IS NULL ORDER BY received DESC,id DESC LIMIT 1',(row['source'],)).fetchone()
        latest = db.execute('SELECT error FROM requests WHERE source=? ORDER BY received DESC,id DESC LIMIT 1',(row['source'],)).fetchone()
        age = f"{(now()-dt(good[0])).total_seconds()/60:.1f} мин" if good else 'нет успешного ответа'
        lines.append(f"{row['source']}: {good[0] if good else '—'}; возраст {age}; последняя ошибка: {latest[0] or 'нет'}")
    f = db.execute('SELECT * FROM forecasts ORDER BY id DESC LIMIT 1').fetchone()
    if f:
        lines.append(f"NWS: обновлён {f['issued']}; сгенерирован {f['generated']}; получен {f['received']}; инициализация модели: не предоставляется NWS.")
    return '\n'.join(lines)


def build_report(db,cfg):
    initial = db.execute("SELECT amount FROM ledger WHERE key='initial'").fetchone()[0]
    deposits = db.execute("SELECT coalesce(sum(amount),0) FROM ledger WHERE key LIKE 'deposit:%'").fetchone()[0]
    positions = db.execute('SELECT * FROM positions').fetchall()
    opened = [p for p in positions if not p['settled']]
    done = [p for p in positions if p['settled']]
    decisions = db.execute('SELECT * FROM decisions ORDER BY cutoff').fetchall()
    reasons = Counter(d['reason'] for d in decisions if d['status']=='skip')
    scores, base, market = [], [], []
    comparison_model = []
    logs, base_logs, market_logs, paired_logs = [], [], [], []
    days = set()
    for d in decisions:
        payload = json.loads(d['payload'])
        result = db.execute('SELECT * FROM results WHERE event_id=?',(d['event_id'],)).fetchone()
        if not result or not payload.get('probabilities'):
            continue
        day = payload['event']['day']
        if day in days:
            continue
        days.add(day)
        score = brier(payload['probabilities'],result['winner'])
        scores.append(score)
        base.append(brier(payload['baseline'],result['winner']))
        loss = log_loss(payload['probabilities'],result['winner'])
        logs.append(loss)
        base_logs.append(log_loss(payload['baseline'],result['winner']))
        if payload.get('market_probabilities'):
            market.append(brier(payload['market_probabilities'],result['winner']))
            comparison_model.append(score)
            market_logs.append(log_loss(payload['market_probabilities'],result['winner']))
            paired_logs.append(loss)
    def mean(values):
        if not values:
            return 'нет данных'
        if any(math.isinf(v) for v in values):
            return '∞'
        return f'{sum(values)/len(values):.5f}'
    rows = db.execute('SELECT * FROM events ORDER BY day DESC').fetchall()
    last_sample = next((len(json.loads(d['payload']).get('samples',[])) for d in reversed(decisions) if d['forecast_id']),0)
    verified_pairs = db.execute('''
        SELECT count(DISTINCT e.day)
        FROM truths t JOIN events e ON e.id=t.event_id
        JOIN decisions d ON d.event_id=e.id JOIN forecasts f ON f.id=d.forecast_id
        WHERE t.known_at<=? AND f.day=e.day
          AND f.received<=d.cutoff AND f.issued<=d.cutoff AND f.generated<=d.cutoff
    ''', (stamp(),)).fetchone()[0]
    lines = ['# Отчёт исследовательского бота NYC',f'Создан: {stamp()} (UTC). Только симуляция.',
             f"Порог истории: {cfg['min_training_days']} подходящих дней; лимит на событие с комиссией: ${cfg['event_budget']:.2f}.",
             f"База: {Path(cfg['database']).resolve()}", '', '## 1. Качество вероятностей',
             f'Завершённых уникальных дней с прогнозом вероятностей: {len(days)}.',
             'Один день учитывается один раз. Соседние дни могут быть зависимы; число дней не доказывает статистическую значимость.',
             f"Последняя использованная выборка ошибок: {last_sample}/{cfg['min_training_days']} дней.",
             f"Подтверждённых дней с заранее записанным прогнозом: {verified_pairs}.",
             f"Последняя выборка включает только итоги, известные к моменту решения, и прогнозы с разницей возраста выпуска до {cfg['horizon_tolerance_hours']:g} ч.",
             *freshness_comparison(db, decisions),
             f"Сохранённых проверенных дневных максимумов METAR: {db.execute('SELECT count(*) FROM truths').fetchone()[0]} (это ещё не пары прогноз–ошибка).",
             f'Brier модели: {mean(scores)}; исторической частоты: {mean(base)}.',
             'Brier — сумма квадратов ошибок вероятностей всех диапазонов одного дня. 0 — идеально; меньше лучше; диапазон 0–2.',
             'Историческая частота: прежние фактические температуры из той же доступной выборки распределены по диапазонам оцениваемого дня.',
             f'Сравнение с рынком на общих {len(market)} днях: модель {mean(comparison_model)}, рынок {mean(market)}.',
             f'Log-loss модели: {mean(logs)}; исторической частоты: {mean(base_logs)}.',
             f'Log-loss на общих с рынком {len(market_logs)} днях: модель {mean(paired_logs)}, рынок {mean(market_logs)}.',
             f'Нулевая вероятность выигравшего диапазона: модель {sum(math.isinf(v) for v in logs)}/{len(logs)}; историческая частота {sum(math.isinf(v) for v in base_logs)}/{len(base_logs)}; рынок {sum(math.isinf(v) for v in market_logs)}/{len(market_logs)}.',
             'Log-loss = −ln(вероятность выигравшего диапазона), меньше лучше. Вероятности не сглаживаются: при нуле ошибка и её среднее равны ∞. Метрика не меняет торговые решения.',
             'Рынок: нормализованные середины bid/ask всех YES-диапазонов, полученные до того же времени решения и не старше лимита. Это ориентир вероятности, не цена покупки.',
             '', '## 2. Виртуальные деньги',f'Стартовый баланс: ${initial:.2f}.',f'Дополнительные виртуальные пополнения: ${deposits:.2f}; всего внесено: ${initial+deposits:.2f}.',f'Свободный баланс: ${balance(db):.4f}.',
             f"В открытых позициях по себестоимости с комиссией: ${sum(p['cost'] for p in opened):.4f}; позиций: {len(opened)}.",
             f"Комиссии всех покупок: ${sum(p['fee'] for p in positions):.6f}.",
             f"Реализованный результат после комиссии: ${sum(p['payout']-p['cost'] for p in done):+.4f}.",
             f"Покупок: {len(positions)}; рассчитано: {len(done)}; ожидают исполнения: {sum(d['status']=='pending' for d in decisions)}.",
             'Открытые позиции не переоцениваются по последней сделке. Свободный баланс + себестоимость открытых позиций — не рыночная стоимость портфеля.',
             '', '### Пропуски']
    lines += [f'- {reason}: {count}' for reason,count in reasons.items()] or ['Нет сохранённых пропусков.']
    lines += ['', '## 3. Найденные события']
    for row in rows:
        e=json.loads(row['parsed'])
        result=db.execute('SELECT winner FROM results WHERE event_id=?',(e['id'],)).fetchone()
        decision=db.execute('SELECT status,reason FROM decisions WHERE event_id=?',(e['id'],)).fetchone()
        lines += [f"- {e['day']} | {e['id']} | {e['url']}",
                  f"  Станция: {e.get('station','не определена')}; источник определения: {e.get('station_evidence','правила не распознаны')}.",
                  f"  Состояние: {'официально рассчитано, выиграл '+result[0] if result else 'официальный результат ещё не подтверждён'}.",
                  f"  Решение: {decision['status']+': '+decision['reason'] if decision else 'ожидание '+(stamp(cutoff(e['day'],cfg)) if e['day'] else 'проверки правил')}."]
        if e['skip']:
            lines.append('  Причина исключения: '+e['skip'])
        forecast=db.execute('SELECT * FROM forecasts WHERE day=? ORDER BY received DESC,id DESC LIMIT 1',(e['day'],)).fetchone()
        if forecast:
            lines.append(f"  Последний полный прогноз: {forecast['max_f']:.2f} °F; обновлён {forecast['issued']}; получен {forecast['received']}.")
    lines += ['', '## 4. Пример фактического стакана']
    example=None
    for book in db.execute('SELECT b.*,e.parsed FROM books b JOIN events e ON e.id=b.event_id ORDER BY b.id DESC LIMIT 100'):
        asks=json.loads(book['body']).get('asks',[])
        if asks:
            e=json.loads(book['parsed'])
            label=next((b['label'] for b in e['bins'] if b['id']==book['market_id']),book['market_id'])
            ask=min(asks,key=lambda a:float(a['price']))
            example=f"{e['day']} / {label}: ask ${ask['price']}, доступно {ask['size']} YES; получено {book['received']}; время источника {book['source_time']}; снимок #{book['id']}."
            break
    lines.append(example or 'Снимков с предложениями продажи ещё нет.')
    lines += ['', '## 5. Свежесть',status(db,cfg),'','## 6. Допущения и ограничения',
              '- Прогноз NWS — максимум всех почасовых температур полного местного дня на сетке у KLGA; он может отличаться от максимума станции между часами.',
              '- NWS не раскрывает время инициализации численной модели. Хранятся updateTime, generatedAt и фактическое received; initialized остаётся NULL.',
              '- Ошибки: фактический максимум обычных METAR минус заранее сохранённый прогноз. Один день — одно наблюдение. Для обучения нужны официальный исход и полное почасовое покрытие; используется только уже известная на момент решения история.',
              '- Максимум METAR сохраняется из первого полного полученного снимка после официального расчёта. Поздние исправления внутри того же диапазона не исключены; источник и снимок доступны для аудита.',
              '- Виртуальная покупка использует первый записанный стакан после задержки. Это не гарантия реального исполнения: нет очереди, скрытой ликвидности и внутриснимочных изменений.',
              '- Комиссия конкретного контракта: shares × rate × price × (1 − price), списывается виртуальными деньгами. Rebates не учитываются; мелкое округление протокола не моделируется.',
              '- Покупаются только YES, максимум один диапазон на событие; остаток после частичного исполнения отменяется. Выплата — только после официального resolved и однозначного полного исхода.',
              '- Исторических стаканов до первого запуска нет. Торговая доходность за прошлое не реконструируется. Исторический архив NWS здесь не подключён.',
              '', 'Сбор работает, наблюдений для оценки доходности пока недостаточно.' if len(done)<30 else 'Число сделок само по себе не доказывает устойчивость результата.']
    return '\n'.join(lines)+'\n'


def audit(db,event_id):
    result={}
    for name in ('events','decisions','positions','results','truths'):
        key='id' if name=='events' else 'event_id'
        row=db.execute(f'SELECT * FROM {name} WHERE {key}=?',(event_id,)).fetchone()
        result[name]=dict(row) if row else None
        if row:
            for col in ('parsed','raw','payload','fills','evidence'):
                if col in row.keys() and row[col]:
                    result[name][col]=json.loads(row[col])
    if result['decisions'] and result['decisions']['forecast_id']:
        row=db.execute('SELECT * FROM forecasts WHERE id=?',(result['decisions']['forecast_id'],)).fetchone()
        result['forecast']=dict(row)
        result['forecast_response']=dict(db.execute('SELECT * FROM requests WHERE id=?',(row['request_id'],)).fetchone())
    if result['positions']:
        result['execution_book']=dict(db.execute('SELECT * FROM books WHERE id=?',(result['positions']['book_id'],)).fetchone())
    result['ledger']=[dict(r) for r in db.execute('SELECT * FROM ledger WHERE key IN (?,?)',('buy:'+event_id,'settle:'+event_id))]
    return result
