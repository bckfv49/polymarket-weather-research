import json,tempfile,unittest
from pathlib import Path
from datetime import timedelta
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
        self.assertEqual(self.db.execute('SELECT status FROM v_orders').fetchone()[0],'cancelled')
        self.assertEqual(v.lots(self.db)[0]['qty'],held)
    def test_stale_tape_not_recorded(self):
        raw={'event_type':'last_trade_price','asset_id':'midyes','timestamp':str(int(self.at.timestamp()*1000)),'price':'.1','size':'100','side':'SELL'}
        record(self.db,raw,'one',self.at+timedelta(seconds=20))
        self.assertEqual(self.db.execute('SELECT count(*) FROM v_tape').fetchone()[0],0)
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
