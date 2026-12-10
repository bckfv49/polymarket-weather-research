import copy
import json
import math
import tempfile
import unittest
from datetime import datetime,timedelta
from pathlib import Path
from weatherbot.core import UTC,stamp,dump
from weatherbot.intraday_model import day_bounds,member_paths,predict,running_observation,kelly_budget,distribution
from weatherbot.intraday import open_db,risk_room,execute_orders,settle_orders,evaluate,report,latest_request
from weatherbot.storage import balance
from test_bot import event


def ensemble_body(day='2026-12-04'):
    start,end=day_bounds(day)
    epochs=list(range(int(start.timestamp()),int(end.timestamp()),3600))
    hourly={'time':epochs};units={'time':'unixtime'}
    for model in ['ecmwf_ifs025_ensemble','ncep_gefs025','icon_seamless_eps']:
        for n in range(10):
            key=f'temperature_2m_member{n:02}_{model}'
            hourly[key]=[50.+n*.05]*len(epochs);units[key]='°F'
    return {'hourly':hourly,'hourly_units':units}


def observations(day,until_hour=12):
    start,_=day_bounds(day)
    return [{'icaoId':'KLGA','metarType':'METAR','obsTime':int((start+timedelta(hours=i,minutes=51)).timestamp()),
             'rawOb':'METAR KLGA 10/03 RMK T01000030'} for i in range(until_hour)]


class EnsembleTests(unittest.TestCase):
    def test_dst_complete_day(self):
        for day,hours in [('2026-11-01',25),('2026-03-08',23),('2026-12-04',24)]:
            times,models=member_paths(ensemble_body(day),day)
            self.assertEqual(len(times),hours);self.assertEqual(len(models),3)

    def test_incomplete_family_and_units_fail_closed(self):
        body=ensemble_body();key=next(k for k in body['hourly'] if k!='time')
        body['hourly'][key][0]=None
        with self.assertRaises(ValueError):member_paths(body,'2026-12-04')
        body=ensemble_body();body['hourly_units'][key]='°C'
        with self.assertRaises(ValueError):member_paths(body,'2026-12-04')

    def test_missing_hour_is_not_shortened_day(self):
        body=ensemble_body();body['hourly']['time'].pop()
        with self.assertRaises(ValueError):member_paths(body,'2026-12-04')

    def test_family_weights_not_member_counts(self):
        body=ensemble_body();e=event('2026-12-04');at=day_bounds(e['day'])[0]-timedelta(hours=1)
        first=predict(body,e,at,[])['probabilities']
        keys=[k for k in body['hourly'] if k.endswith('ncep_gefs025')]
        for k in keys:
            new=k.replace('temperature_2m','temperature_2m_extra')
            body['hourly'][new]=body['hourly'][k][:];body['hourly_units'][new]='°F'
        second=predict(body,e,at,[])['probabilities']
        for k in first:self.assertAlmostEqual(first[k],second[k])

    def test_probabilities_and_conservative_bounds(self):
        e=event('2026-12-04');at=day_bounds(e['day'])[0]-timedelta(hours=1)
        p=predict(ensemble_body(),e,at,[])
        self.assertAlmostEqual(sum(p['probabilities'].values()),1)
        for k in p['probabilities']:
            self.assertLessEqual(p['yes_lower'][k],p['probabilities'][k]+1e-10)
            self.assertLessEqual(p['no_lower'][k],1-p['probabilities'][k]+1e-10)
            self.assertGreater(p['probabilities'][k],0)

    def test_observation_not_future_not_speci_not_wrong_station(self):
        day='2026-12-04';start,_=day_bounds(day);at=start+timedelta(hours=12)
        rows=observations(day)
        future={**rows[-1],'obsTime':int((at+timedelta(hours=1)).timestamp()),'rawOb':'KLGA 40/20'}
        speci={**rows[-1],'metarType':'SPECI','rawOb':'KLGA 40/20'}
        wrong={**rows[-1],'icaoId':'KJFK','rawOb':'KJFK 40/20'}
        value=running_observation(rows+[future,speci,wrong],day,at)
        self.assertAlmostEqual(value['max_f'],50)

    def test_missing_observation_hour_and_stale_fail(self):
        day='2026-12-04';start,_=day_bounds(day);rows=observations(day)
        with self.assertRaises(ValueError):running_observation(rows[1:],day,start+timedelta(hours=12))
        with self.assertRaises(ValueError):running_observation(rows,day,start+timedelta(hours=15))

    def test_maximum_floor_respects_rounding_and_correction_component(self):
        bins=event()['bins'];p=distribution([45]*10,bins,1,floor=51.5)
        self.assertAlmostEqual(p['high'],.98+.02/3)
        self.assertAlmostEqual(sum(p.values()),1)

    def test_kelly_does_not_buy_negative_edge(self):
        self.assertEqual(kelly_budget(.3,.4,1000),0)
        self.assertAlmostEqual(kelly_budget(.4,.3,1000),100/7)


class IntradayAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.cfg={'database':str(Path(self.tmp.name)/'paper.sqlite3'),'initial_balance':1000.,'event_budget':10.,'timezone':'America/New_York'}
        self.db=open_db(self.cfg);self.e=event('2026-12-04')
        self.at=day_bounds(self.e['day'])[0]-timedelta(hours=1)
        with self.db:self.db.execute('INSERT INTO events VALUES(?,?,?,?,?)',('e',self.e['day'],stamp(self.at),dump(self.e),'{}'))

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def order(self,oid='one',budget=5,side='YES'):
        p={'budget':budget,'limit':.21,'fee':{'rate':.01},'min_size':5,'rules_hash':'same','model_received':stamp(self.at),'probability_lower':.8}
        with self.db:self.db.execute('INSERT INTO i_orders(id,event_id,market_id,token,side,created,execute_after,expires,status,reason,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (oid,'e','mid','midyes' if side=='YES' else 'midno',side,stamp(self.at),stamp(self.at+timedelta(seconds=30)),stamp(self.at+timedelta(seconds=330)),'pending','TEST',dump(p)))

    def book(self,seconds=31,size=100,price=.2,source_seconds=None,token='midyes'):
        t=self.at+timedelta(seconds=seconds)
        with self.db:self.db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',
            ('e','mid',token,stamp(t),stamp(self.at+timedelta(seconds=source_seconds)) if source_seconds is not None else stamp(t),
             dump({'asks':[{'price':price,'size':size}] if size else [],'bids':[{'price':.19,'size':100}]}),0))

    def test_pending_reserves_shared_event_budget(self):
        self.order();self.order('two')
        self.assertEqual(risk_room(self.db,'e',self.cfg,self.at),0)
        self.assertEqual(balance(self.db),1000)

    def test_multiple_fills_cannot_exceed_event_budget(self):
        self.order();self.order('two');self.order('three')
        self.book()
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertGreaterEqual(balance(self.db),990)
        self.assertLessEqual(self.db.execute('SELECT sum(cost) FROM i_orders').fetchone()[0],10)

    def test_signal_to_fill_without_duplicate_prediction(self):
        with self.db:
            for source,body in [('ENSEMBLE',ensemble_body()),('AWC_METAR',[])]:
                self.db.execute('INSERT INTO requests(source,received,body) VALUES(?,?,?)',(source,stamp(self.at),dump(body)))
        self.book(seconds=0,token='lowno',price=.2)
        evaluate(self.db,self.cfg,self.at)
        evaluate(self.db,self.cfg,self.at)
        self.assertEqual(self.db.execute('SELECT count(*) FROM i_orders').fetchone()[0],1)
        order=self.db.execute('SELECT * FROM i_orders').fetchone()
        self.assertEqual(order['status'],'pending')
        self.assertLessEqual(json.loads(order['payload'])['budget'],5)
        self.book(token=order['token'])
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(self.db.execute('SELECT status FROM i_orders').fetchone()[0],'filled')
        self.assertGreaterEqual(balance(self.db),995)

    def test_changed_rules_cancel_order(self):
        self.order();self.book();changed=copy.deepcopy(self.e);changed['rules_hash']='changed'
        with self.db:self.db.execute('UPDATE events SET parsed=?',(dump(changed),))
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(balance(self.db),1000)
        self.assertEqual(self.db.execute('SELECT status FROM i_orders').fetchone()[0],'skip')

    def test_delay_partial_fill_and_restart_no_duplicate(self):
        self.order();self.book(seconds=29)
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=29));self.assertEqual(balance(self.db),1000)
        self.book(size=2)
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        cash=balance(self.db);self.assertLess(cash,1000);self.assertGreater(cash,999)
        self.db.close();self.db=open_db(self.cfg)
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=40))
        self.assertEqual(balance(self.db),cash)
        self.assertEqual(self.db.execute('SELECT shares FROM i_orders').fetchone()[0],2)

    def test_first_empty_snapshot_does_not_cherry_pick(self):
        self.order();self.book(size=0);self.book(seconds=32)
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertEqual(balance(self.db),1000)
        self.assertEqual(self.db.execute('SELECT status FROM i_orders').fetchone()[0],'skip')

    def test_stale_first_book_rejected(self):
        self.order();self.book(source_seconds=-300)
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(balance(self.db),1000)

    def test_operator_pause_cancels_pending(self):
        self.order();self.book()
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32),paused=True)
        self.assertEqual(balance(self.db),1000)

    def test_changed_rules_and_future_event_metadata_rejected(self):
        self.order();self.book()
        with self.db:self.db.execute('UPDATE events SET received=?',(stamp(self.at+timedelta(hours=1)),))
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(balance(self.db),1000)

    def test_no_side_settlement_exactly_once(self):
        self.order(side='NO');self.book(token='midno')
        execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32))
        raw={'markets':[{'closed':True,'resolutionStatus':'resolved','id':b['id'],'outcomes':['Yes','No'],
                        'outcomePrices':[1,0] if b['id']=='low' else [0,1]} for b in self.e['bins']]}
        with self.db:self.db.execute('UPDATE events SET raw=?',(dump(raw),))
        settle_orders(self.db,self.at+timedelta(days=2));cash=balance(self.db)
        self.assertGreater(cash,1000)
        settle_orders(self.db,self.at+timedelta(days=2))
        self.assertEqual(balance(self.db),cash)

    def test_closed_without_resolved_is_not_payout(self):
        self.order();self.book();execute_orders(self.db,self.cfg,self.at+timedelta(seconds=32));cash=balance(self.db)
        with self.db:self.db.execute('UPDATE events SET raw=?',(dump({'markets':[{'closed':True,'id':'mid','outcomes':['Yes','No'],'outcomePrices':[1,0]}]}),))
        settle_orders(self.db);self.assertEqual(balance(self.db),cash)

    def test_daily_loss_halts_new_entries(self):
        self.order()
        with self.db:self.db.execute("UPDATE i_orders SET status='settled',cost=20,payout=0,settled=?",(stamp(self.at),))
        self.assertEqual(risk_room(self.db,'different',self.cfg,self.at),0)

    def test_missing_source_and_future_source_rejected(self):
        with self.assertRaises(ValueError):latest_request(self.db,'ENSEMBLE',self.at,3600)
        with self.db:self.db.execute('INSERT INTO requests(source,received,body) VALUES(?,?,?)',('ENSEMBLE',stamp(self.at+timedelta(seconds=1)),'{}'))
        with self.assertRaises(ValueError):latest_request(self.db,'ENSEMBLE',self.at,3600)

    def test_prediction_recorded_without_order_and_no_duplicate_slot(self):
        with self.db:
            for source,body in [('ENSEMBLE',ensemble_body()),('AWC_METAR',[])]:
                self.db.execute('INSERT INTO requests(source,received,body) VALUES(?,?,?)',(source,stamp(self.at),dump(body)))
        evaluate(self.db,self.cfg,self.at)
        evaluate(self.db,self.cfg,self.at)
        self.assertEqual(self.db.execute('SELECT count(*) FROM i_predictions').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM i_orders').fetchone()[0],0)
        self.assertIn('не калибрована',report(self.db,self.cfg))


if __name__=='__main__':unittest.main()
