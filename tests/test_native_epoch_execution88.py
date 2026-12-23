import unittest,tempfile,sqlite3
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
from paper_trading.native_currency import NativeQuote,FeePolicy,NativeInputError
from paper_trading.native_epoch_execution import NativeEpochExecutor
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.v2_market import Book
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW
class NativeExecution(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"cutover-rehearsal88"/"paper_v2.sqlite3";fixture(self.path)
        self.source=read_snapshot(self.path)
        cross=Cross();cash=cash_conversion(self.source,row(),cross,NOW)
        self.plan=plan_cutover(self.source,now=NOW,usd_chf=cross,cash_receipt=cash,quotes={})
        install_rehearsal(self.path,self.source,self.plan)
        self.now=NOW;self.grants={}
        self.e=NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=self.grants.get)
        self.p=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
        self.rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        self.q=NativeQuote("kraken","kraken:XUSD","X","USD",Book(D("4.99"),D("5"),D("100"),D("100"),NOW-1,NOW-1,NOW))
    def ticket(self,request="request01",side="buy",quantity="1"):
        t=self.e.quote(self.q,side,quantity,self.p,**self.rules)
        f=t["intent"]["fill"]
        self.grants[request]=dict(approved=True,intent_sha256=t["intent_sha256"],epoch_sha256=t["intent"]["epoch_sha256"],
            currency=f["currency"],venue=f["venue"],market=f["market"],side=side,quantity=f["quantity"],issued=self.now,
            expires=self.now+20,max_gross=f["gross"],max_fee=f["fee"],expected_net="0.5")
        return t["ticket_id"]
    def execute(self,t,request="request01",q=None):
        return self.e.execute(request,t,q or self.q,self.p,**self.rules)
    def balances(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("select amount from native_cash").fetchall(),db.execute("select units from native_positions").fetchall(),db.execute("select count(*) from native_order_fills").fetchone()[0]
    def test_fill_replay_and_original_history(self):
        t=self.ticket();r=self.execute(t);b=self.balances()
        self.assertEqual(self.execute(t),r);self.assertEqual(self.balances(),b)
        self.assertEqual(b[1],[(100000000,)]);self.assertEqual(b[2],1)
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.source["source_sha256"])
    def test_legacy_grant_denied(self):
        t=self.ticket();self.grants["request01"]["currency"]="CHF";before=self.balances()
        with self.assertRaisesRegex(NativeInputError,"native_grant_mismatch"):self.execute(t)
        self.assertEqual(self.balances(),before)
    def test_expired_grant_denied(self):
        t=self.ticket();self.now+=21
        with self.assertRaisesRegex(NativeInputError,"native_grant_expired"):self.execute(t)
    def test_requote_denied(self):
        t=self.ticket();q=NativeQuote("kraken","kraken:XUSD","X","USD",Book(D("5"),D("5.01"),D("100"),D("100"),NOW-1,NOW-1,NOW))
        with self.assertRaisesRegex(NativeInputError,"native_requote"):self.execute(t,q=q)
    def test_no_cross_venue_cash(self):
        self.q=NativeQuote("gate","gate:X_USDT","X","USDT",self.q.book)
        t=self.ticket()
        with self.assertRaisesRegex(NativeInputError,"native_funds"):self.execute(t)
    def test_sell_native_no_fx(self):
        self.execute(self.ticket());t=self.ticket("request02",side="sell")
        r=self.execute(t,"request02");self.assertEqual(r["fill"]["currency"],"USD");self.assertEqual(self.balances()[1],[])
    def test_duplicate_ticket_denied(self):
        t=self.ticket();self.execute(t);self.grants["request02"]=self.grants["request01"]
        with self.assertRaisesRegex(NativeInputError,"native_quote_expired_or_used"):self.execute(t,"request02")
    def test_no_unapproved_order(self):
        t=self.ticket();self.grants.clear()
        with self.assertRaisesRegex(NativeInputError,"native_grant_mismatch"):self.execute(t)

    def test_restart_reconciles_every_fill(self):
        self.execute(self.ticket())
        again=NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=self.grants.get)
        self.assertEqual(again.verify()["fills"],1)

    def test_restart_rejects_cash_corruption(self):
        self.execute(self.ticket())
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("UPDATE native_cash SET amount='999'")
        with self.assertRaisesRegex(NativeInputError,"native_cash_replay_mismatch"):
            NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=self.grants.get)

    def test_restart_rejects_inventory_corruption(self):
        self.execute(self.ticket())
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("UPDATE native_positions SET units=units+1")
        with self.assertRaisesRegex(NativeInputError,"native_positions_replay_mismatch"):self.e.verify()

    def test_restart_rejects_depth_corruption(self):
        self.execute(self.ticket())
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("UPDATE native_depth_usage SET spent='0'")
        with self.assertRaisesRegex(NativeInputError,"native_depth_replay_mismatch"):self.e.verify()

    def test_restart_rejects_receipt_corruption(self):
        self.execute(self.ticket())
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("UPDATE native_order_fills SET digest=?",("0"*64,))
        with self.assertRaisesRegex(NativeInputError,"native_receipt_mismatch"):self.e.verify()

    def test_restart_rejects_orphan_consumed_ticket(self):
        t=self.ticket()
        with closing(sqlite3.connect(self.path)) as db,db:db.execute("UPDATE native_order_tickets SET used=1 WHERE id=?",(t,))
        with self.assertRaisesRegex(NativeInputError,"native_orphan_consumed_ticket"):self.e.verify()

    def test_sell_improvement_preserves_authorized_minimum_net(self):
        self.execute(self.ticket());t=self.ticket("request02",side="sell")
        q=NativeQuote("kraken","kraken:XUSD","X","USD",Book(D("5.02"),D("5.03"),D("100"),D("100"),NOW-1,NOW-1,NOW))
        rec=self.execute(t,"request02",q=q)
        self.assertGreater(D(rec["fill"]["gross"]),D(self.grants["request02"]["max_gross"]))
        self.assertEqual(self.e.verify()["fills"],2)
        self.assertEqual(self.balances()[1],[])


    def test_cutover_retry_after_real_native_fill(self):
        self.execute(self.ticket())
        before=self.balances()
        self.assertEqual(install_rehearsal(self.path,self.source,self.plan),"already_rehearsed")
        self.assertEqual(self.balances(),before)
        self.assertEqual(self.e.verify()["fills"],1)

    def test_tampered_source_receipt_blocks_restart(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE native_epoch SET source_json='{}'")
        with self.assertRaisesRegex(NativeInputError,"native_source_receipt_mismatch"):
            NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=self.grants.get)

    def test_instrument_marks_fenced(self):
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO market_instruments VALUES('x','gate:X','X')")

    def test_replaced_trigger_blocks_restart(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("DROP TRIGGER native_fence_wallet_update")
            db.execute("CREATE TRIGGER native_fence_wallet_update BEFORE UPDATE ON wallet BEGIN SELECT 1; END")
        with self.assertRaisesRegex(NativeInputError,"legacy_fence_missing_or_changed"):
            self.e.verify()
