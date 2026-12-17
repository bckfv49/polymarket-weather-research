import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from test_bot import event
from test_intraday import ensemble_body, observations
from weatherbot.body_codec import pack_body
from weatherbot.core import MODEL, dump, stamp
from weatherbot.forecast_candidate import adjustments, check_probs, forecast
from weatherbot.forecast_lab import open_source, open_lab, history, nws_at, update
from weatherbot.forecast_scores import average, daily, report, scores, resolutions
from weatherbot.intraday import open_db
from weatherbot.intraday_model import day_bounds, member_paths, predict


class ForecastTests(unittest.TestCase):
    def test_evening_does_not_add_noise_to_observed_max(self):
        day='2026-12-04'
        at=day_bounds(day)[0]+timedelta(hours=19)
        obs={'latest_f':45.,'max_f':50.,'latest_time':stamp(at-timedelta(minutes=9))}
        body=ensemble_body(day)
        for key in body['hourly']:
            if key!='time':
                body['hourly'][key]=[57.]*15+[45.]*9
        candidate=forecast(event(day),at,member_paths(body,day),obs,[])
        check_probs(candidate['probabilities'],event(day)['bins'])
        self.assertGreater(candidate['probabilities']['mid'],.97)
        self.assertLess(candidate['probabilities']['high'],.01)
        self.assertGreater(candidate['probabilities']['low'],0)

    def test_cold_bias_and_stabilized_weights(self):
        changes,weights=adjustments([])
        self.assertEqual(set(changes.values()),{0})
        self.assertEqual(set(weights.values()),{1/3})
        sample=dict(actual=52.,models={'ECMWF':40.,'GEFS':55.,'ICON':52.})
        changes,weights=adjustments([sample])
        self.assertAlmostEqual(changes['ECMWF'],5/6)
        self.assertLess(changes['GEFS'],0)
        self.assertGreater(weights['ICON'],weights['ECMWF'])
        self.assertAlmostEqual(sum(weights.values()),1.)
        self.assertEqual(adjustments([sample]*10)[0]['ECMWF'],1.5)

    def test_dst_and_future_station_reading(self):
        for day in ('2026-03-08','2026-11-01'):
            at=day_bounds(day)[0]+timedelta(hours=6)
            data=member_paths(ensemble_body(day),day)
            obs={'latest_f':50.,'max_f':51.,'latest_time':stamp(at+timedelta(minutes=1))}
            with self.assertRaises(ValueError):
                forecast(event(day),at,data,obs,[])
            obs['latest_time']=stamp(at-timedelta(minutes=9))
            c=forecast(event(day),at,data,obs,[],{'max_f':90})
            self.assertNotIn('NWS',c['weights'])
            self.assertAlmostEqual(sum(c['probabilities'].values()),1.)


class LabTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        folder=Path(self.tmp.name)
        self.path=folder/'source.sqlite3'
        self.lab_path=folder/'lab.sqlite3'
        self.db=open_db({'database':str(self.path),'initial_balance':1000})
        self.day='2026-12-04'
        self.at=day_bounds(self.day)[0]+timedelta(hours=12)
        self.source=open_source(self.path)
        self.lab=open_lab(self.lab_path,self.at)

    def tearDown(self):
        self.source.close()
        self.db.close()
        self.lab.close()
        self.tmp.cleanup()

    def add(self, key, at, day=None, eid='e', lag=0):
        day=day or self.day
        e=event(day,eid)
        body=ensemble_body(day)
        obs=observations(day)
        p=predict(body,e,at,obs)
        received=stamp(at+timedelta(seconds=lag))
        with self.db:
            ids=[self.db.execute('INSERT INTO requests(source,received,body) VALUES(?,?,?)',
                                  (source,received,pack_body(dump(data)))).lastrowid
                 for source,data in [('ENSEMBLE',body),('AWC_METAR',obs)]]
            p.update(event=e,asof=stamp(at),model_received=received,
                     model_request=ids[0],observation_request=ids[1])
            self.db.execute('INSERT INTO i_predictions VALUES(?,?,?,?)',(key,eid,stamp(at),dump(p)))
        return p

    def resolve(self, known, winner='mid'):
        e=event(self.day)
        raw={'markets':[{'id':b['id'],'closed':True,'resolutionStatus':'resolved',
                         'outcomes':['Yes','No'],'outcomePrices':[1,0] if b['id']==winner else [0,1]}
                        for b in e['bins']]}
        with self.db:
            self.db.execute('INSERT INTO events VALUES(?,?,?,?,?)',('e',self.day,stamp(known),dump(e),dump(raw)))
            self.db.execute('INSERT INTO event_versions(event_id,received,parsed) VALUES(?,?,?)',('e',stamp(known),dump(e)))
            self.db.execute('INSERT INTO results VALUES(?,?,?,?)',('e',winner,stamp(known),1))
            self.db.execute('INSERT INTO truths VALUES(?,?,?,?)',('e',50.,stamp(known),'{}'))

    def test_readonly_and_restart_preserve_forecast(self):
        first=self.add('one',self.at)
        with self.assertRaises(sqlite3.OperationalError):
            self.source.execute('DELETE FROM ledger')
        self.assertEqual(update(self.source,self.lab,lambda:self.at),1)
        before=self.lab.execute('SELECT * FROM forecasts').fetchone()
        self.assertEqual(json.loads(before['baseline']),first['probabilities'])
        self.assertEqual(before['phase'],'live')
        self.lab.close()
        self.lab=open_lab(self.lab_path,self.at+timedelta(hours=5))
        self.assertEqual(update(self.source,self.lab),0)
        self.assertEqual(tuple(before),tuple(self.lab.execute('SELECT * FROM forecasts').fetchone()))
        self.assertEqual(self.db.execute('SELECT count(*) FROM ledger').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM i_orders').fetchone()[0],0)

    def test_unknown_late_and_archived_never_count_as_live(self):
        self.add('archive',self.at-timedelta(minutes=15))
        self.add('late',self.at)
        self.add('live',self.at+timedelta(minutes=15))
        self.add('future',self.at+timedelta(minutes=16),lag=1)
        self.assertEqual(update(self.source,self.lab,lambda:self.at+timedelta(minutes=16)),3)
        self.assertEqual(self.lab.execute('SELECT count(*) FROM skipped').fetchone()[0],1)
        self.assertEqual(dict(self.lab.execute('SELECT source_id,phase FROM forecasts')),
                         {'archive':'archive','late':'late','live':'live'})
        self.assertFalse(scores(self.lab,resolutions(self.source),'live')[0])
        self.resolve(self.at+timedelta(days=1))
        answers=resolutions(self.source)
        self.assertFalse(scores(self.lab,answers,'archive')[0])
        groups,bad=scores(self.lab,answers,'live')
        self.assertEqual(len(groups),1)
        self.assertFalse(bad)
        text=report(self.source,self.lab,self.at+timedelta(days=1))
        self.assertIn('После запуска пар прогнозов 1, рассчитанных дат 1',text)
        self.assertIn('Опоздали 1, пропущено 1',text)
        with self.db:
            self.db.execute("UPDATE results SET winner='low'")
        self.assertFalse(resolutions(self.source))

    def test_time_cutoff_for_training_and_hour_deduplication(self):
        self.add('1',self.at)
        self.add('2',self.at+timedelta(minutes=15))
        known=self.at+timedelta(days=1)
        self.resolve(known)
        self.add('3',known,'2026-12-05','e2')
        self.add('4',known+timedelta(minutes=15),'2026-12-05','e2')
        self.assertEqual(update(self.source,self.lab,lambda:known+timedelta(minutes=16)),4)
        rows={r[0]:json.loads(r[1]) for r in self.lab.execute('SELECT source_id,evidence FROM forecasts')}
        self.assertFalse(rows['3']['training_days'])
        self.assertEqual(rows['4']['training_days'],[self.day])
        self.assertFalse(history(self.lab,{'e':('other',self.day,stamp(known),50.)},
                                 '2026-12-05',known+timedelta(minutes=1),0,12))
        self.assertFalse(history(self.lab,{'e':('same',self.day,stamp(known),50.)},
                                 '2026-12-05',known+timedelta(minutes=1),1,12))

    def test_nws_must_be_available_and_fresh(self):
        def save(value,delay=0,age=1,generated=0):
            with self.db:
                self.db.execute('INSERT INTO forecasts(day,received,issued,generated,model,max_f) VALUES(?,?,?,?,?,?)',
                                (self.day,stamp(self.at+timedelta(seconds=delay)),stamp(self.at-timedelta(hours=age)),
                                 stamp(self.at+timedelta(seconds=generated)),MODEL,value))
        save(90,delay=1)
        save(89,age=7)
        save(88,generated=1)
        self.assertIsNone(nws_at(self.source,self.day,self.at))
        save(50)
        self.assertEqual(nws_at(self.source,self.day,self.at)['max_f'],50.)

    def test_reference_prices_do_not_affect_a_forecast_or_look_ahead(self):
        def book(token,bid,ask,offset):
            t=stamp(self.at+timedelta(seconds=offset))
            payload=dict(asset_id=token,bids=[dict(price=bid,size=5)],asks=[dict(price=ask,size=7)])
            with self.db:
                self.db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body) VALUES(?,?,?,?,?,?)',
                                ('e',token[:-3],token,t,t,dump(payload)))
        self.add('one',self.at)
        book('midyes',.6,.8,-1)
        book('midyes',.3,.4,1)
        book('lowyes',.3,.5,-181)
        book('highyes',.8,.7,-2)
        update(self.source,self.lab,lambda:self.at)
        saved=self.lab.execute('SELECT * FROM forecasts').fetchone()
        self.assertEqual(json.loads(saved['evidence'])['midpoints'],{'mid':.7})
        with self.db:
            self.db.execute('DELETE FROM books')
        with open_lab(':memory:',self.at) as other:
            update(self.source,other,lambda:self.at)
            self.assertEqual(other.execute('SELECT candidate FROM forecasts').fetchone()[0],saved['candidate'])
        other.close()
        self.resolve(self.at+timedelta(days=1))
        text=report(self.source,self.lab,self.at+timedelta(days=1))
        self.assertIn('оценок 1 за 1 дн.',text)
        self.assertIn('рынка 0.09000',text)

    def test_new_rules_and_restarts_do_not_rescore_a_wrong_contract(self):
        self.add('a',self.at)
        update(self.source,self.lab,lambda:self.at)
        self.resolve(self.at+timedelta(days=1))
        changed=event(self.day)
        changed['bins'][1]['hi']=52
        with self.db:
            self.db.execute('UPDATE events SET parsed=?',(dump(changed),))
        group,bad=scores(self.lab,resolutions(self.source),'live')
        self.assertFalse(group)
        self.assertEqual(bad,{'e'})

    def test_hours_do_not_inflate_day_count(self):
        grouped={(0,'day1'):{8:(1.,),9:(1.,)},(0,'day2'):{9:(0.,)}}
        self.assertEqual(average(daily(grouped,0).values()),(.5,))
