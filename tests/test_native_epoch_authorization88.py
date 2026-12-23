import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
from paper_trading.native_currency import NativeQuote,FeePolicy,NativeInputError
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.v2_market import Book
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW


class Producer(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.path=root/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path)
        self.source=read_snapshot(self.path)
        cross=Cross()
        self.plan=plan_cutover(self.source,now=NOW,usd_chf=cross,
                              cash_receipt=cash_conversion(self.source,row(),cross,NOW),quotes={})
        install_rehearsal(self.path,self.source,self.plan)
        self.now=NOW
        self.a=NativeRehearsalAuthority(self.path,account_scope="owner-test",clock=lambda:self.now)
        self.e=self.a.executor
        self.p=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
        self.rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        self.q=NativeQuote("kraken","kraken:XUSD","X","USD",
                           Book(D("4.99"),D("5"),D("100"),D("100"),NOW-1,NOW-1,NOW))
        self.location=root/"validated-fixture";self.location.mkdir()
        # Isolate rule input, not the actual producer or router.
        self.patch=patch("learning.qwen_rules.location",return_value=self.location)
        self.patch.start();self.addCleanup(self.patch.stop)

    def signal(self,t,**overrides):
        f=t["intent"]["fill"]
        return dict(intent_sha256=t["intent_sha256"],currency=f["currency"],market=f["market"],
                    side=f["side"],at=self.now,expires=t["intent"]["expires"],eligible=True,
                    probability="0.8",gain="1",loss="0.2",entry_cost=f["fee"],exit_cost="0.02",**overrides)

    def quote(self,side="buy",qty="1"):
        return self.e.quote(self.q,side,qty,self.p,**self.rules)

    def test_real_producer_and_atomic_fill(self):
        t=self.quote()
        p=self.a.authorize("request01",t["ticket_id"],self.signal(t))
        self.assertEqual(p["decision"]["authority"],"native_paper_routing")
        proof=p["decision"]["pretrade_consensus"]
        self.assertEqual(proof["hp_opinion"],"PASS")
        self.assertTrue(proof["routing_evidence"]["native_only"])
        self.assertEqual(p["grant"]["source_seq"],proof["seq"])
        r=self.e.execute("request01",t["ticket_id"],self.q,self.p,**self.rules)
        self.assertEqual(r["fill"]["currency"],"USD")
        self.assertEqual(self.e.execute("request01",t["ticket_id"],self.q,self.p,**self.rules),r)
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.source["source_sha256"])
        with closing(sqlite3.connect(self.a.reader.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM decision_history WHERE id='request01'").fetchone()[0],2)

    def test_negative_edge_is_wait(self):
        t=self.quote();s=self.signal(t);s["gain"]="0";s["loss"]="1"
        p=self.a.authorize("request01",t["ticket_id"],s)
        self.assertEqual(p["decision"]["action"],"wait")
        self.assertIsNone(p["grant"])
        with self.assertRaisesRegex(NativeInputError,"native_grant_mismatch"):
            self.e.execute("request01",t["ticket_id"],self.q,self.p,**self.rules)

    def test_real_validated_venue_veto(self):
        (self.location/"validated.json").write_text(json.dumps({"paper":{"since":NOW-1,"until":NOW+50,"choice":"kraken"}}))
        t=self.quote();p=self.a.authorize("request01",t["ticket_id"],self.signal(t))
        self.assertEqual(p["decision"]["action"],"wait")
        self.assertIsNone(p["grant"])

    def test_screen_veto(self):
        t=self.quote();s=self.signal(t);s["eligible"]=False
        p=self.a.authorize("request01",t["ticket_id"],s)
        self.assertIsNone(p["grant"])

    def test_signal_identity_mismatch(self):
        t=self.quote();s=self.signal(t);s["currency"]="USDT"
        with self.assertRaisesRegex(NativeInputError,"native_signal_identity"):
            self.a.authorize("request01",t["ticket_id"],s)

    def test_stale_signal(self):
        t=self.quote();s=self.signal(t);self.now=NOW+31
        with self.assertRaisesRegex(NativeInputError,"native_quote_expired_or_used"):
            self.a.authorize("request01",t["ticket_id"],s)

    def test_scope_and_restart_idempotence(self):
        a=NativeRehearsalAuthority(self.path,account_scope="owner-test",clock=lambda:self.now)
        self.assertEqual(a.activation,"already_bound")
        with self.assertRaisesRegex(NativeInputError,"native_account_epoch_conflict"):
            NativeRehearsalAuthority(self.path,account_scope="other",clock=lambda:self.now)

    def test_no_request_recycling(self):
        t=self.quote();self.a.authorize("request01",t["ticket_id"],self.signal(t))
        with self.assertRaisesRegex(NativeInputError,"request_already_journaled"):
            self.a.authorize("request01",t["ticket_id"],self.signal(t))

    def test_real_sell_authorized_after_buy(self):
        t=self.quote();self.a.authorize("request01",t["ticket_id"],self.signal(t))
        self.e.execute("request01",t["ticket_id"],self.q,self.p,**self.rules)
        s=self.quote("sell");self.a.authorize("request02",s["ticket_id"],self.signal(s))
        r=self.e.execute("request02",s["ticket_id"],self.q,self.p,**self.rules)
        self.assertEqual(r["fill"]["side"],"sell")

    def test_fee_understatement_refused(self):
        t=self.quote();s=self.signal(t);s["entry_cost"]="0"
        with self.assertRaisesRegex(NativeInputError,"native_cost_understated"):
            self.a.authorize("request01",t["ticket_id"],s)

    def test_missing_legacy_fence_rejected(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("DROP TRIGGER native_fence_wallet_update")
        with self.assertRaisesRegex(NativeInputError,"legacy_fence_missing"):
            NativeRehearsalAuthority(self.path,account_scope="owner-test",clock=lambda:self.now)
