import json
from paper_trading.native_currency import NativeInputError
from paper_trading.native_cutover_preflight import fingerprint
from test_native_epoch_authorization88 import Producer

class TestLifecycle(Producer):
    def terminal(self,t):
        with self.e.transaction() as db:
            return db.execute("SELECT request_id,status,observed_at,receipt_sha,details FROM native_order_terminal WHERE ticket_id=?",(t["ticket_id"],)).fetchone()

    def test_fill_receipt_bound(self):
        t=self.quote()
        p=self.a.authorize("life0001",t["ticket_id"],self.signal(t))
        r=self.e.execute("life0001",t["ticket_id"],self.q,self.p,**self.rules)
        self.assertEqual(self.terminal(t)[:4],("life0001","filled",r["at"],fingerprint(r)))
        with self.e.transaction() as db:
            row=db.execute("SELECT grant_sha,source_seq,proposal_hash FROM native_order_lifecycle WHERE ticket_id=?",(t["ticket_id"],)).fetchone()
        self.assertEqual(row,(fingerprint(p["grant"]),p["grant"]["source_seq"],p["grant"]["proposal_hash"]))
        self.assertEqual(self.e.execute("life0001",t["ticket_id"],self.q,self.p,**self.rules),r)
        self.now+=60
        self.assertEqual(self.e.observe_expired(),0)
        self.assertEqual(self.e.verify()["fills"],1)

    def test_independent_signal_expiry(self):
        t=self.quote()
        s=self.signal(t);s["expires"]=self.now+5
        p=self.a.authorize("life0002",t["ticket_id"],s)
        self.assertIsNotNone(p["grant"])
        self.assertLess(p["grant"]["expires"],t["intent"]["expires"])
        self.now+=6
        self.assertEqual(self.e.observe_expired(),1)
        self.assertEqual(self.e.observe_expired(),0)
        o=self.terminal(t)
        self.assertEqual(o[1],"expired_unfilled_observed")
        self.assertEqual(set(json.loads(o[4])["deadlines_elapsed"]),{"signal","authorization"})
        with self.assertRaises(NativeInputError):
            self.e.execute("life0002",t["ticket_id"],self.q,self.p,**self.rules)
        self.assertEqual(self.e.verify()["fills"],0)

    def test_quote_expiry_without_authorization(self):
        t=self.quote()
        self.now+=31
        self.assertEqual(self.e.observe_expired(),1)
        self.assertIsNone(self.terminal(t)[0])
        self.assertEqual(set(json.loads(self.terminal(t)[4])["deadlines_elapsed"]),{"quote"})

    def test_one_request_per_ticket(self):
        t=self.quote()
        self.a.authorize("life0003",t["ticket_id"],self.signal(t))
        with self.assertRaisesRegex(NativeInputError,"native_lifecycle_binding_conflict"):
            self.a.authorize("life0004",t["ticket_id"],self.signal(t))

    def test_interrupted_authorization_not_invented(self):
        from unittest.mock import patch
        t=self.quote()
        with patch("paper_trading.native_epoch_authorization.await_pretrade",side_effect=RuntimeError("test interruption")):
            with self.assertRaises(RuntimeError):
                self.a.authorize("life0005",t["ticket_id"],self.signal(t))
        self.now+=31
        self.assertEqual(self.e.observe_expired(),1)
        self.assertEqual(json.loads(self.terminal(t)[4])["authorization_status"],"pending")
        self.assertEqual(self.e.verify()["fills"],0)

    def test_corrupt_terminal_rejected(self):
        t=self.quote()
        self.a.authorize("life0006",t["ticket_id"],self.signal(t))
        self.e.execute("life0006",t["ticket_id"],self.q,self.p,**self.rules)
        with self.e.transaction() as db:
            db.execute("UPDATE native_order_terminal SET receipt_sha='invalid'")
        with self.assertRaisesRegex(NativeInputError,"native_lifecycle_fill_mismatch"):
            self.e.verify()

    def test_expiry_during_pretrade_keeps_original_observation(self):
        from unittest.mock import patch
        from paper_trading.native_epoch_authorization import await_pretrade
        t=self.quote()
        def late(*args,**kwargs):
            self.now+=31
            self.assertEqual(self.e.observe_expired(),1)
            return await_pretrade(*args,**kwargs)
        with patch("paper_trading.native_epoch_authorization.await_pretrade",side_effect=late):
            p=self.a.authorize("life0007",t["ticket_id"],self.signal(t))
        self.assertIsNone(p["grant"])
        o=self.terminal(t)
        self.assertEqual(json.loads(o[4])["authorization_status"],"pending")
        with self.e.transaction() as db:
            r=db.execute("SELECT request_id,decision_sha FROM native_order_late_decisions").fetchone()
        self.assertEqual(r,("life0007",fingerprint(p["decision"])))
        self.assertEqual(self.e.verify()["fills"],0)

    def test_signal_lifetime_longer_than_quote_not_authorization(self):
        t=self.quote();s=self.signal(t);s["expires"]=self.now+90
        p=self.a.authorize("life0008",t["ticket_id"],s)
        self.assertEqual(p["grant"]["expires"],t["intent"]["expires"])
        self.now+=31
        self.assertEqual(self.e.observe_expired(),1)
        self.assertEqual(set(json.loads(self.terminal(t)[4])["deadlines_elapsed"]),{"quote","authorization"})
        self.assertEqual(self.e.verify()["fills"],0)
