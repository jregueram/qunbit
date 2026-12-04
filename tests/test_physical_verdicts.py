from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.test import Client
from werkzeug.wrappers import Response
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from backend.verdicts import PhysicalVerdicts
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.physical import Physical
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import stamp
from tests.test_v2_engine import Advisor, Frames


class PhysicalHistory(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.t = 1_800_000_000
        self.base = self.t - 100
        self.market = "gate:STONK_USDT"
        self.reader = PhysicalVerdicts(self.dir, clock=lambda: self.t, interval=0)
        with closing(sqlite3.connect(self.dir / "qpu-evidence.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE jobs(input_hash TEXT PRIMARY KEY, created REAL, expires REAL,status TEXT,specs TEXT,job_id TEXT,backend TEXT,completed REAL,counts TEXT,error TEXT)"
            )
        with closing(sqlite3.connect(self.dir / "universe-strategy.sqlite3")) as db, db:
            db.execute(
                "CREATE TABLE physical_decisions(job TEXT,market TEXT,side TEXT,outcome TEXT,first_at REAL,last_at REAL,payload TEXT)"
            )

    def job(self, identifier, received, assets, *, status="completed", invalid=()):
        specs = {
            a: dict(
                hash="test-" + a,
                energies=[0.0, 1.0, 1.0, 1.0],
                probabilities=[1.0, 0.0, 0.0, 0.0],
                last_close_utc=stamp(self.base),
            )
            for a in assets
        }
        counts = {a: {"01" if a in invalid else "00": SHOTS} for a in assets}
        with closing(sqlite3.connect(self.dir / "qpu-evidence.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    identifier,
                    self.base,
                    self.base + 330,
                    status,
                    json.dumps(specs),
                    identifier,
                    "ibm_fixture",
                    received,
                    json.dumps(counts),
                    "texto interno que debe quedar fuera",
                ),
            )

    def effect(self, job, when, **changes):
        p = dict(
            job_id=job,
            market_key=self.market,
            backend="ibm_fixture",
            target_pct=0,
            accepted=True,
            same_input=True,
            side="buy",
            known_at=stamp(self.base + 20),
            expires_at=stamp(self.base + 330),
            outcome="qpu_objetivo_cero",
            quantity_before_qpu="3",
            quantity_after_qpu=None,
        )
        p.update(changes)
        with closing(sqlite3.connect(self.dir / "universe-strategy.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO physical_decisions VALUES(?,?,?,?,?,?,?)",
                (job, self.market, p["side"], p["outcome"], when, when, json.dumps(p)),
            )

    def test_completed_native_and_extended_dedup_without_claiming_unobserved_orders(
        self,
    ):
        self.job("first", self.base + 10, ["ETH"])
        self.job(
            "second",
            self.base + 20,
            ["BTC", "ETH", "mexc:STONKUSDT", self.market, "gate:INCONCLUSIVE_USDT"],
            invalid=["gate:INCONCLUSIVE_USDT"],
        )
        self.job("not-finished", self.t + 20, ["gate:FUTURE_USDT"])
        self.job(
            "provider-failure", self.base + 30, ["gate:FAILED_USDT"], status="failed"
        )
        self.effect("second", self.base + 75)
        snapshot = self.reader.get()
        latest = snapshot["latest"]
        self.assertEqual(
            (
                latest["market_key"],
                latest["outcome"],
                latest["quantity_before_qpu"],
                latest["job_id"],
            ),
            (self.market, "qpu_objetivo_cero", "3", "second"),
        )
        self.assertTrue(latest["in_window"] and latest["same_input"])
        self.assertIsNone(latest["order_id"])
        self.assertEqual(
            {r["market_key"] for r in snapshot["recent"]},
            {"kraken:XBTCHF", "kraken:ETHCHF", self.market, "mexc:STONKUSDT"},
        )
        self.assertEqual(
            len([r for r in snapshot["recent"] if r["market_key"] == "kraken:ETHCHF"]),
            2,
        )
        self.assertNotIn("texto interno", json.dumps(snapshot))
        self.t = self.base + 400
        # A late read and restart retain the actual veto with its expired window.
        expired = PhysicalVerdicts(self.dir, clock=lambda: self.t).get()
        match = next(r for r in expired["recent"] if r["market_key"] == self.market)
        self.assertEqual(match["outcome"], "qpu_objetivo_cero")
        self.assertFalse(match["in_window"])
        self.t = self.base + 21
        causal = self.reader.get()
        self.assertTrue(
            all(not r["same_input"] and r["at"] <= self.t for r in causal["recent"])
        )

    def test_raw_histogram_is_verified_only_once_and_effect_must_match(self):
        self.job("id", self.base + 20, [self.market])
        self.effect("id", self.t, target_pct=8)
        self.effect("id", self.t, same_input=False)
        self.effect("id", self.t, known_at=stamp(self.t - 1))
        self.effect("id", self.t, outcome="ejecutada", order_id="no-existe")
        with patch.object(Physical, "_view", wraps=Physical._view) as verify:
            first = self.reader.get()["latest"]
            self.assertIsNone(first["order_id"])
            self.assertNotEqual(first["outcome"], "ejecutada")
            self.assertEqual(self.reader.get()["latest"], first)
            self.assertEqual(verify.call_count, 1)
        self.job("broken", self.t - 1, ["gate:BAD_USDT"], invalid=["gate:BAD_USDT"])
        self.assertEqual(self.reader.get()["latest"]["job_id"], "id")

    def test_private_state_emits_verified_evidence_even_if_core_has_no_qpu(self):
        self.job("cross-job", self.base + 20, [self.market])
        self.effect("cross-job", self.t)
        origin = "http://127.0.0.1:8765"
        settings = Settings(origin)
        accounts = Accounts(self.dir / "identity.sqlite3", settings)
        email = "physical@example.org"
        password = "Qunbit-prueba-local-cuenta-4"
        accounts.email_register(email, password)
        engine = Engine(self.dir, Advisor(), feed=Frames(), clock=lambda: self.t)
        app = Application(
            settings, accounts, engine, Registry(self.dir / "agents.sqlite3")
        )
        client = Client(app, Response)
        self.assertEqual(client.get("/api/state", base_url=origin).status_code, 401)
        signed = client.post(
            "/api/login",
            base_url=origin,
            headers={"Origin": origin},
            json={"email": email, "password": password},
        )
        self.assertEqual(signed.status_code, 200)
        state = client.get("/api/state", base_url=origin).get_json()
        self.assertFalse(
            (state.get("quantum") or {}).get("hardware", {}).get("applicable")
        )
        self.assertEqual(state["physical_verdicts"]["latest"]["job_id"], "cross-job")
