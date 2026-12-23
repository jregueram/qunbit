import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

from backend.native_epoch_grants import NativeGrantReader, POLICY, SCHEMA
from backend.qwen_peer import proposal_hash
from paper_trading.native_cutover_preflight import fingerprint,read_snapshot
from paper_trading.native_currency import NativeQuote,FeePolicy,NativeInputError
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_epoch_rehearsal import cash_conversion,install_rehearsal
from paper_trading.native_epoch_execution import NativeEpochExecutor
from paper_trading.v2_market import Book
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW


class JournalGrants(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory=Path(self.temp.name)
        self.journal=self.directory/"qwen-final.sqlite3"
        with closing(sqlite3.connect(self.journal)) as db,db:
            db.executescript("CREATE TABLE decisions(id TEXT PRIMARY KEY,body TEXT);"
                             "CREATE TABLE decision_history(id TEXT,at REAL,body TEXT);")
        self.now=NOW
        self.reader=NativeGrantReader(self.directory,account_scope="owner-fixture",clock=lambda:self.now)
        self.path=self.directory/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path)
        self.source=read_snapshot(self.path)
        cross=Cross()
        self.plan=plan_cutover(self.source,now=NOW,usd_chf=cross,
                              cash_receipt=cash_conversion(self.source,row(),cross,NOW),quotes={})
        install_rehearsal(self.path,self.source,self.plan)
        self.e=NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=self.reader)
        self.p=FeePolicy(D(".001"),D(".01"),D(".0005"),D(".01"))
        self.rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        self.q=NativeQuote("kraken","kraken:XUSD","X","USD",
                           Book(D("4.99"),D("5"),D("100"),D("100"),NOW-1,NOW-1,NOW))
        self.ticket=self.e.quote(self.q,"buy","1",self.p,**self.rules)

    def store(self, mutate=None, mutate_final=None, *, status="timely"):
        key="request01"
        intent=self.ticket["intent"]
        decision=dict(at=NOW,action="pass",market=intent["fill"]["market"],side=intent["fill"]["side"],quantity=intent["fill"]["quantity"],evidence={"book":intent["book"],"expires":intent["expires"]},
                      native_authorization=dict(kind=SCHEMA,account_scope="owner-fixture",intent=intent,
                                                intent_sha256=self.ticket["intent_sha256"],expected_net="0.5"))
        if mutate:mutate(decision)
        digest=proposal_hash(key,decision)
        pending=dict(decision,action="pending",pretrade_required=dict(request_id=key,compute_policy=POLICY,
                                                                      digest=digest))
        with closing(sqlite3.connect(self.journal)) as db,db:
            seq=db.execute("INSERT INTO decision_history VALUES(?,?,?)",(key,NOW,json.dumps(pending))).lastrowid
            final=dict(decision,authority="native_paper_routing",reason="fixture",
                       pretrade_consensus=dict(seq=seq,request_id=key,policy=POLICY,status=status,
                                               proposal_hash=digest,started=NOW,finished=NOW,
                                               expires=intent["expires"]))
            from agents.opportunity_routing import native_only
            final["pretrade_consensus"].update(hp_opinion="PASS",routing_evidence=native_only(key,decision,NOW,digest,"fixture"))
            if mutate_final:mutate_final(final)
            encoded=json.dumps(final)
            db.execute("INSERT INTO decision_history VALUES(?,?,?)",(key,NOW,encoded))
            db.execute("INSERT INTO decisions VALUES(?,?)",(key,encoded))

    def test_journal_to_atomic_rehearsal(self):
        self.store()
        grant=self.reader("request01")
        self.assertEqual(grant["intent_sha256"],self.ticket["intent_sha256"])
        rec=self.e.execute("request01",self.ticket["ticket_id"],self.q,self.p,**self.rules)
        self.assertEqual(rec["fill"]["currency"],"USD")
        self.assertEqual(self.e.execute("request01",self.ticket["ticket_id"],self.q,self.p,**self.rules),rec)
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.source["source_sha256"])

    def test_no_grant(self):
        self.assertIsNone(self.reader("request01"))

    def test_no_legacy_grant(self):
        self.store(lambda d:d.pop("native_authorization"))
        self.assertIsNone(self.reader("request01"))

    def test_wrong_account(self):
        self.store(lambda d:d["native_authorization"].update(account_scope="different"))
        self.assertIsNone(self.reader("request01"))

    def test_invalid_intent_digest(self):
        self.store(lambda d:d["native_authorization"].update(intent_sha256="b"*64))
        self.assertIsNone(self.reader("request01"))

    def test_final_tamper(self):
        self.store(mutate_final=lambda d:d["native_authorization"].update(expected_net="9"))
        self.assertIsNone(self.reader("request01"))

    def test_wrong_sequence(self):
        self.store(mutate_final=lambda d:d["pretrade_consensus"].update(seq=999))
        self.assertIsNone(self.reader("request01"))

    def test_late_grant(self):
        self.store(status="late")
        self.assertIsNone(self.reader("request01"))

    def test_expired_grant(self):
        self.store();self.now=NOW+31
        self.assertIsNone(self.reader("request01"))

    def test_superseded_current_decision(self):
        self.store()
        with closing(sqlite3.connect(self.journal)) as db,db:
            db.execute("UPDATE decisions SET body=? WHERE id=?", (json.dumps({"action":"pending"}),"request01"))
        self.assertIsNone(self.reader("request01"))

    def test_reader_does_not_create_journal(self):
        r=NativeGrantReader(self.directory/"missing",account_scope="owner-fixture",clock=lambda:self.now)
        self.assertIsNone(r("request01"))
        self.assertFalse((self.directory/"missing"/"qwen-final.sqlite3").exists())

    def test_missing_routing_receipt(self):
        self.store(mutate_final=lambda d:d["pretrade_consensus"].pop("routing_evidence"))
        self.assertIsNone(self.reader("request01"))
