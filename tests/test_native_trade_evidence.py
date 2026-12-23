import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone

from agents.native_trade_evidence import ROLES, calculate, extract, opinions
from paper_trading.native_cutover_preflight import fingerprint


class NativeTradeEvidenceTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.path = self.root / "paper_v2.sqlite3"
        self.now = datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc).timestamp()
        plan = dict(kind="native_owner_fresh_paper_v1", reference="USD", crypto_reference="USDT",
                    source_sha256="e"*64, cash_mode="paper_usd_on_demand_139", at=self.now-500)
        self.epoch = plan["plan_sha256"] = fingerprint(plan)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                CREATE TABLE native_epoch(id,source_sha,plan_sha,plan_json,state);
                CREATE TABLE native_authority_scope(id,epoch_sha,scope);
                CREATE TABLE native_order_fills(request_id TEXT PRIMARY KEY,ticket_id TEXT UNIQUE,digest,receipt);
            """)
            db.execute("INSERT INTO native_epoch VALUES(1,?,?,?,'operational_paper')",
                       (plan["source_sha256"], self.epoch, json.dumps(plan)))
            db.execute("INSERT INTO native_authority_scope VALUES(1,?,'owner')", (self.epoch,))
        self.state = dict(mode="paper", native_portfolio=dict(epoch_sha256=self.epoch, reference="USD"),
                          orders=[dict(fee_chf=99999)])

    def add(self, key, at, ccy="USD", side="buy", **changes):
        fill = dict(currency=ccy, side=side, gross="11.34", fee="0.03", quantity="2", market="private")
        receipt = dict(kind="native_rehearsal_fill", request_id=key, ticket_id="secret-"+key,
                       epoch_sha256=self.epoch, at=at, fill=fill)
        if ccy == "USDT":
            receipt["usd_conversion"] = dict(mode="paper_usd_on_demand_139", currency="USDT", side=side,
                quantity="11.37" if side == "buy" else "11.31", gross_usd="11.32", fee_usd="0.05",
                delta_usd="-11.37" if side == "buy" else "11.27")
        receipt.update(changes)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO native_order_fills VALUES(?,?,?,?)",
                       (key, "secret-"+key, fingerprint(receipt), json.dumps(receipt)))

    def test_round_trip_and_private_boundary(self):
        self.add("first", self.now-61)
        self.add("second", self.now-48, "USDT")
        self.add("third", self.now-2, "USDT", "sell")
        self.add("excluded", self.now-1, "EUR")
        self.add("future", self.now+1)
        pkt = json.dumps(extract(self.root, self.state, self.now), allow_nan=False)
        for value in ("private", "secret", "first", self.epoch, "99999", "CHF", "EUR"):
            self.assertNotIn(value, pkt)
        rows = calculate(json.loads(pkt))
        self.assertEqual(rows, opinions(self.root, self.state, self.now))
        for role in ROLES:
            self.assertEqual(set(rows[role]), {"summary","metrics","kind","source","status","quality",
                                               "data_at","duration_ms"})
            self.assertEqual(rows[role]["status"], "funcional")
            self.assertTrue(rows[role]["metrics"]["diagnostic_only"])
            self.assertEqual(datetime.fromisoformat(rows[role]["data_at"]).timestamp(), self.now-2)
        a, b, c = (rows[role]["metrics"] for role in ROLES)
        self.assertEqual((a["buys"],a["sells"],a["verified_fills"]), (2,1,3))
        self.assertEqual(a["fees_by_currency"], {"USD":.13, "USDT":.06})
        self.assertEqual(b["turnover_by_year"], {"2025":{"USD":11.34}, "2026":{"USDT":22.68}})
        self.assertIsNone(b["classification"])
        self.assertEqual(c["conversion_fees_usd"], .10)
        self.assertEqual(c["trade_fees_by_currency"], {"USD":.03, "USDT":.06})
        self.assertEqual(c["paper_fees_by_currency"], a["fees_by_currency"])
        self.assertNotIn("budget_excess_jobs", c)
        self.assertNotIn("statuses", a)

    def test_snapshot_and_window(self):
        self.add("before", self.now-30)
        self.add("after", self.now-1)
        self.state["native_portfolio"]["asof"] = datetime.fromtimestamp(self.now-5, timezone.utc).isoformat()
        self.assertEqual(opinions(self.root, self.state, self.now)[14]["metrics"]["buys"], 1)
        self.state["native_portfolio"].pop("asof")
        with closing(sqlite3.connect(self.path)) as db, db:
            raw = json.loads(db.execute("SELECT receipt FROM native_order_fills LIMIT 1").fetchone()[0])
            for i in range(99):
                key = str(i)
                raw.update(request_id=key, ticket_id=key)
                db.execute("INSERT INTO native_order_fills VALUES(?,?,?,?)",
                           (key, key, fingerprint(raw), json.dumps(raw)))
        self.assertEqual(opinions(self.root, self.state, self.now)[14]["metrics"]["verified_fills"], 100)

    def test_worker_standalone_without_repository_imports(self):
        self.add("one", self.now-1, "USDT")
        self.state["native_portfolio"]["asof"] = self.now
        packet = extract(self.root, self.state, self.now)
        self.assertIn("buckets", packet)
        path = Path(__file__).resolve().parents[1] / "agents/native_trade_evidence.py"
        command = ("import json,runpy,sys; calc=runpy.run_path(sys.argv[1])['calculate'];"
                   "print(json.dumps(calc(json.load(sys.stdin)),allow_nan=False))")
        out = subprocess.run([sys.executable, "-B", "-I", "-S", "-c", command, str(path)],
                             input=json.dumps(packet), text=True, capture_output=True,
                             timeout=10, check=True, cwd=self.root)
        self.assertEqual(json.loads(out.stdout), json.loads(json.dumps(calculate(packet))))

    def test_mismatches_never_yield_partial_conclusions(self):
        self.add("good", self.now-30)
        for changes in (dict(epoch_sha256="another"), dict(ticket_id="wrong"),
                        dict(usd_conversion=None), dict(kind="order"), dict(fill={})):
            self.add("bad", self.now, "USDT", **changes)
            self.assertEqual(extract(self.root,self.state,self.now)["error"], "receipt")
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DELETE FROM native_order_fills WHERE request_id='bad'")
        for query, reason in [
            ("UPDATE native_order_fills SET digest='bad'", "receipt"),
            ("UPDATE native_epoch SET plan_json='{}'", "campaign"),
            ("UPDATE native_authority_scope SET scope='member'", "campaign"),
        ]:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(query)
            self.assertEqual(extract(self.root, self.state, self.now)["error"], reason)

    def test_abstentions(self):
        self.assertEqual(extract(self.root, self.state, self.now)["error"], "empty")
        absent = self.root / "absent"
        self.assertEqual(extract(absent, self.state, self.now)["error"], "ledger")
        self.assertFalse(absent.exists())
        self.assertEqual(extract(self.root, dict(self.state, mode="live"), self.now)["error"], "state")
        for pack in (None, {}, {"version":1, "at":self.now, "buckets":[[2026,"USD",1,0,"NaN","0","0"]]},
                     extract(self.root, self.state, self.now)):
            for result in calculate(pack).values():
                self.assertEqual(result["status"], "sin datos")
                self.assertEqual(result["metrics"], {})
