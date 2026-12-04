import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from backend.belenos_decisions import summary


class BelenosPanelTests(unittest.TestCase):
    def test_provider_veto_requires_its_own_backend_and_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(sqlite3.connect(root / "belenos-live.sqlite3")) as live, live:
                live.execute("""CREATE TABLE provider_results(provider,backend,job_id,instrument,side,input_hash,
                             received,expires,quality)""")
                live.execute("""INSERT INTO provider_results VALUES('IQM Resonance','garnet','j','ETH','buy',
                             'h',10,40,?)""", (json.dumps({"accepted": True}),))
            with closing(sqlite3.connect(root / "paper_v2.sqlite3")) as db, db:
                db.execute("""CREATE TABLE provider_qpu_decisions(provider,backend,job_id,instrument,side,
                           input_hash,evaluated,expires,before_qty,after_qty,outcome,order_id)""")
                for provider, backend in (("IQM Resonance","garnet"),("Open Quantum","mock")):
                    db.execute("""INSERT INTO provider_qpu_decisions VALUES(?,?,'j','ETH','buy','h',
                               20,40,'1','0','veto_qpu',NULL)""", (provider, backend))
            self.assertTrue(summary(root, 30, "IQM Resonance")["latest_change"]["changed"])
            self.assertIsNone(summary(root, 30, "Open Quantum")["latest_change"])

    def test_only_attributes_changes_to_a_matching_live_physical_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = sqlite3.connect(root / "belenos-live.sqlite3")
            paper = sqlite3.connect(root / "paper_v2.sqlite3")
            try:
                live.execute("""CREATE TABLE results(job_id,instrument,side,input_hash,
                             received,expires,quality,backend)""")
                paper.execute("""CREATE TABLE belenos_decisions(job_id,instrument,side,input_hash,
                              evaluated,expires,before_qty,after_qty,outcome,order_id)""")
                cases = [
                    ("adjusted", 30, "0.001", "cantidad_reducida", "BTC", 90, True),
                    ("confirmed", 35, "0.002", "misma_cantidad", "BTC", 90, True),
                    ("wrong-input", 40, "0", "veto_belenos", "ETH", 90, True),
                    ("expired", 45, "0", "veto_belenos", "BTC", 45, True),
                    ("failed", 49, "0", "ejecucion_no_confirmada", "BTC", 90, True),
                    ("poor-quality", 51, "0", "veto_belenos", "BTC", 90, False),
                ]
                for job, at, after, outcome, asset, expires, ok in cases:
                    live.execute("INSERT INTO results VALUES(?,?,?,?,?,?,?,?)", (
                        job, asset, "sell", "signal", 20, expires, json.dumps({"accepted":ok}), "qpu:belenos",
                    ))
                    paper.execute("INSERT INTO belenos_decisions VALUES(?,?,?,?,?,?,?,?,?,?)", (
                        job, "BTC", "sell", "signal", at, 90, "0.002", after, outcome, None,
                    ))
                live.commit()
                paper.commit()
                view = summary(root, 100)
                self.assertEqual(view["latest"]["job_id"], "confirmed")
                self.assertEqual(view["latest_change"]["job_id"], "adjusted")
                self.assertEqual(view["latest_change"]["before_qty"], "0.002")
            finally:
                live.close()
                paper.close()
