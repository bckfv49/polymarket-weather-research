"""Все примеры искусственные; реальные данные и баланс не затрагиваются."""
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, date, time
from pathlib import Path
from zoneinfo import ZoneInfo
from weatherbot.core import *
from weatherbot.storage import connect, balance, settle
from weatherbot.strategy import eligible_forecast, training, decide, execute_pending, simulate, fresh_book
from weatherbot.__main__ import load_config, ROOT
from weatherbot.report import build_report


def event(day='2026-12-03',eid='e'):
    bins=[{'id':'low','lo':None,'hi':49}, {'id':'mid','lo':50,'hi':51}, {'id':'high','lo':52,'hi':None}]
    for b in bins:
        b.update(yes=b['id']+'yes',no=b['id']+'no',label=b['id'],fee={'rate':.01,'exponent':1},min_size=5,tick=.001,tradable=True)
    return {'id':eid,'day':day,'bins':bins,'closed':False,'skip':None,'station':'KLGA','timezone':'America/New_York',
            'rule_version':RULE,'rules_hash':'same','title':'SYNTHETIC TEST','url':'test-only','slug':'test-only'}


class CoreTests(unittest.TestCase):
    def test_book_rejects_bad_prices_and_drops_zero_sizes(self):
        from weatherbot.collector import normalize_book
        book = {'asset_id':'test','timestamp':1700000000000,
                'asks':[{'price':.11,'size':0},{'price':.23,'size':2}],
                'bids':[{'price':.22,'size':5}]}
        normalize_book(book,'test',20)
        self.assertEqual(len(book['asks']),1)
        for size in ('nan', 'inf', -1):
            with self.assertRaises(ValueError):
                normalize_book(dict(book,bids=[{'price':.1,'size':size}]),'test',20)
        with self.assertRaises(ValueError):
            normalize_book(dict(book,bids=[{'price':.24,'size':1}]),'test',20)

    def test_temperature_labels(self):
        for label in ('34-35°F', '34°F to 35°F', '34°F – 35°F'):
            self.assertEqual(bounds(label), (34, 35))
        self.assertEqual(bounds('−3°F to −2°F'), (-3, -2))
        self.assertEqual(bounds('33°F or below'), (None, 33))
        self.assertEqual(bounds('52°F or higher'), (52, None))
        self.assertEqual(bounds('40°F'), (40, 40))
        for label in ('34°F to 35°C', '34°F or 35°F', '34°F to', '34°F to 33°F'):
            with self.assertRaises(ValueError):
                bounds(label)

    def test_invalid_resolution_never_selects_a_winner(self):
        m = dict(id='m', closed=True, resolutionStatus='resolved',
                 outcomes=['Yes', 'No'], outcomePrices=['1', '0'])
        for prices in (['NaN', '0'], ['?', '0'], None):
            self.assertIsNone(official_winner({'markets': [dict(m, outcomePrices=prices)]}))
        self.assertIsNone(official_winner({'markets': [dict(m, outcomes=['Yes','Yes'])]}))
        self.assertIsNone(official_winner({'markets': [m, dict(m, outcomePrices=[0,1])]}))

    def test_ignore_unrelated_metar_remark_and_parse_missing_dew_point(self):
        self.assertEqual(metar_temp('METAR KLGA 18/12 RMK 19/22'), 18)
        self.assertEqual(metar_temp('METAR KLGA M10/ A3003'), -10)
        self.assertIsNone(metar_temp('METAR KLGA RMK 19/22'))

    def test_log_loss_preserves_impossible_outcome(self):
        self.assertEqual(log_loss({'a':1.,'b':0.},'a'),0)
        self.assertTrue(math.isinf(log_loss({'a':1.,'b':0.},'b')))
        self.assertAlmostEqual(log_loss({'a':.25,'b':.75},'a'),math.log(4))

    def test_rounding_boundaries_and_negative_halves(self):
        self.assertEqual(rounded_f(49.4999),49)
        self.assertEqual(rounded_f(49.5),50)
        self.assertEqual(rounded_f(-8.5),-8)
        self.assertEqual(rounded_f(-8.50001),-9)

    def test_exclusive_exhaustive_bins(self):
        bins=event()['bins']
        validate_bins(bins)
        for value in [-1000,49.49,49.5,50,51.49,51.5,1000]:
            self.assertEqual(sum(contains(b,value) for b in bins),1)
        self.assertAlmostEqual(sum(probabilities(50,[-3,-.5,0,1.5,3],bins).values()),1)

    def test_gap_rejected(self):
        bins=event()['bins'];bins[1]['lo']=51
        with self.assertRaises(ValueError):validate_bins(bins)

    def test_partial_fill_multiple_prices_and_fees(self):
        asks=[{'price':.3,'size':10},{'price':.2,'size':2},{'price':.8,'size':100}]
        f=fill(asks,1,.4,{'rate':.01})
        self.assertEqual(len(f['levels']),2)
        self.assertEqual(f['levels'][0]['shares'],2)
        self.assertLess(f['levels'][1]['shares'],10)
        self.assertLessEqual(f['cost'],1)
        self.assertGreater(f['cost'],.99999)
        self.assertGreater(f['fee'],0)

    def test_no_liquidity_and_price_limit(self):
        self.assertEqual(fill([],5,.4,{'rate':0})['shares'],0)
        self.assertEqual(fill([{'price':.5,'size':10}],5,.4,{'rate':0})['shares'],0)

    def test_metar_precedence_sign_and_speci(self):
        self.assertEqual(metar_temp('METAR KLGA 18/12 RMK T01780133'),17.8)
        self.assertEqual(metar_temp('KLGA M11/M17'),-11)
        self.assertEqual(metar_temp('KLGA RMK T10171022'),-1.7)
        self.assertIsNone(metar_temp('SPECI KLGA 22/12 RMK T02200133'))

    def test_local_day_dst_25_hours(self):
        start=datetime(2026,11,1,tzinfo=ZoneInfo('America/New_York')).astimezone(UTC)
        rows=[{'icaoId':'KLGA','obsTime':int((start+timedelta(hours=h,minutes=51)).timestamp()),'rawOb':'KLGA 10/03'} for h in range(26)]
        actual=observed_day(rows,'2026-11-01','America/New_York')
        self.assertEqual(actual['hours'],25)
        self.assertIsNone(observed_day(rows[1:],'2026-11-01','America/New_York'))

    def test_official_outcome_needs_resolved(self):
        m={'id':'m','closed':True,'resolutionStatus':'disputed','outcomes':['Yes','No'],'outcomePrices':['1','0']}
        self.assertIsNone(official_winner({'markets':[m]}))
        m['resolutionStatus']='resolved'
        self.assertEqual(official_winner({'markets':[m]}),'m')
        m['outcomePrices']=['.999','0.001']
        self.assertIsNone(official_winner({'markets':[m]}))

    def test_brier(self):
        self.assertEqual(brier({'a':1,'b':0},'a'),0)
        self.assertEqual(brier({'a':0,'b':1},'a'),2)


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=str(Path(self.tmp.name)/'synthetic.sqlite3')
        self.cfg=load_config(ROOT/'config.toml')
        self.cfg['min_training_days']=2
        self.cfg['database']=self.path
        self.db=connect(self.path,100)
        self.e=event()
        self.at=cutoff(self.e['day'],self.cfg)

    def tearDown(self):
        self.db.close();self.tmp.cleanup()

    def save_event(self,e,received=None):
        t=stamp(received or self.at-timedelta(hours=1))
        with self.db:
            self.db.execute('INSERT INTO events VALUES(?,?,?,?,?)',(e['id'],e['day'],t,dump(e),'{}'))
            self.db.execute('INSERT INTO event_versions(event_id,received,parsed) VALUES(?,?,?)',(e['id'],t,dump(e)))

    def forecast(self,day=None,at=None,received=None,issued=None,generated=None,value=50):
        at=at or self.at
        with self.db:
            return self.db.execute('INSERT INTO forecasts(day,received,issued,generated,model,max_f,request_id) VALUES(?,?,?,?,?,?,?)',
                   (day or self.e['day'],stamp(received or at-timedelta(seconds=60)),stamp(issued or at-timedelta(hours=1)),
                    stamp(generated or at-timedelta(hours=1)),MODEL,value,0)).lastrowid

    def book(self,token='midyes',at=None,asks=None,source=None):
        at=at or self.at-timedelta(seconds=10)
        with self.db:
            return self.db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',
                  ('e',token[:-3],token,stamp(at),stamp(source or at),dump({'asks':asks if asks is not None else [{'price':.2,'size':100}],
                   'bids':[{'price':.19,'size':100}]}),0)).lastrowid

    def history(self,known_future=False,count=2):
        for i in range(count+1,1,-1):
            day=(date.fromisoformat(self.e['day'])-timedelta(days=i)).isoformat()
            e=event(day,'old'+str(i)); at=cutoff(day,self.cfg)
            self.save_event(e,at-timedelta(hours=2))
            fid=self.forecast(day,at)
            known=self.at+timedelta(hours=1) if known_future else at+timedelta(days=1)
            with self.db:
                self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?)',(e['id'],stamp(at),stamp(at),'skip','TEST training',fid,dump({'config':self.cfg})))
                self.db.execute('INSERT INTO truths VALUES(?,?,?,?)',(e['id'],50,stamp(known),'{}'))

    def ready(self):
        self.save_event(self.e); self.forecast(); self.history()
        for b in self.e['bins']:self.book(b['yes'])

    def test_training_ignores_late_and_wrong_day_data(self):
        self.ready()
        forecast=eligible_forecast(self.db,self.e['day'],self.at,self.cfg)
        self.assertEqual(len(training(self.db,self.e,self.at,forecast,self.cfg)),2)
        with self.db:
            self.db.execute("UPDATE forecasts SET day='1999-01-01' WHERE id=(SELECT forecast_id FROM decisions WHERE event_id='old2')")
            self.db.execute("UPDATE forecasts SET received=? WHERE id=(SELECT forecast_id FROM decisions WHERE event_id='old3')",(stamp(self.at),))
        self.assertEqual(training(self.db,self.e,self.at,forecast,self.cfg),[])

    def test_changed_tick_prevents_old_limit_order(self):
        self.ready()
        decide(self.db,self.cfg,self.at)
        self.e['bins'][1]['tick']=.01
        with self.db:
            self.db.execute("UPDATE events SET parsed=? WHERE id='e'",(dump(self.e),))
        self.book(at=self.at+timedelta(seconds=31))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertEqual(balance(self.db),100)
        self.assertEqual(self.db.execute("SELECT status FROM decisions WHERE event_id='e'").fetchone()[0],'skip')

    def test_packed_and_text_responses_survive_restart(self):
        from weatherbot.body_codec import pack_body
        body = dump({'example':'данные'*500})
        packed = pack_body(body)
        self.assertIsInstance(packed,bytes)
        with self.db:
            self.db.executemany("INSERT INTO requests(body) VALUES(?)",[(body,),(packed,)])
        self.db.close()
        self.db=connect(self.path,100)
        self.assertEqual([r['body'] for r in self.db.execute('SELECT * FROM requests')],[body,body])

    def test_future_received_forecast_rejected(self):
        self.forecast(received=self.at+timedelta(seconds=1))
        self.assertIsNone(eligible_forecast(self.db,self.e['day'],self.at,self.cfg))

    def test_future_published_forecast_rejected(self):
        self.forecast(generated=self.at+timedelta(seconds=1))
        self.assertIsNone(eligible_forecast(self.db,self.e['day'],self.at,self.cfg))

    def test_latest_eligible_forecast_selected(self):
        first=self.forecast(value=49)
        self.forecast(received=self.at+timedelta(seconds=1),value=60)
        self.assertEqual(eligible_forecast(self.db,self.e['day'],self.at,self.cfg)['id'],first)

    def test_unknown_results_excluded_from_training(self):
        self.history(known_future=True);self.forecast()
        f=eligible_forecast(self.db,self.e['day'],self.at,self.cfg)
        self.assertEqual(training(self.db,self.e,self.at,f,self.cfg),[])

    def test_one_signal_no_duplicates(self):
        self.ready();decide(self.db,self.cfg,self.at);decide(self.db,self.cfg,self.at)
        self.assertEqual(self.db.execute("SELECT count(*) FROM decisions WHERE event_id='e'").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT status FROM decisions WHERE event_id='e'").fetchone()[0],'pending')

    def test_signal_skips_future_market_metadata(self):
        self.save_event(self.e,self.at+timedelta(seconds=1));self.forecast()
        decide(self.db,self.cfg,self.at+timedelta(seconds=2))
        self.assertIn('впервые',self.db.execute("SELECT reason FROM decisions WHERE event_id='e'").fetchone()[0])

    def test_missed_decision_does_not_backtrade(self):
        self.ready();decide(self.db,self.cfg,self.at+timedelta(hours=2))
        self.assertIn('Пропущено',self.db.execute("SELECT reason FROM decisions WHERE event_id='e'").fetchone()[0])

    def test_insufficient_training_still_records_forecast(self):
        self.save_event(self.e);self.forecast();decide(self.db,self.cfg,self.at)
        d=self.db.execute("SELECT * FROM decisions WHERE event_id='e'").fetchone()
        self.assertEqual(d['status'],'skip');self.assertIsNotNone(d['forecast_id']);self.assertIn('0/2',d['reason'])

    def test_paired_freshness_forecasts_are_frozen_during_trade_warmup(self):
        self.save_event(self.e)
        self.forecast()
        self.history(count=3)
        with self.db:
            for event_id in ('old3', 'old4'):
                row = self.db.execute('SELECT cutoff,forecast_id FROM decisions WHERE event_id=?',
                                      (event_id,)).fetchone()
                self.db.execute('UPDATE forecasts SET issued=? WHERE id=?',
                                (stamp(dt(row['cutoff']) - timedelta(hours=5)), row['forecast_id']))
            self.db.execute("UPDATE truths SET known_at=? WHERE event_id='old4'",
                            (stamp(self.at + timedelta(seconds=1)),))
        decide(self.db, self.cfg, self.at)
        row = self.db.execute("SELECT status,payload FROM decisions WHERE event_id='e'").fetchone()
        self.assertEqual(row['status'], 'skip')
        comparison = json.loads(row['payload'])['freshness_comparison']
        self.assertEqual(len(comparison['3']['days']), 1)
        self.assertEqual(len(comparison['6']['days']), 2)
        self.assertIn('общих завершённых дней 0', build_report(self.db, self.cfg))
        with self.db:
            self.db.execute('INSERT INTO results VALUES(?,?,?,?)',
                            ('e', 'mid', stamp(self.at + timedelta(days=2)), 0))
        self.assertIn('общих завершённых дней 1. Brier: 3 ч — 0.0000 | 6 ч — 0.0000',
                      build_report(self.db, self.cfg))

    def test_delay_then_partial_execution_and_restart(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=29))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=29))
        self.assertEqual(self.db.execute('SELECT count(*) FROM positions').fetchone()[0],0)
        chosen=self.book(at=self.at+timedelta(seconds=31),asks=[{'price':.2,'size':1},{'price':.205,'size':2}])
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=32))
        p=self.db.execute('SELECT * FROM positions').fetchone()
        self.assertEqual(p['shares'],3);self.assertEqual(p['book_id'],chosen)
        cash=balance(self.db)
        self.db.close();self.db=connect(self.path,999)
        simulate(self.db,self.cfg,self.at+timedelta(seconds=40))
        self.assertEqual(balance(self.db),cash)
        self.assertEqual(self.db.execute('SELECT count(*) FROM positions').fetchone()[0],1)

    def test_first_empty_book_is_skip_even_if_next_liquid(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=31),asks=[])
        self.book(at=self.at+timedelta(seconds=32))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertEqual(self.db.execute('SELECT count(*) FROM positions').fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT status FROM decisions WHERE event_id='e'").fetchone()[0],'skip')

    def test_stale_first_book_rejected(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=31),source=self.at-timedelta(hours=1))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertIn('просрочен',self.db.execute("SELECT reason FROM decisions WHERE event_id='e'").fetchone()[0])

    def test_missing_book_timeout(self):
        self.ready();decide(self.db,self.cfg,self.at)
        execute_pending(self.db,self.cfg,self.at+timedelta(hours=1))
        self.assertIn('Нет стакана',self.db.execute("SELECT reason FROM decisions WHERE event_id='e'").fetchone()[0])

    def test_balance_cannot_be_overspent(self):
        self.ready();decide(self.db,self.cfg,self.at)
        with self.db:self.db.execute("INSERT INTO ledger VALUES('TEST drain',?,-99.9,'TEST')",(stamp(self.at),))
        self.book(at=self.at+timedelta(seconds=31))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertGreaterEqual(balance(self.db),0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM positions').fetchone()[0],0)
        self.assertAlmostEqual(balance(self.db),.1)

    def test_rate_limit_cooldown_persists(self):
        from unittest.mock import patch
        from urllib.error import HTTPError
        from weatherbot.network import HTTP
        err=HTTPError('https://example.test',429,'limit',{'Retry-After':'600'},None)
        with patch('urllib.request.urlopen',side_effect=err) as call:
            with self.assertRaises(RuntimeError):HTTP(self.db,self.cfg).get('TEST','https://example.test')
            self.db.close();self.db=connect(self.path,100)
            with self.assertRaises(RuntimeError):HTTP(self.db,self.cfg).get('TEST','https://example.test')
            self.assertEqual(call.call_count,1)

    def test_official_settlement_exactly_once_after_restart(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=31));execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        with self.db:self.db.execute('INSERT INTO results VALUES(?,?,?,?)',('e','mid',stamp(self.at+timedelta(days=2)),0))
        settle(self.db);cash=balance(self.db)
        self.db.close();self.db=connect(self.path,100)
        settle(self.db)
        self.assertEqual(balance(self.db),cash)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ledger WHERE key='settle:e'").fetchone()[0],1)

    def test_unresolved_position_remains_open(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=31));execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33));settle(self.db)
        self.assertIsNone(self.db.execute('SELECT settled FROM positions').fetchone()[0])

    def test_replaced_market_is_not_booked_as_a_loss(self):
        self.ready();decide(self.db,self.cfg,self.at)
        self.book(at=self.at+timedelta(seconds=31))
        execute_pending(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.e['bins'][1]['id']='replaced'
        with self.db:
            self.db.execute("UPDATE events SET parsed=? WHERE id='e'",(dump(self.e),))
            self.db.execute('INSERT INTO results VALUES(?,?,?,?)',('e','replaced',stamp(self.at+timedelta(days=2)),0))
        settle(self.db)
        self.assertIsNone(self.db.execute('SELECT settled FROM positions').fetchone()[0])

    def test_report_empty_db(self):
        self.assertIn('нет данных',build_report(self.db,self.cfg))

    def test_14_day_experiment_isolated_from_30_day_account(self):
        self.save_event(self.e);self.forecast();self.history(count=14)
        for b in self.e['bins']:self.book(b['yes'])
        early=connect(Path(self.tmp.name)/'early.sqlite3',100)
        try:
            self.db.backup(early)
            main_cfg={**self.cfg,'min_training_days':30}
            early_cfg={**self.cfg,'min_training_days':14}
            decide(self.db,main_cfg,self.at)
            decide(early,early_cfg,self.at)
            self.assertEqual(self.db.execute("SELECT status FROM decisions WHERE event_id='e'").fetchone()[0],'skip')
            self.assertEqual(early.execute("SELECT status FROM decisions WHERE event_id='e'").fetchone()[0],'pending')
            with early:
                early.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',
                    ('e','mid','midyes',stamp(self.at+timedelta(seconds=31)),stamp(self.at+timedelta(seconds=31)),dump({'asks':[{'price':.2,'size':100}]}),0))
            execute_pending(early,early_cfg,self.at+timedelta(seconds=32))
            self.assertEqual(early.execute('SELECT count(*) FROM positions').fetchone()[0],1)
            self.assertEqual(self.db.execute('SELECT count(*) FROM positions').fetchone()[0],0)
            self.assertEqual(balance(self.db),100)
            self.assertLess(balance(early),100)
        finally:
            early.close()

    def test_report_scores_only_paired_market_days_and_deduplicates(self):
        for eid,day,p,market in [('a','2026-12-01',0,None),('b','2026-12-02',.5,.25),('c','2026-12-02',1,.9)]:
            payload={'event':{'day':day},'probabilities':{'win':p,'lose':1-p},
                     'baseline':{'win':.5,'lose':.5}}
            if market is not None:
                payload['market_probabilities']={'win':market,'lose':1-market}
            with self.db:
                self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?)',
                    (eid,day,day,'skip','TEST',None,dump(payload)))
                self.db.execute('INSERT INTO results VALUES(?,?,?,?)',(eid,'win',stamp(self.at),0))
        report=build_report(self.db,self.cfg)
        self.assertIn('уникальных дней с прогнозом вероятностей: 2',report)
        self.assertIn('Log-loss модели: ∞',report)
        self.assertIn('Log-loss на общих с рынком 1 днях: модель 0.69315, рынок 1.38629',report)
        self.assertIn('модель 1/2; историческая частота 0/2; рынок 0/1',report)


if __name__=='__main__':unittest.main()
