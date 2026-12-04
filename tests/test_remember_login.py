import secrets
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from werkzeug.test import Client
from werkzeug.wrappers import Response

from agents.registry import Registry
from backend.identity import Accounts, REMEMBER_SECONDS, SESSION_SECONDS, Settings
from backend.server import Application
from paper_trading.v2_engine import Engine


class RememberLogin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Path(temp.name)
        self.origin = "https://qunbit.test"
        settings = Settings(self.origin, owner_email="owner@example.test")
        accounts = Accounts(store / "identity.sqlite3", settings)
        self.owner = {"email": "owner@example.test", "password": secrets.token_urlsafe(24)}
        accounts.email_register(**self.owner, administrative=True)
        roles = Registry(store / "agents.sqlite3")
        self.app = Application(settings, accounts, Engine(store, roles), roles)
        self.social = {"email": "member@example.test", "password": secrets.token_urlsafe(24)}

    def post(self, client, path, body):
        return client.post("/api/"+path, base_url=self.origin, json=body,headers={"Origin":self.origin})

    def logged(self, client, path):
        return client.get("/api/"+path,base_url=self.origin).status_code

    def test_scopes_expiration_validation_logout_and_legacy(self):
        reg = Client(self.app,Response)
        self.assertEqual(self.post(reg,"community/register",{**self.social,"nickname":"member","remember":False}).status_code,200)
        for prefix,credentials in (("",self.owner),("community/",self.social)):
            with self.subTest(scope=prefix):
                normal,remembered,other,legacy = [Client(self.app,Response) for _ in range(4)]
                for bad in (None,1,"true",[]):
                    self.assertEqual(self.post(normal,prefix+"login",{**credentials,"remember":bad}).status_code,400)
                for client,fields,age in [(normal,{"remember":False},None),(remembered,{"remember":True},REMEMBER_SECONDS),
                                          (other,{"remember":True},REMEMBER_SECONDS),(legacy,{},SESSION_SECONDS)]:
                    res=self.post(client,prefix+"login",{**credentials,**fields})
                    self.assertEqual(res.status_code,200)
                    issued=res.headers.getlist("Set-Cookie")[0]
                    for attr in ("__Host-qunbit-","HttpOnly","Secure","SameSite=Lax","Path=/"):
                        self.assertIn(attr,issued)
                    if age is None:
                        self.assertNotIn("Max-Age",issued)
                        self.assertNotIn("Expires=",issued)
                    else:
                        self.assertIn("Max-Age="+str(age),issued)
                    self.assertEqual(self.logged(client,prefix+"me"),200)
                    self.assertEqual(self.logged(client,("community/" if not prefix else "")+"me"),401)
                self.assertEqual(self.post(other,prefix+"logout",{}).status_code,200)
                self.assertEqual(self.logged(other,prefix+"me"),401)
                self.assertEqual(self.logged(remembered,prefix+"me"),200)
                now = time.time()
                for offset,expected_normal,expected_long in [(SESSION_SECONDS+5,401,200),(REMEMBER_SECONDS+5,401,401)]:
                    with patch("backend.identity.time.time",return_value=now+offset),patch.object(self.app.community,"clock",return_value=now+offset):
                        self.assertEqual(self.logged(normal,prefix+"me"),expected_normal)
                        self.assertEqual(self.logged(legacy,prefix+"me"),expected_normal)
                        self.assertEqual(self.logged(remembered,prefix+"me"),expected_long)
