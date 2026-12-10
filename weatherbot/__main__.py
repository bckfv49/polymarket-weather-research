import argparse
import json
import logging
from pathlib import Path
import sys
import time
import tomllib
from .core import now, dt, dump
from .storage import connect
from .collector import collect
from .strategy import simulate
from .report import build_report, status, audit

ROOT=Path(__file__).resolve().parent.parent


def load_config(path):
    with open(path,'rb') as f:
        cfg=tomllib.load(f)
    if cfg['city']!='NYC' or cfg['station']!='KLGA' or cfg['timezone']!='America/New_York':
        raise ValueError('Первая версия поддерживает NYC, KLGA, America/New_York; другой город требует проверки правил и интеграции')
    if cfg['initial_balance']<=0 or cfg['event_budget']<=0 or cfg['min_training_days']<2:
        raise ValueError('Баланс и бюджет должны быть положительными; минимум истории — 2 дня (рекомендовано 30)')
    if cfg['poll_seconds']<60 or cfg['execution_delay_seconds']<1 or cfg['max_book_age_seconds']<1:
        raise ValueError('Интервал сбора минимум 60 секунд; задержка и свежесть положительные')
    if not 0<cfg['max_buy_price']<1 or not 0<=cfg['model_margin']<1 or cfg['slippage_allowance']<0:
        raise ValueError('Некорректная цена или запас модели')
    if not 1<=cfg['book_levels']<=100 or not 0<=cfg['request_retries']<=5:
        raise ValueError('Некорректные уровни стакана или число повторов')
    from datetime import time as clocktime
    clocktime.fromisoformat(cfg['decision_local_time'])
    cfg['database']=str((ROOT/cfg['database']).resolve())
    return cfg


def write_report(db,cfg):
    report=build_report(db,cfg)
    target=ROOT/'outputs'/'REPORT.md'
    target.parent.mkdir(exist_ok=True)
    temporary=target.with_suffix('.md.tmp')
    temporary.write_text(report,encoding='utf-8')
    temporary.replace(target)
    return report,target


def main():
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description='NYC/KLGA: публичные данные и виртуальные сделки, без кошелька')
    parser.add_argument('--config',default=str(ROOT/'config.toml'))
    sub=parser.add_subparsers(dest='command',required=True)
    for command,help_text in [('collect','Однократный сбор без нового решения'),('once','Сбор, симуляция, отчёт'),
                              ('watch','Постоянный сбор и симуляция, Ctrl+C для остановки'),('simulate','Решения по уже сохранённым данным'),
                              ('report','Показать и сохранить отчёт'),('status','Свежесть источников'),('backup','Согласованная резервная копия SQLite')]:
        sub.add_parser(command,help=help_text)
    p=sub.add_parser('audit',help='Полная цепочка события в JSON')
    p.add_argument('event_id')
    args=parser.parse_args()
    cfg=load_config(args.config)
    (ROOT/'outputs').mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[logging.FileHandler(ROOT/'outputs'/'bot.log',encoding='utf-8'),logging.StreamHandler()])
    db=connect(cfg['database'],cfg['initial_balance'])
    print('Режим: ТОЛЬКО СИМУЛЯЦИЯ. База: '+cfg['database'])
    try:
        if args.command=='watch':
            print('Оставьте окно открытым. Остановка: Ctrl+C. Перезапуск продолжит прежнюю базу.')
            while True:
                try:
                    simulate(db,cfg)
                    collect(db,cfg)
                    simulate(db,cfg)
                    _,path=write_report(db,cfg)
                    print('Отчёт обновлён: '+str(path),flush=True)
                except Exception:
                    logging.exception('Цикл завершился ошибкой; данные сохранены, будет повтор')
                wait=cfg['poll_seconds']
                for row in db.execute("SELECT payload FROM decisions WHERE status='pending'"):
                    target=dt(json.loads(row[0])['execute_after'])
                    wait=min(wait,max(1,(target-now()).total_seconds()))
                # Short sleeps preserve clean Ctrl+C handling on Windows.
                until=time.monotonic()+wait
                while time.monotonic()<until:
                    time.sleep(max(0,min(1,until-time.monotonic())))
        else:
            if args.command in ('collect','once'):
                collect(db,cfg)
            if args.command in ('simulate','once'):
                simulate(db,cfg)
            if args.command in ('report','once','simulate'):
                report,path=write_report(db,cfg)
                print(report)
                print('Файл отчёта: '+str(path))
            elif args.command=='status':
                print(status(db,cfg))
            elif args.command=='backup':
                import sqlite3
                path=ROOT/'outputs'/('backup-'+now().strftime('%Y%m%d-%H%M%S')+'.sqlite3')
                with sqlite3.connect(path) as destination:
                    db.backup(destination)
                print('Резервная копия: '+str(path))
            elif args.command=='audit':
                data=audit(db,args.event_id)
                if not data['events']:
                    parser.error('Такое событие не найдено в базе')
                path=ROOT/'outputs'/f'audit-{args.event_id}.json'
                path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
                print('Аудит сохранён: '+str(path))
    except KeyboardInterrupt:
        print('\nОстановлено. Прогнозы, сделки и баланс сохранены.')
    finally:
        db.close()


if __name__=='__main__':
    main()
