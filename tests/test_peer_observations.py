"""Telemetry for Android work is fenced by the exact lease; it never votes."""

from contextlib import closing
from pathlib import Path
import json
import secrets
import sqlite3
import tempfile
import unittest

from backend import qwen_peer as peer
from backend.identity import Denied


class PeerObservations(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.d = Path(root.name)
        self.path = self.d/"qwen-final.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE decision_history(id,at,body)")
            rec = dict(at=100., evidence={"expires":150.})
            db.execute("INSERT INTO decision_history VALUES(?,?,?)", ("signal",100,json.dumps(rec)))
        self.claim = dict(action="peer_task",device_id="tablet")
        self.lease = peer.request(self.d,"owner",self.claim,110.)["task"]
        self.packet = dict(action="peer_observation",device_id="tablet",task_id=self.lease["id"],
                           token=self.lease["token"],status="abstained",inference_ms=9000)

    def request(self,data=None,now=125.,owner="owner"):
        return peer.request(self.d,owner,data or self.packet,now)

    def metrics(self, now=160.):
        return peer.compute_share(self.d,"owner",now)["devices"][1]

    def test_abstention_is_idempotent_and_carries_only_actual_measured_work(self):
        self.assertEqual(self.request(),{"accepted":True})
        self.assertEqual(self.request(),{"accepted":True})
        self.assertEqual(self.request(self.claim,130.),{"task":None})
        r = self.metrics()
        self.assertIsNone(r["paper"]["last"])
        self.assertEqual(r["paper"]["window_count"],0)
        self.assertEqual(r["ms"],0)
        self.assertEqual(r["paper"]["last_offer"]["observation"],
                         dict(status="abstained",received=125.,duration_ms=9000))
        with self.assertRaises(Denied):
            self.request(dict(self.packet,status="error"))
        with self.assertRaises(Denied):
            self.request(self.vote())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT opinion FROM peer_leases").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM peer_consensus").fetchone()[0],0)

    def vote(self):
        return dict(action="peer_vote",device_id="tablet",opinion="PASS",
                    task_id=self.lease["id"],token=self.lease["token"],inference_ms=5000)

    def test_timely_vote_gets_one_receipt_and_no_secondary_observation(self):
        self.assertEqual(self.request(self.vote()),{"accepted":True})
        self.assertEqual(self.request(self.vote()),{"accepted":True})
        with self.assertRaises(Denied):
            self.request()
        r=self.metrics()
        self.assertEqual(r["paper"]["window_count"],1)
        self.assertEqual(r["paper"]["last"]["opinion"],"PASS")
        self.assertNotIn("observation",r["paper"]["last_offer"])

    def test_late_vote_in_transit_persists_only_observation_and_refuses_vote(self):
        with self.assertRaises(Denied):
            self.request(self.vote(),151.)
        r=self.metrics()
        self.assertEqual(r["paper"]["last_offer"]["observation"],
                         dict(status="late",received=151.,duration_ms=5000))
        self.assertIsNone(r["paper"]["last"])
        self.assertTrue(self.request(dict(self.packet,status="late"),152.)["accepted"])

    def test_exact_lease_and_deadline_and_optional_measured_duration(self):
        for payload, now, owner in [
            (dict(self.packet,token=secrets.token_hex(32)),120.,"owner"),
            (dict(self.packet,device_id="phone"),120.,"owner"), (self.packet,120.,"other"),
            (dict(self.packet,status="late"),120.,"owner"), (dict(self.packet,status="nonsense"),120.,"owner"),
            (dict(self.packet,inference_ms=True),120.,"owner"), (self.packet,361.,"owner")]:
            with self.assertRaises(Denied):
                self.request(payload,now,owner)
        self.assertTrue(self.request(dict(self.packet,status="error",inference_ms=20000),115.)["accepted"])
        o=self.metrics()["paper"]["last_offer"]["observation"]
        self.assertEqual(o,dict(status="error",received=115.,duration_ms=None))

    def test_http_observation_uses_owner_session_and_existing_qwen_route(self):
        from agents.registry import Registry
        from backend.identity import Accounts, Settings
        from backend.server import Application
        from paper_trading.v2_engine import Engine
        from werkzeug.test import Client

        settings = Settings("http://localhost")
        roles = Registry(self.d/"agents.sqlite3",quantum_profile="local_research")
        self.addCleanup(roles.close)
        engine = Engine(self.d,roles,clock=lambda:125.)
        api = Application(settings,Accounts(self.d/"account.sqlite3",settings),engine,roles)
        tablet, stranger = Client(api), Client(api)
        def post(who, payload):
            return who.post("/api/qwen",headers={"Origin":settings.origin},json=payload)
        self.assertEqual(post(tablet,self.packet).status_code,401)
        response = tablet.post("/api/register",headers={"Origin":settings.origin},
                               json={"email":"same@sample.test","password":secrets.token_urlsafe(32)})
        self.assertEqual(response.status_code,200)
        # New HTTP claims must never disclose a decision. Recreate an
        # outstanding lease issued before the upgrade to check its telemetry.
        self.assertEqual(post(tablet,self.claim).json, {"task":None})
        with closing(sqlite3.connect(self.d/"qwen-devices.sqlite3")) as db:
            [(owner,)] = db.execute("SELECT owner FROM devices WHERE device='tablet' AND last_seen=125").fetchall()
        task = peer.request(self.d,owner,self.claim,125.)["task"]
        self.assertIsNotNone(task)
        packet=dict(self.packet,task_id=task["id"],token=task["token"],inference_ms=1)
        self.assertEqual(post(stranger,packet).status_code,401)
        self.assertEqual(post(tablet,dict(packet,device_id="other")).status_code,403)
        self.assertEqual(post(tablet,packet).json,{"accepted":True})
        shown=post(tablet,{"action":"compute_share"}).json
        pad=next(d for d in shown["devices"] if d["device"]=="tablet")
        self.assertEqual(pad["paper"]["last_offer"]["state"],"abstained")
        self.assertIsNone(pad["paper"]["last"])
