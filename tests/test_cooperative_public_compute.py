"""Bounded public-candle work, fenced leases and the actual authenticated API."""

from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from werkzeug.test import Client
from backend import cooperative_compute as work, qwen_peer
from backend.identity import Accounts, Settings
from backend.server import Application
from agents.registry import Registry
from paper_trading.v2_engine import Engine


class PublicCompute(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.now = 1_800_000_000
        timer = patch.object(work.queue.time,"time",side_effect=lambda: self.now)
        timer.start()
        self.addCleanup(timer.stop)
        with closing(sqlite3.connect(self.dir/"paper_v2.sqlite3")) as db, db:
            db.execute("CREATE TABLE strategy_bars(asset TEXT,source TEXT,closed_at INTEGER,price TEXT,known_at INTEGER)")
            for ago, price in ((600,"1000"),(300,"1010"),(0,"1000")):
                end = self.now-ago
                db.execute("INSERT INTO strategy_bars VALUES('BTC',?,?,?,?)",
                           ("Kraken OHLC en CHF",end,price,end))
        work.offer(self.dir,self.now)
        self.result = dict(count=2,minimum_bp=-99,maximum_bp=100,sum_bp=1,positive=1)

    def test_hp_alone_deduplicates_and_persists(self):
        work.offer(self.dir,self.now)
        self.assertFalse(work.complete_on_hp(self.dir))
        self.now += work.HANDOFF
        self.assertTrue(work.complete_on_hp(self.dir))
        self.assertFalse(work.complete_on_hp(self.dir))
        self.assertEqual(work.latest(self.dir), dict(self.result,worker="HP",instrument="BTC",
                                                     end=self.now-work.HANDOFF,finished=self.now,source=work.SOURCE))

    def test_expired_lease_falls_back_to_hp_and_late_result_is_refused(self):
        job = work.claim_android(self.dir,"owner1","phone")
        self.assertIsNone(work.claim_android(self.dir,"owner1","tablet"))
        self.now += work.HANDOFF + 1
        self.assertIsNone(work.claim_android(self.dir,"owner1","phone"))
        self.assertTrue(work.complete_on_hp(self.dir))
        with self.assertRaises(work.Denied):
            work.accept_android(self.dir,"owner1",dict(action="general_result",device_id="phone",
                                 task_id=job["id"],token=job["token"],result=self.result))
        self.assertEqual(work.latest(self.dir)["worker"],"HP")

    def test_expired_job_is_never_computed(self):
        self.now += 200
        self.assertFalse(work.complete_on_hp(self.dir))
        self.assertIsNone(work.claim_android(self.dir,"owner1","phone"))
        self.assertIsNone(work.latest(self.dir))

    def test_http_requires_login_prioritizes_paper_and_validates_android(self):
        # The engine below is a test fixture; its portfolio is independent of the input-price fixture.
        isolated = self.dir/"http"
        isolated.mkdir()
        settings = Settings("http://localhost")
        roles = Registry(isolated/"agents.sqlite3",quantum_profile="local_research")
        self.addCleanup(roles.close)
        engine = Engine(isolated,roles,clock=lambda:self.now)
        app = Application(settings,Accounts(isolated/"account.sqlite3",settings),engine,roles)
        payload = dict(instrument="BTC",source=work.SOURCE,end=self.now,returns_bp=[100,-99])
        work.queue.submit(isolated,work.POOL,work.KIND,payload)
        client = Client(app)
        def post(body):
            return client.post("/api/qwen",headers={"Origin":settings.origin},json=body)
        ask = dict(action="peer_task_general",device_id="phone")
        self.assertEqual(post(ask).status_code,401)
        general_only = dict(action="general_task", device_id="phone")
        self.assertEqual(post(general_only).status_code,401)
        signup = client.post("/api/register",headers={"Origin":settings.origin},
                             json={"email":"cooperative@example.test","password":secrets.token_urlsafe(32)})
        self.assertEqual(signup.status_code,200)
        with patch.object(qwen_peer,"request",return_value={"task":{"id":"paper"}}):
            self.assertEqual(post(ask).json,{"task":{"id":"paper"}})
        self.assertEqual(post(dict(action="peer_task",device_id="phone")).json,{"task":None})
        self.assertEqual(post(dict(general_only, extra=True)).status_code,400)
        self.assertEqual(post(dict(general_only, device_id="")).status_code,400)
        with patch.object(qwen_peer, "request", side_effect=AssertionError("general took a paper lease")):
            job = post(general_only).json["general"]
            self.assertIsNone(post(general_only).json["general"])
        self.assertIsNotNone(job)
        self.assertIsNone(post(ask).json["general"])
        complete = dict(action="general_result",device_id="phone",token=job["token"],task_id=job["id"],result=self.result)
        self.assertEqual(post(dict(complete,device_id="other")).status_code,409)
        self.assertEqual(post(dict(complete,result=dict(self.result,sum_bp=3))).status_code,409)
        self.assertEqual(post(complete).json,{"accepted":True})
        self.assertEqual(post(complete).json,{"accepted":True})
        shown = post({"action":"compute_share"}).json["general"]
        self.assertEqual(dict(self.result,worker="Android",instrument="BTC",source=work.SOURCE,end=self.now,finished=self.now),shown)
