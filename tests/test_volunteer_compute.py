"""End-to-end public contributions through real identity sessions and the work queue."""
import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from werkzeug.test import Client
from werkzeug.wrappers import Response

from agents.registry import Registry
from backend import cooperative_compute as public
from backend.identity import Accounts, Settings
from backend.server import Application
from backend.volunteer_compute import DATABASE
from paper_trading.v2_engine import Engine


class Contributions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.origin = "http://127.0.0.1:8765"
        settings = Settings(self.origin)
        accounts = Accounts(self.path / "identity.sqlite3", settings)
        password = secrets.token_urlsafe(20)
        owner = {"email": "owner@example.invalid", "password": password}
        accounts.email_register(**owner)
        roles = Registry(self.path / "agents.sqlite3")
        app = Application(settings, accounts, Engine(self.path, roles), roles)
        self.admin, self.member, self.worker = [Client(app, Response) for _ in range(3)]
        self.assertEqual(self.post(self.admin, "login", owner).status_code, 200)
        self.assertEqual(self.post(self.member, "community/register",
            dict(email="person@example.invalid", password=password, nickname="privateperson")).status_code, 200)
        self.credential = secrets.token_hex(32)
        self.enrollment = dict(credential=self.credential, family="ipad", cores="5-8", consent=True)

    def post(self, client, path, body, origin=None):
        return client.post("/api/" + path, base_url=self.origin, headers={"Origin": origin or self.origin}, json=body)

    def api(self, action, body=None):
        return self.post(self.worker, "contributions/" + action, body or {"credential": self.credential})

    def enroll(self):
        r = self.post(self.member, "contributions/enroll", self.enrollment)
        self.assertEqual(r.status_code, 200)
        return r.json["device"]

    def report(self, client=None):
        return (client or self.admin).get("/api/contributions/report", base_url=self.origin)

    def test_authenticated_enrollment_and_admin_boundaries(self):
        self.assertEqual(self.api("enroll", self.enrollment).status_code, 401)
        self.assertEqual(self.post(self.member, "contributions/enroll", self.enrollment, "https://outside.invalid").status_code, 403)
        self.assertEqual(self.post(self.member, "contributions/enroll", dict(self.enrollment, consent=False)).status_code, 400)
        self.assertEqual(self.post(self.member, "contributions/enroll", dict(self.enrollment, email="data")).status_code, 400)
        self.assertEqual(self.post(self.member, "contributions/enroll", dict(self.enrollment, family="my phone serial")).status_code, 400)
        self.assertEqual(self.report(self.member).status_code, 401)
        self.assertEqual(self.report(self.worker).status_code, 401)
        self.assertEqual(self.api("claim").status_code, 401)
        self.assertEqual(self.enroll(), self.enroll())
        self.assertEqual(self.report().json["devices"][0]["verified_tasks_24h"], 0)
        with closing(sqlite3.connect(self.path / DATABASE)) as db:
            dump = "\n".join(db.iterdump())
        for private in ("person@example.invalid", "privateperson", self.credential, "owner@example.invalid"):
            self.assertNotIn(private, dump)

    def test_report_pagination_bounds_results_and_keeps_global_totals(self):
        from unittest.mock import patch
        self.enroll()
        self.post(self.member, "contributions/enroll", dict(self.enrollment,credential=secrets.token_hex(32)))
        with patch("backend.volunteer_compute.PAGE_SIZE",1):
            page = self.report().json
            self.assertEqual((len(page["devices"]), page["total_devices"]), (1, 2))
            packet = {"after":page["next_after"]}
            self.assertEqual(self.post(self.member,"contributions/report",packet).status_code,401)
            following = self.post(self.admin,"contributions/report",packet).json
            self.assertNotEqual(page["devices"][0]["device"], following["devices"][0]["device"])
            self.assertIsNone(following["next_after"])
            self.assertEqual(self.post(self.admin,"contributions/report",{"after":"invalid"}).status_code,400)

    def test_real_queue_validation_replay_isolation_and_revocation(self):
        device = self.enroll()
        public.queue.submit(self.path, "private-owner", "analysis", {"sensitive":"private"})
        self.assertIsNone(self.api("claim").json["job"])
        values = [10, -7, 0, 2]
        public.queue.submit(self.path, public.POOL, public.KIND, dict(returns_bp=values, extra="keep-local"))
        job = self.api("claim").json["job"]
        self.assertEqual(job["payload"], {"returns_bp":values})
        self.assertEqual(self.api("claim").json["job"]["id"], job["id"])
        packet = dict(credential=self.credential, id=job["id"], token=job["token"], result=public.summarize(values))
        key2 = secrets.token_hex(32)
        self.post(self.member, "contributions/enroll", dict(self.enrollment, credential=key2))
        self.assertEqual(self.api("complete", dict(packet,credential=key2)).status_code, 409)
        self.assertEqual(self.api("complete", dict(packet,result=dict(packet["result"],sum_bp=0))).status_code, 409)
        self.assertEqual(self.api("complete",packet).status_code, 200)
        self.assertEqual(self.api("complete",packet).status_code, 200)
        rows = self.report().json["devices"]
        registered = next(r for r in rows if r["device"] == device)
        self.assertEqual((registered["verified_tasks_24h"], registered["verified_returns_24h"]), (1,4))
        self.assertNotIn("privateperson", json.dumps(rows))
        public.queue.submit(self.path, public.POOL, public.KIND, {"returns_bp":[3]})
        outstanding = self.api("claim").json["job"]
        self.assertEqual(self.api("revoke").json, {"revoked": True})
        self.assertEqual(self.api("revoke").json, {"revoked": True})
        self.assertEqual(self.api("claim").status_code, 401)
        self.assertEqual(self.api("complete",packet).status_code, 401)
        self.assertNotIn(device, json.dumps(self.report().json))
        self.assertEqual(self.api("claim", {"credential":key2}).json["job"]["id"], outstanding["id"])


    def test_personal_statistics_use_only_accepted_public_receipts(self):
        import time
        device=self.enroll()
        url="/api/contributions/totals"
        self.assertEqual(self.worker.get(url,base_url=self.origin).status_code,401)
        self.assertEqual(self.member.get(url,base_url=self.origin).status_code,200)
        for endpoint in ("state","agents","orders","learning/evidence"):
            self.assertEqual(self.member.get("/api/"+endpoint,base_url=self.origin).status_code,401)
        self.assertEqual(self.post(self.member,"control",{"action":"halt"}).status_code,401)
        self.assertEqual(self.post(self.member,"community/register",{"email":"e@example.invalid","password":"testing-not-secret-123","role":"admin"}).status_code,400)
        key2=secrets.token_hex(32)
        self.assertEqual(self.post(self.member,"contributions/enroll",dict(self.enrollment,credential=key2)).status_code,200)
        public.queue.submit(self.path,public.POOL,public.KIND,{"returns_bp":[9,-4,0]})
        job=self.api("claim").json["job"]
        packet=dict(credential=self.credential,id=job["id"],token=job["token"],result=public.summarize([9,-4,0]))
        self.assertEqual(self.api("complete",packet).status_code,200)
        self.assertEqual(self.api("complete",packet).status_code,200)
        mine=self.api("stats").json
        self.assertEqual(mine["mine"],{"tasks":1,"numerical_tasks":1,"returns":3,"forecasts":0})
        self.assertEqual(mine["global_total"],mine["mine"])
        other=self.api("stats",{"credential":key2}).json
        self.assertEqual(other["mine"]["tasks"],0)
        self.assertEqual(other["global_total"],mine["global_total"])
        totals=self.member.get(url,base_url=self.origin).json
        self.assertIsNone(totals["mine"])
        self.assertEqual(totals["global_total"],mine["global_total"])
        self.assertNotIn(device,json.dumps(mine))
        self.assertNotIn(self.credential,json.dumps(mine))
        self.assertEqual(self.api("stats",{"credential":secrets.token_hex(32)}).status_code,401)
        self.assertEqual(self.report().json["public_compute"]["global_total"],mine["global_total"])
        self.assertEqual(self.api("revoke").status_code,200)
        self.assertEqual(self.api("stats").status_code,401)
        self.assertEqual(self.member.get(url,base_url=self.origin).json["global_total"]["tasks"],1)

    def test_normal_signup_on_fresh_client_preserves_owner_and_can_contribute(self):
        newcomer=Client(self.admin.application,Response)
        email="new-individual@example.invalid"
        credentials={"email":email,"password":secrets.token_urlsafe(24),"remember":True}
        response=self.post(newcomer,"community/register",credentials)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json["cash_chf"],100)
        self.assertEqual(response.json["trades"],[])
        cookies=response.headers.getlist("Set-Cookie")
        self.assertTrue(any("qunbit-community=" in x for x in cookies))
        self.assertFalse(any("qunbit-session=" in x for x in cookies))
        for endpoint in ("state","me","orders","agents","learning/evidence","contributions/report"):
            self.assertEqual(newcomer.get("/api/"+endpoint,base_url=self.origin).status_code,401)
        self.assertEqual(self.post(newcomer,"control",{"action":"halt"}).status_code,401)
        self.assertEqual(self.admin.get("/api/me",base_url=self.origin).status_code,200)
        self.assertEqual(self.post(newcomer,"contributions/enroll",self.enrollment).status_code,200)
        public.queue.submit(self.path,public.POOL,public.KIND,{"returns_bp":[2,-1,3]})
        job=self.api("claim").json["job"]
        self.assertEqual(self.api("complete",dict(credential=self.credential,id=job["id"],token=job["token"],result=public.summarize([2,-1,3]))).status_code,200)
        mine=self.api("stats").json
        self.assertEqual(mine["mine"]["returns"],3)
        self.assertEqual(mine["global_total"]["returns"],3)
        self.assertEqual(self.api("revoke").status_code,200)
        self.assertEqual(self.api("stats").status_code,401)
