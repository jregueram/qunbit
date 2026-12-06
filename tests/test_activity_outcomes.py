"""Offline regression for persisted execution evidence, IDs, incomplete reads and pages."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.activity_outcomes import detail, resolve_page


def decision(key, seq, route="extended"):
    return dict(at=10, action="pass", side="buy", quantity="0.2",
                evidence=dict(route=route, gross_chf_cents=299, fee_chf_cents=2),
                pretrade_consensus=dict(request_id=key, proposal_hash=f"{seq:064x}", seq=seq,
                                        finished=15, expires=40))


class ActivityExecution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.market = self.path/"paper_v2.sqlite3"
        self.attempt = self.path/"universe-strategy.sqlite3"
        self.journal = self.path/"qwen-final.sqlite3"
        self.run_sql(self.market,"CREATE TABLE market_fills(request_id,origin,at,receipt)")
        self.run_sql(self.market,"CREATE TABLE fills(id INTEGER PRIMARY KEY,cycle,asset,side,units,price,gross,fee,at,book_key)")
        self.run_sql(self.attempt,"CREATE TABLE attempts(id,status,receipt)")
        self.run_sql(self.journal,"CREATE TABLE decision_history(id,at,body)")
        self.key = "auto-fixture"
        self.first, self.second = [decision(self.key, n) for n in (4, 5)]

    @staticmethod
    def run_sql(path, sql, params=()):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(sql, params)

    def fill(self, source, origin="automatic", wrapped=False):
        record = dict(committee=dict(qwen_final=source))
        if wrapped:
            record = dict(quantum=record)
        record["at"] = 20
        self.run_sql(self.market,"INSERT INTO market_fills VALUES(?,?,?,?)",(self.key,origin,20,json.dumps(record)))

    def reject(self, source):
        record = dict(qwen_final=source,execution_rejection=dict(at=21,reason="Precio fuera de la tolerancia."))
        self.run_sql(self.attempt,"INSERT INTO attempts VALUES(?,?,?)",(self.key,"rejected",json.dumps(record)))

    def read(self, *sources, now=80):
        return resolve_page(self.path, [(s["pretrade_consensus"]["request_id"],s) for s in sources], now)

    def test_same_id_different_revision_paginated_read(self):
        self.fill(self.second,wrapped=True)
        self.assertEqual([x["state"] for x in self.read(self.first,self.second)], ["expired","filled"])
        self.assertEqual(self.read(self.first)[0]["state"],"expired")
        self.assertEqual(self.read(self.second)[0]["receipt_id"],"market-1")
        self.assertEqual(self.read(self.first,now=19)[0]["state"],"unknown")

    def test_stored_failure_and_commit_supremacy_after_restart(self):
        self.reject(self.first)
        self.assertEqual(self.read(self.first)[0],{"state":"rejected","reason":"Precio fuera de la tolerancia.","at":21})
        self.fill(self.first)
        self.assertEqual(self.read(self.first)[0]["state"],"filled")

    def test_historical_rejection_survives_replacement_of_same_attempt(self):
        self.run_sql(self.attempt,"CREATE TABLE opportunity_outcomes(request_id,seq,proposal_hash,at,state,reason,PRIMARY KEY(request_id,seq,proposal_hash))")
        self.run_sql(self.attempt,"INSERT INTO opportunity_outcomes VALUES(?,?,?,?,?,?)",
                     (self.key,4,self.first["pretrade_consensus"]["proposal_hash"],19,"rejected","Marcador de revisión anterior."))
        self.fill(self.second)
        states=self.read(self.first,self.second)
        self.assertEqual([s["state"] for s in states],["rejected","filled"])
        self.assertIn("anterior",states[0]["reason"])
        self.fill(self.first)
        self.assertEqual(self.read(self.first)[0]["state"],"filled")

    def test_temporary_requote_from_exact_review(self):
        self.run_sql(self.attempt,"CREATE TABLE opportunity_outcomes(request_id,seq,proposal_hash,at,state,reason)")
        self.run_sql(self.attempt,"INSERT INTO opportunity_outcomes VALUES(?,?,?,?,?,?)",
                     (self.key,4,self.first["pretrade_consensus"]["proposal_hash"],19,"requote","Precio anterior fuera de vigencia."))
        self.assertEqual(self.read(self.first,self.second)[0]["state"],"requote")
        self.assertIn("cotización",detail(self.read(self.first)[0]))
        self.assertEqual(self.read(self.second)[0]["state"],"expired")

    def test_manual_duplicate_or_foreign_grant_never_counts(self):
        self.fill(self.first,"manual")
        body = decision("another-id",4)
        self.fill(body)
        self.assertEqual(self.read(self.first)[0]["state"],"expired")

    def test_mismatched_hash_even_with_same_seq(self):
        bad = decision(self.key,4)
        bad["pretrade_consensus"]["proposal_hash"] = "e"*64
        self.fill(bad)
        self.assertEqual(self.read(self.first)[0]["state"],"expired")

    def test_contended_ledger_does_not_turn_actual_fill_into_expiration(self):
        self.fill(self.first)
        self.reject(self.first)
        with closing(sqlite3.connect(self.market)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.read(self.first)[0]["state"],"unknown")
        self.assertEqual(self.read(self.first)[0]["state"],"filled")

    def test_missing_attempt_table_does_not_imply_expiration(self):
        self.run_sql(self.attempt,"DROP TABLE attempts")
        self.assertEqual(self.read(self.first)[0]["state"],"unknown")
        self.fill(self.first)
        self.assertEqual(self.read(self.first)[0]["state"],"filled")

    def test_core_uses_commit_time_and_amounts_in_addition_to_tuple(self):
        key = "core/BTC/7/buy/proposal"
        submitted = decision(key,32,route="core")
        final = dict(submitted, proposed_at=submitted["at"], at=28)
        self.run_sql(self.journal,"INSERT INTO decision_history VALUES(?,?,?)",("core/BTC/7/buy",28,json.dumps(final)))
        self.run_sql(self.market,"INSERT INTO fills VALUES(1,7,'BTC','buy',20000000,'0.1',299,2,27,'book')")
        self.assertNotEqual(self.read(submitted)[0]["state"],"filled")
        self.run_sql(self.market,"UPDATE fills SET at=28, gross=399")
        self.assertNotEqual(self.read(submitted)[0]["state"],"filled")
        self.run_sql(self.market,"UPDATE fills SET gross=299")
        self.assertEqual(self.read(submitted)[0],{"state":"filled","receipt_id":"wallet-1","at":28})
        wrong = decision(key,33,route="core")
        self.assertNotEqual(self.read(wrong)[0]["state"],"filled")

    def test_conflicting_multiple_fills_are_not_attributed_as_one(self):
        self.fill(self.first)
        self.fill(self.first)
        self.assertEqual(self.read(self.first)[0]["state"],"unknown")

    def test_late_showing_never_promises_a_future_operation(self):
        self.assertIn("Venció",detail(self.read(self.first)[0]))
        self.assertNotIn("todavía",detail(self.read(self.first, now=20)[0]))


if __name__ == "__main__":
    unittest.main()
