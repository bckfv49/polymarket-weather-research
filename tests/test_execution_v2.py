import json,tempfile,unittest
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch
from weatherbot.intraday import open_db
from weatherbot.core import now,stamp,dump
from weatherbot.storage import balance,meta
from weatherbot import execution_v2 as v
from weatherbot.market_stream import record
from test_bot import event

class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.at=now()
        self.cfg={'database':str(Path(self.tmp.name)/'test.sqlite3'),'initial_balance':1000.,'event_budget':10.,'timezone':'America/New_York','execution_v2':True}
        self.db=open_db(self.cfg);self.e=event(self.at.date().isoformat());self.b=self.e['bins'][1]
        with self.db:self.db.execute('INSERT INTO events VALUES(?,?,?,?,?)',('e',self.e['day'],stamp(self.at),dump(self.e),'{}'))
        self.heartbeat(0);self.wsbook(0)
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def heartbeat(self,seconds,generation='one'):
        meta(self.db,'v_feed',dump({'connected':True,'time':stamp(self.at+timedelta(seconds=seconds)),'generation':generation}))
    def wsbook(self,seconds,ask=.25,bid=.2,size=10):
        t=self.at+timedelta(seconds=seconds)
        raw={'event_type':'book','asset_id':'midyes','timestamp':str(int(t.timestamp()*1000)),
             'bids':[{'price':str(bid),'size':str(size)}],'asks':[{'price':str(ask),'size':'100'}]}
        record(self.db,raw,'one',t,{})
    def order(self,action='BUY',qty=20,price=.21,extra=None):
        return v.submit(self.db,self.cfg,self.e,self.b,'YES','midyes',action,price,qty,self.at,stamp(self.at),'TEST',extra)
    def activate(self):
        self.heartbeat(31);self.wsbook(31)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=31))
    def trade(self,seconds=32,price=.20,qty=20,side='SELL',generation='one'):
        t=self.at+timedelta(seconds=seconds)
        raw={'event_type':'last_trade_price','asset_id':'midyes','timestamp':str(int(t.timestamp()*1000)),
             'price':str(price),'size':str(qty),'side':side,'transaction_hash':str(seconds)}
        record(self.db,raw,generation,t)
        self.heartbeat(seconds,generation)
        return raw
    def lot(self,qty=20,cost=4,side='YES',token='midyes'):
        with self.db:
            self.db.execute('INSERT INTO v_lots VALUES(?,?,?,?,?,?,?,?,?,?,?)',('seed'+token,'e','mid',token,side,stamp(self.at),qty,cost,qty,cost,'same'))
            self.db.execute('INSERT INTO ledger VALUES(?,?,?,?)',('seed'+token,stamp(self.at),-cost,'test seed'))
    def rest(self,seconds=31,token='midyes',bid=.5,ask=.6,size=100):
        t=self.at+timedelta(seconds=seconds)
        with self.db:self.db.execute('INSERT INTO books(event_id,market_id,token,received,source_time,body,request_id) VALUES(?,?,?,?,?,?,?)',('e','mid',token,stamp(t),stamp(t),dump({'bids':[{'price':bid,'size':size}],'asks':[{'price':ask,'size':size}]}),0))
    def test_depth_history(self):
        self.wsbook(1);self.wsbook(2,bid=.19)
        self.assertEqual(self.db.execute('select count(*) from v_depth').fetchone()[0],2)

    def test_scoring_discloses_days_without_complete_market_prices(self):
        raw={'markets':[{'closed':True,'resolutionStatus':'resolved','id':b['id'],
                        'outcomes':['Yes','No'],'outcomePrices':[1,0] if b is self.b else [0,1]}
                        for b in self.e['bins']]}
        payload=dict(event=self.e,reason='test',probabilities=dict(low=.2,mid=.6,high=.2))
        with self.db:
            self.db.execute('UPDATE events SET raw=?',(dump(raw),))
            self.db.execute('INSERT INTO results VALUES(?,?,?,?)',('e','mid',stamp(self.at+timedelta(days=2)),0))
            self.db.execute('INSERT INTO i_predictions VALUES(?,?,?,?)',('one','e',stamp(self.at),dump(payload)))
        result=v.report(self.db,self.cfg)
        self.assertIn('с полными ценами рынка 0 из 1',result)
        self.assertIn('Завершённых сравнений пока нет',result)

    def test_parallel_activation_cannot_straddle_boundary(self):
        from weatherbot.parallel import Shadow,start,tick_both
        start(self.db)
        shadow=Shadow(self.db)
        cfg={**self.cfg,'parallel_v3':True}
        self.assertTrue(self.order())
        self.assertTrue(v.submit(shadow,{**cfg,'paired_execution':True},self.e,self.b,
                                 'YES','midyes','BUY',.21,20,self.at,stamp(self.at),'TEST'))
        self.heartbeat(29)
        self.wsbook(29)
        def activation():
            return [json.loads(v.active(account)[0]['payload']).get('activated')
                    for account in (self.db,shadow)]
        before=self.at+timedelta(seconds=29.999)
        after=self.at+timedelta(seconds=30.001)
        with patch.object(v,'now',side_effect=[before,after,after,after]):
            tick_both(self.db,cfg,False)
        self.assertEqual(activation(),[None,None])
        with patch.object(v,'now',return_value=after):
            tick_both(self.db,cfg,False)
        self.assertEqual(activation(),[stamp(after),stamp(after)])

    def test_one_error_rolls_back_both_accounts_for_replay(self):
        from weatherbot.parallel import Shadow,start,tick_both
        start(self.db)
        shadow=Shadow(self.db)
        cfg={**self.cfg,'parallel_v3':True}
        self.assertTrue(self.order())
        self.assertTrue(v.submit(shadow,{**cfg,'paired_execution':True},self.e,self.b,
                                 'YES','midyes','BUY',.21,20,self.at,stamp(self.at),'TEST'))
        self.heartbeat(31)
        self.wsbook(31)
        with patch.object(v,'now',return_value=self.at+timedelta(seconds=31)):
            tick_both(self.db,cfg,False)
        self.trade(seconds=32,qty=20)
        with patch.object(v,'now',return_value=self.at+timedelta(seconds=33)):
            with patch.object(v,'paired_volume',side_effect=RuntimeError('test failure')):
                with self.assertRaises(RuntimeError):
                    tick_both(self.db,cfg,False)
            for account in (self.db,shadow):
                self.assertEqual(balance(account),1000)
                self.assertEqual(v.active(account)[0]['filled'],0)
            tick_both(self.db,cfg,False)
            tick_both(self.db,cfg,False)
            for account in (self.db,shadow):
                self.assertEqual(v.active(account)[0]['filled'],5)
                self.assertAlmostEqual(balance(account),998.95)
                v.audit(account)

    def test_quote_checks_age_from_exchange_timestamp(self):
        self.rest(seconds=0)
        with self.db:
            self.db.execute('UPDATE books SET source_time=?',(stamp(self.at-timedelta(seconds=150)),))
        self.assertIsNone(v.quote(self.db,'midyes',self.at+timedelta(seconds=40)))

    def test_parallel_queue_and_restart(self):
        from weatherbot.parallel import Shadow,start,summary,tick_both
        start(self.db)
        shadow=Shadow(self.db)
        cfg={**self.cfg,'parallel_v3':True}
        self.at=now()
        self.heartbeat(0);self.wsbook(0)
        self.order(price=.2)
        v.submit(shadow,{**cfg,'paired_execution':True},self.e,self.b,'YES','midyes','BUY',.2,20,self.at,stamp(self.at),'TEST')
        self.heartbeat(31);self.wsbook(31)
        def step(second):
            with patch.object(v,'now',return_value=self.at+timedelta(seconds=second)):
                tick_both(self.db,cfg,False)
        step(31)
        self.trade(price=.2,qty=8)
        step(33)
        self.assertAlmostEqual(v.active(shadow)[0]['queue'],2)
        self.assertEqual(balance(self.db),1000)
        self.trade(seconds=34,price=.2,qty=10)
        step(35)
        self.assertAlmostEqual(balance(shadow),999.6)
        self.assertEqual(balance(self.db),1000)
        self.db.close();self.db=open_db(cfg)
        self.assertAlmostEqual(balance(Shadow(self.db)),999.6)
        self.assertIn('V3 | заявок 1',summary(self.db))
        self.assertIn('частично, остаток ожидает',summary(self.db))
        self.heartbeat(600)
        with self.db:
            self.db.execute('UPDATE events SET received=?',(stamp(self.at+timedelta(seconds=590)),))
        step(601)
        result=summary(self.db)
        self.assertIn('частично на $0.40, срок остатка истёк',result)
        self.assertIn('с исполнением V2 0, V3 1',result)
        self.assertAlmostEqual(balance(Shadow(self.db)),999.6)

    def test_comparison_checks_actual_time_not_only_slot(self):
        from weatherbot.parallel import Shadow,start,summary
        start(self.db)
        self.at=now()
        self.assertTrue(self.order())
        self.assertTrue(v.submit(Shadow(self.db),{**self.cfg,'paired_execution':True},
                                self.e,self.b,'YES','midyes','BUY',.21,20,self.at,stamp(self.at),'TEST'))
        self.assertIn('совпали по рынку, времени и цене 1',summary(self.db))
        with self.db:
            self.db.execute('UPDATE v_orders SET created=?',(stamp(self.at+timedelta(seconds=10)),))
        self.assertIn('совпали по рынку, времени и цене 0',summary(self.db))

    def test_paired_without_hash_does_not_add_both_legs(self):
        self.cfg['paired_execution']=True
        self.order();self.activate()
        for sec,asset,side,price,qty,total in [
                (32,self.b['no'],'BUY',.8,20,5),
                (34,'midyes','SELL',.2,20,5),
                (36,'midyes','SELL',.2,8,7)]:
            t=self.at+timedelta(seconds=sec)
            record(self.db,dict(event_type='last_trade_price',asset_id=asset,
                timestamp=int(t.timestamp()*1000),side=side,price=price,size=qty,
                transaction_hash=''),'one',t)
            self.heartbeat(sec)
            v.tick(self.db,self.cfg,t)
            self.assertAlmostEqual(v.lots(self.db)[0]['qty'],total)
        v.audit(self.db)

    def test_parallel_submission_uses_frozen_websocket_data(self):
        from weatherbot.parallel import Shadow,start
        start(self.db)
        at, market=v.market_snapshot(self.db)
        self.assertTrue(v.submit(self.db,self.cfg,self.e,self.b,'YES','midyes',
                                 'BUY',.21,20,at,stamp(self.at),'TEST',market=market))
        self.heartbeat(1)
        self.wsbook(1,ask=.21)
        shadow=Shadow(self.db)
        self.assertIsNone(v.quote(shadow,'midyes',at,ws=True))
        cfg={**self.cfg,'paired_execution':True}
        self.assertTrue(v.submit(shadow,cfg,self.e,self.b,'YES','midyes',
                                 'BUY',.21,20,at,stamp(self.at),'TEST',market=market))
        self.assertEqual(v.active(self.db)[0]['id'],v.active(shadow)[0]['id'])
        self.assertEqual(json.loads(v.active(shadow)[0]['payload'])['generation'],'one')

    def test_paired_requires_valid_evidence(self):
        self.cfg['paired_execution']=True
        self.order();self.activate()
        for sec,source,tx,generation in [(32,30.5,'late','one'),(34,34,'old','old')]:
            t=self.at+timedelta(seconds=sec)
            record(self.db,dict(event_type='last_trade_price',asset_id=self.b['no'],
                timestamp=int((self.at+timedelta(seconds=source)).timestamp()*1000),
                side='BUY',price=.79,size=20,transaction_hash=tx),generation,t)
        self.heartbeat(35)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=35))
        self.assertEqual(balance(self.db),1000)
        self.assertEqual(len(v.active(self.db)),1)

    def test_parallel_copy_and_paired_touch(self):
        from weatherbot.parallel import Shadow,start,summary
        self.lot(token='held')
        start(self.db)
        shadow=Shadow(self.db)
        self.assertEqual(balance(self.db),balance(shadow))
        self.assertEqual(len(v.lots(shadow)),1)
        self.at=now()
        self.heartbeat(0);self.wsbook(0)
        cfg={**self.cfg,'paired_execution':True}
        self.assertTrue(v.submit(shadow,cfg,self.e,self.b,'YES','midyes','BUY',.21,20,self.at,stamp(self.at),'TEST'))
        self.heartbeat(31);self.wsbook(31)
        v.tick(shadow,cfg,self.at+timedelta(seconds=31))
        t=self.at+timedelta(seconds=32)
        record(self.db,dict(event_type='last_trade_price',asset_id=self.b['no'],
            timestamp=int(t.timestamp()*1000),side='BUY',price=.79,size=20,transaction_hash='same'),'one',t)
        v.tick(shadow,cfg,t)
        self.assertEqual(v.active(shadow)[0]['filled'],5)
        self.assertEqual(len(v.active(self.db)),0)
        self.assertIn('исход 1, точно по лимиту 1',summary(self.db))
        v.audit(shadow)

    def test_paired_trade_and_dedup(self):
        self.cfg['paired_execution']=True
        self.order();self.activate()
        for sec,side,price,tx in [(32,'SELL',.81,'a'),(33,'BUY',.78,'b'),(34,'BUY',.8,'c')]:
            t=self.at+timedelta(seconds=sec)
            record(self.db,dict(event_type='last_trade_price',asset_id=self.b['no'],
                timestamp=int(t.timestamp()*1000),side=side,price=price,size=20,transaction_hash=tx),'one',t)
        self.heartbeat(34)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=35))
        self.assertAlmostEqual(v.lots(self.db)[0]['qty'],5)
        t=self.at+timedelta(seconds=36)
        record(self.db,dict(event_type='last_trade_price',asset_id='midyes',
            timestamp=int(t.timestamp()*1000),side='SELL',price=.2,size=20,transaction_hash='c'),'one',t)
        v.tick(self.db,self.cfg,t)
        self.assertAlmostEqual(v.lots(self.db)[0]['qty'],5)
        v.audit(self.db)

    def test_post_only_rejects_crossing_quote(self):
        self.assertFalse(self.order(price=.25))
    def test_submit_rejects_invalid_price_and_caps_entry(self):
        self.assertFalse(self.order(price=float('nan')))
        self.assertFalse(self.order(price=.2005))
        self.assertTrue(self.order(qty=100))
        self.assertLessEqual(v.reserve(v.active(self.db)[0]),5)
    def test_activation_cross_cancels(self):
        self.order();self.heartbeat(31);self.wsbook(31,ask=.20,bid=.19)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=31))
        self.assertEqual(self.db.execute('SELECT status FROM v_orders').fetchone()[0],'cancelled')
        self.assertEqual(balance(self.db),1000)
    def test_touch_and_wrong_aggressor_never_fill(self):
        self.order();self.activate();self.trade(price=.21,qty=10000)
        self.trade(seconds=33,price=.19,qty=10000,side='BUY')
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=34));self.assertEqual(balance(self.db),1000)
    def test_queue_and_partial_fill_are_durable(self):
        self.order(price=.2);self.activate()
        self.trade(price=.19,qty=8);v.tick(self.db,self.cfg,self.at+timedelta(seconds=33))
        self.assertEqual(balance(self.db),1000)
        self.trade(seconds=34,price=.19,qty=10);v.tick(self.db,self.cfg,self.at+timedelta(seconds=35))
        self.assertAlmostEqual(v.lots(self.db)[0]['qty'],2)
        self.assertAlmostEqual(balance(self.db),999.6)
        self.db.close();self.db=open_db(self.cfg)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=36));self.assertAlmostEqual(balance(self.db),999.6)
        v.audit(self.db)
    def test_duplicate_tape_cannot_spend_twice(self):
        self.order();self.activate();raw=self.trade(qty=20)
        record(self.db,raw,'one',self.at+timedelta(seconds=32))
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=33));cash=balance(self.db)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=34));self.assertEqual(balance(self.db),cash)
        self.assertEqual(self.db.execute('SELECT count(*) FROM v_tape').fetchone()[0],1)
    def test_disconnect_cancels_remaining_not_filled_lot(self):
        self.order();self.activate();self.trade(qty=20);v.tick(self.db,self.cfg,self.at+timedelta(seconds=33))
        held=v.lots(self.db)[0]['qty'];self.heartbeat(34,'two')
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=34))
        self.assertEqual(tuple(self.db.execute('SELECT status,reason FROM v_orders').fetchone()),
                         ('cancelled', 'Лента переподключилась'))
        self.assertEqual(v.lots(self.db)[0]['qty'],held)

    def test_heartbeat_updated_while_loading_orders_does_not_cancel(self):
        self.order()
        self.activate()
        clock = self.at + timedelta(seconds=32)
        read_orders = v.active

        def active_with_heartbeat(db):
            nonlocal clock
            orders = read_orders(db)
            self.heartbeat(33)
            clock = self.at + timedelta(seconds=34)
            return orders

        with patch.object(v, 'now', side_effect=lambda: clock), patch.object(
            v, 'active', side_effect=active_with_heartbeat
        ):
            v.tick(self.db, self.cfg)
        self.assertEqual(self.db.execute('SELECT status FROM v_orders').fetchone()[0], 'pending')

    def test_future_heartbeat_defers_without_filling_or_cancelling(self):
        self.order()
        self.activate()
        self.trade(seconds=32, qty=20)
        self.heartbeat(34)
        v.tick(self.db, self.cfg, self.at + timedelta(seconds=33))
        self.assertEqual(self.db.execute('SELECT status FROM v_orders').fetchone()[0], 'pending')
        self.assertEqual(balance(self.db), 1000)
        v.tick(self.db, self.cfg, self.at + timedelta(seconds=34))
        self.assertLess(balance(self.db), 1000)

    def test_missing_heartbeat_really_expires(self):
        self.order()
        self.activate()
        v.tick(self.db, self.cfg, self.at + timedelta(seconds=57))
        row = self.db.execute('SELECT status,reason FROM v_orders').fetchone()
        self.assertEqual(row['status'], 'cancelled')
        self.assertIn('25', row['reason'])
    def test_stale_tape_not_recorded(self):
        raw={'event_type':'last_trade_price','asset_id':'midyes','timestamp':str(int(self.at.timestamp()*1000)),'price':'.1','size':'100','side':'SELL'}
        record(self.db,raw,'one',self.at+timedelta(seconds=20))
        self.assertEqual(self.db.execute('SELECT count(*) FROM v_tape').fetchone()[0],0)
    def test_final_tick_includes_print_received_before_expiry_only(self):
        self.order()
        self.activate()
        with self.db:
            self.db.execute('UPDATE events SET received=?', (stamp(self.at+timedelta(seconds=590)),))
        self.trade(seconds=599,qty=8)
        self.trade(seconds=600,qty=16)
        self.db.execute("UPDATE v_tape SET time=? WHERE qty=16", (stamp(self.at+timedelta(seconds=599)),))
        self.db.commit()
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=601))
        order=self.db.execute('SELECT status,filled FROM v_orders').fetchone()
        self.assertEqual(tuple(order),('cancelled',2.))
        v.audit(self.db)

    def test_replaced_token_cancels_pending_order(self):
        self.order()
        self.activate()
        self.b['yes']='new-yes'
        with self.db:
            self.db.execute("UPDATE events SET parsed=?",(dump(self.e),))
        self.trade()
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=34))
        self.assertEqual(balance(self.db),1000)
        self.assertFalse(v.active(self.db))

    def test_changed_temperature_bound_cancels_pending_order(self):
        self.order()
        self.activate()
        self.b['hi']=52
        self.e['bins'][2]['lo']=53
        with self.db:
            self.db.execute("UPDATE events SET parsed=?",(dump(self.e),))
        self.trade()
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=34))
        self.assertEqual(balance(self.db),1000)
        self.assertFalse(v.active(self.db))

    def test_unmatched_no_holding_cannot_be_paid_as_winner(self):
        self.lot(side='NO',token='midno')
        self.b['id']='replacement'
        raw={'markets':[{'closed':True,'resolutionStatus':'resolved','id':b['id'],
                        'outcomes':['Yes','No'],'outcomePrices':[1,0] if b is self.b else [0,1]}
                        for b in self.e['bins']]}
        with self.db:
            self.db.execute('UPDATE events SET parsed=?,raw=?',(dump(self.e),dump(raw)))
        v.settle(self.db,self.at)
        self.assertEqual(balance(self.db),996)
        self.assertEqual(len(v.lots(self.db)),1)

    def test_missing_book_is_not_reported_as_price_cross(self):
        self.order()
        self.heartbeat(31)
        with self.db:
            self.db.execute("DELETE FROM v_ws_books")
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=31))
        reason=self.db.execute('SELECT reason FROM v_orders').fetchone()[0]
        self.assertIn('стакан', reason)

    def test_expiry_releases_reservation(self):
        self.order();self.assertLess(v.room(self.db,self.cfg,'e',self.at),10)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=601))
        self.assertEqual(v.room(self.db,self.cfg,'e',self.at),10)
    def test_pause_cancels_pending_exit(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4});self.rest()
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32),paused=True)
        self.assertEqual(v.lots(self.db)[0]['qty'],20)
    def test_partial_sale_then_settlement_no_double_payout(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4});self.rest(size=4)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertAlmostEqual(v.lots(self.db)[0]['qty'],16)
        self.assertAlmostEqual(balance(self.db),997.99)
        self.assertAlmostEqual(v.realized(self.db),1.19)
        raw={'markets':[{'closed':True,'resolutionStatus':'resolved','id':b['id'],'outcomes':['Yes','No'],'outcomePrices':[1,0] if b['id']=='mid' else [0,1]} for b in self.e['bins']]}
        with self.db:self.db.execute('UPDATE events SET raw=?',(dump(raw),))
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=40));cash=balance(self.db)
        self.assertAlmostEqual(cash,1013.99)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=41));self.assertEqual(balance(self.db),cash);v.audit(self.db)
    def test_hedge_merge_returns_cash_once_and_never_naked(self):
        self.lot();extra={'min_net_per_share':.6,'opposite_token':'midno','merge_cost_per_share':.002}
        self.assertFalse(self.order('HEDGE_MERGE',qty=21,price=.3,extra=extra))
        self.assertTrue(self.order('HEDGE_MERGE',qty=10,price=.3,extra=extra));self.rest(token='midno',ask=.3,bid=.29)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32));cash=balance(self.db)
        self.assertAlmostEqual(cash,1002.959)
        self.assertAlmostEqual(v.lots(self.db)[0]['qty'],10)
        self.assertAlmostEqual(v.realized(self.db),4.959)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=33));self.assertEqual(balance(self.db),cash);v.audit(self.db)
    def test_sale_does_not_recycle_event_budget(self):
        self.lot(qty=20,cost=10);self.order('SELL',qty=10,price=.7,extra={'min_net_per_share':.6});self.rest(bid=.7,ask=.8)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(v.room(self.db,self.cfg,'e',self.at+timedelta(seconds=33)),0)
    def test_first_exit_book_not_cherry_picked(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4})
        self.rest(bid=.3);self.rest(seconds=32,bid=.6)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=33));self.assertEqual(balance(self.db),996)
    def test_stream_delta_deletes_normalized_price(self):
        books={};t=self.at
        record(self.db,{'event_type':'book','asset_id':'midyes','timestamp':str(int(t.timestamp()*1000)),'bids':[{'price':'0.20','size':'5'}],'asks':[{'price':'.25','size':'5'}]},'one',t,books)
        record(self.db,{'event_type':'price_change','timestamp':str(int(t.timestamp()*1000)),'price_changes':[{'asset_id':'midyes','side':'BUY','price':'.2','size':'0'}]},'one',t,books)
        self.assertEqual(books['midyes']['bids'],{})

    def test_quiet_market_baseline_allows_subsequent_delta(self):
        state={}
        seed={'event_type':'book','asset_id':'midyes',
              'timestamp':int((self.at-timedelta(seconds=90)).timestamp()*1000),
              'bids':[{'price':'.2','size':'12'}],'asks':[{'price':'.25','size':'15'}]}
        record(self.db,seed,'fresh',self.at,state)
        t=self.at+timedelta(seconds=1)
        record(self.db,{'event_type':'price_change','timestamp':int(t.timestamp()*1000),
            'price_changes':[{'asset_id':'midyes','side':'BUY','price':'.21','size':'5'}]},'fresh',t,state)
        self.heartbeat(1,'fresh')
        quote=v.quote(self.db,'midyes',t,ws=True)
        self.assertIsNotNone(quote)
        self.assertEqual(quote[1:3],(.21,.25))

    def test_obsolete_book_cannot_supply_a_live_quote(self):
        t=self.at
        record(self.db,dict(event_type='book',asset_id='midyes',
               timestamp=int((t-timedelta(seconds=300)).timestamp()*1000),
               bids=[dict(price=.2,size=5)],asks=[dict(price=.25,size=10)]),'stale',t,{})
        self.heartbeat(0,'stale')
        self.assertIsNone(v.quote(self.db,'midyes',t,ws=True))

    def test_migration_preserves_cash_and_imports_exactly_once(self):
        with self.db:
            self.db.execute("DELETE FROM meta WHERE key='execution_v2_migrated'")
            self.db.execute("INSERT INTO i_orders(id,event_id,market_id,token,side,created,status,payload,shares,cost) VALUES(?,?,?,?,?,?,?,?,?,?)",('old','e','mid','midyes','YES',stamp(self.at),'filled',dump({'rules_hash':'same'}),10,3))
            self.db.execute("INSERT INTO ledger VALUES('i-buy:old',?,-3,'old purchase')",(stamp(self.at),))
        v.init(self.db);v.init(self.db)
        self.assertEqual(balance(self.db),997)
        self.assertEqual(len(v.lots(self.db)),1);self.assertEqual(v.lots(self.db)[0]['basis'],3)
        v.audit(self.db)

    def test_missing_inventory_rolls_back_cash_credit(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4});self.rest()
        from unittest.mock import patch
        with patch.object(v,'dispose',side_effect=RuntimeError('simulated crash')):
            with self.assertRaises(RuntimeError):v.tick(self.db,self.cfg,self.at+timedelta(seconds=32))
        self.assertEqual(balance(self.db),996);self.assertEqual(v.lots(self.db)[0]['qty'],20)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=33));v.audit(self.db)

    def test_pending_buys_and_hedges_reserve_cash(self):
        self.lot(qty=20,cost=4)
        with self.db:self.db.execute("INSERT INTO ledger VALUES('withdraw',?,-991,'test')",(stamp(self.at),))
        self.order('HEDGE_MERGE',qty=10,price=.3,extra={'min_net_per_share':.6,'opposite_token':'midno','merge_cost_per_share':.002})
        self.assertAlmostEqual(sum(v.reserve(r) for r in v.active(self.db)),3.021)
        self.assertAlmostEqual(v.room(self.db,self.cfg,'other',self.at),1.979)

    def test_bid_only_exit_does_not_create_two_sided_price(self):
        self.lot()
        self.rest(seconds=0,bid=.9,ask=.91)
        with self.db:
            self.db.execute("UPDATE books SET body=?", (dump({'bids':[{'price':.9,'size':15}],'asks':[]}),))
        self.assertIsNone(v.quote(self.db,'midyes',self.at))
        model={'yes_lower':dict(low=.1,mid=.4,high=.1),'no_lower':dict(low=.4,mid=.3,high=.4)}
        outcome=v.plan(self.db,self.cfg,self.e,model,self.at,stamp(self.at),False)
        self.assertEqual(outcome['reason'],'SELL')
        self.assertIsNone(outcome['market_probabilities'])

    def test_plan_selects_better_covered_exit(self):
        self.lot();self.rest(seconds=0,bid=.6,ask=.65);self.rest(seconds=0,token='midno',bid=.2,ask=.25)
        model={'probabilities':{'low':.3,'mid':.4,'high':.3},'yes_lower':{'low':.2,'mid':.3,'high':.2},'no_lower':{'low':.6,'mid':.5,'high':.6}}
        out=v.plan(self.db,self.cfg,self.e,model,self.at,stamp(self.at),False)
        self.assertIn('HEDGE_MERGE',out['reason'])
        r=self.db.execute('SELECT * FROM v_orders').fetchone();self.assertEqual(r['quantity'],10)
        self.assertEqual(r['action'],'HEDGE_MERGE')

    def test_stale_rules_cancel_exit(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4});self.rest()
        with self.db:self.db.execute('UPDATE events SET received=?',(stamp(self.at-timedelta(hours=1)),))
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32));self.assertEqual(balance(self.db),996)

    def test_realized_losses_halt_entries_after_partial_sale(self):
        self.lot(qty=100,cost=50)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            v.dispose(self.db,'midyes',50,1,self.at,'SELL','loss',{})
            self.db.execute("INSERT INTO ledger VALUES('test-sale',?,1,'test')",(stamp(self.at),))
        self.assertEqual(v.room(self.db,self.cfg,'other',self.at),0)

    def test_report_contains_pending_and_partial_realized(self):
        self.lot();self.order('SELL',qty=10,price=.5,extra={'min_net_per_share':.4});self.rest(size=4)
        v.tick(self.db,self.cfg,self.at+timedelta(seconds=32))
        report=v.report(self.db,self.cfg)
        self.assertIn('$+1.1900',report);self.assertIn('$3.2000',report)

if __name__=='__main__':unittest.main()
