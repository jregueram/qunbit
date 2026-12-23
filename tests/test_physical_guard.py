import unittest
from backend.physical_guard import contrast
from backend.qwen_peer import await_pretrade
from tempfile import TemporaryDirectory

def sample():
    row=dict(job_id="fixture",backend="test",instrument="mexc:TEST",side="buy",input_hash="abc",
             received=9,expires=20,target_pct=5,provider="fixture")
    return dict(at=10,quantity="4",market=row["instrument"],side="buy",action="pass",physical=[row],
                native_authorization=dict(account_scope="owner"),evidence=dict(
                    expires=21,signal_expires=22,route="native_epoch_rehearsal",
                    native_forecast=dict(allocation_trace=dict(effective_target=.25)),
                    quantum_review=dict(input_hash="abc",status="disagree",policy="physical-buy-ceiling-v1",
                                        target_pct=25,physical_bound_pct=5,expires=20)))

class Guard(unittest.TestCase):
    def test_boundaries(self):
        for k,v in dict(received=11,expires=19,input_hash="other",instrument="other",job_id="",side="sell",target_pct=30).items():
            d=sample()
            d["physical"][0][k]=v
            self.assertIsNone(contrast(d,12))
        for k,v in dict(action="wait",side="sell",physical=[]).items():
            d=sample()
            d[k]=v
            self.assertIsNone(contrast(d,12))
        for t in (9,20,21):
            self.assertIsNone(contrast(sample(),t))
        self.assertEqual(contrast(sample(),19)["authorized_qty"],"0")

    def test_paired(self):
        for physical in (True,False):
            with TemporaryDirectory() as tmp:
                d=sample()
                if not physical:
                    d["physical"]=[]
                    del d["evidence"]["quantum_review"]
                result=await_pretrade(tmp,"fixture",d,lambda:12)
                self.assertEqual(result["action"],"wait" if physical else "pass",result)
                if physical:
                    self.assertEqual(result["pretrade_consensus"]["physical_comparison"]["without_qpu"],"pass")

    def test_receipt_requires_closed_unfilled_ticket(self):
        from backend.station import first_effect,fingerprint
        from pathlib import Path
        import sqlite3
        with TemporaryDirectory() as tmp:
            d=await_pretrade(tmp,"fixture",sample(),lambda:12)
            with sqlite3.connect(Path(tmp)/"paper_v2.sqlite3") as db:
                db.executescript("""
                CREATE TABLE native_order_lifecycle(ticket_id,request_id,decision_sha,authorization_status,
                    authorization_observed_at,signal_expires,quote_expires);
                CREATE TABLE native_order_terminal(ticket_id,status);
                CREATE TABLE native_order_fills(ticket_id);
                """)
                db.execute("INSERT INTO native_order_lifecycle VALUES(1,'fixture',?,'no_verified_grant_observed',13,22,21)",(fingerprint(d),))
                db.commit()
                self.assertIsNone(first_effect(tmp,0))
                db.execute("INSERT INTO native_order_terminal VALUES(1,'expired_unfilled_observed')")
                db.commit()
                self.assertEqual(first_effect(tmp,0)["comparison"]["proposed_qty"],"4")
                db.execute("INSERT INTO native_order_fills VALUES(1)")
                db.commit()
                self.assertIsNone(first_effect(tmp,0))
            db.close()
