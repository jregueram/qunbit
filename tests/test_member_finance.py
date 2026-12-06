"""Private member sessions, financial records and separation from the HP owner's API."""
import json
import secrets
import tempfile
import unittest
from pathlib import Path

from werkzeug.test import Client
from werkzeug.wrappers import Response

from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from paper_trading.v2_engine import Engine


class MemberFinances(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.origin = "http://127.0.0.1:8765"
        settings = Settings(self.origin)
        accounts = Accounts(self.data / "identity.sqlite3", settings)
        roles = Registry(self.data / "agents.sqlite3")
        self.app = Application(settings, accounts, Engine(self.data, roles), roles)
        self.clients = [Client(self.app, Response) for _ in range(3)]
        self.creds = [dict(email=f"fixture-{i}@example.org", password=secrets.token_urlsafe(18)) for i in range(3)]
        self.assertTrue(accounts.email_register(**self.creds[2]))
        self.assertEqual(self.post(self.clients[2], "login", self.creds[2]).status_code, 200)
        for index in range(2):
            self.assertEqual(self.post(self.clients[index], "community/register", self.creds[index]).status_code, 200)

    def get(self, client, route):
        return client.get("/api/" + route, base_url=self.origin)

    def post(self, client, route, data):
        return client.post("/api/" + route, base_url=self.origin, json=data, headers={"Origin": self.origin})

    def test_two_users_identical_ids_data_and_logout(self):
        first, second, owner = self.clients
        route = "community/finance"
        for client, title in ((first, "Uno"), (second, "Dos")):
            resp = self.post(client, route, dict(action="account", id="same-id", name=title, currency="CHF",
                                              kind="cash", date="2026-01-01", opening="100"))
            self.assertEqual(resp.status_code, 200, resp.text)
        def exported(client):
            return self.post(client, route, {"action": "export"}).json["records"][0]["record"]["name"]
        self.assertEqual((exported(first), exported(second)), ("Uno", "Dos"))
        self.assertEqual(self.get(owner, route).status_code, 401)
        self.assertEqual(self.post(owner, "personal-finance", {"action":"export"}).json["records"], [])
        self.assertEqual(len(list((self.data / "member-spaces").glob("*/personal-finance.sqlite3"))), 2)
        other_device = Client(self.app, Response)
        self.assertEqual(self.post(other_device, "community/login", self.creds[0]).status_code, 200)
        self.assertEqual(exported(other_device), "Uno")
        self.assertEqual(self.post(first, "community/logout", {}).status_code, 200)
        self.assertEqual(self.get(first, route).status_code, 401)
        self.assertEqual(exported(other_device), "Uno")
        confirmation = {"action":"delete_personal","confirmation":"ELIMINAR MIS FINANZAS PERSONALES"}
        self.assertTrue(self.post(other_device, route, confirmation).json["ok"])
        self.assertEqual(exported(second), "Dos")

    def test_owner_endpoints_refuse_member_and_private_profiles_never_publish(self):
        first, second, owner = self.clients
        for route in ("personal-finance", "me", "qwen", "codex-cycle", "state", "markets", "news", "agents",
                      "stats", "orders", "watch", "learning/evidence", "committee/opportunities",
                      "quantum/orchestration", "hybrid/capabilities"):
            with self.subTest(route=route):
                self.assertEqual(self.get(first, route).status_code, 401)
        for route in ("logout", "control", "paper-fund", "export/json", "personal-finance", "codex-cycle", "qwen",
                      "market-order/preview", "market-order/execute", "watch", "watch/refresh"):
            with self.subTest(route=route):
                self.assertEqual(self.post(first, route, {}).status_code, 401)
        for body in ({"action":"bank_start"}, {"action":"export","owner":"propietario"}):
            self.assertIn(self.post(first, "community/finance", body).status_code, (400,403))
        self.assertEqual(self.get(first, "community/finance?month=2026-12&month=2027-01").status_code, 400)
        self.assertEqual(self.get(first, "community/finance?owner=propietario").status_code, 400)
        private_nick = self.get(first, "community/me").json["nickname"]
        public = Client(self.app, Response)
        resp = self.post(public, "community/register", dict(email="league@example.org", password=secrets.token_urlsafe(18), nickname="league"))
        self.assertEqual(resp.status_code, 200)
        ranking = self.get(public, "community/ranking").json
        self.assertEqual([row["nickname"] for row in ranking["items"]], ["league"])
        self.assertEqual(ranking["participants"], 1)
        self.assertEqual(self.post(first, "community/post", {}).status_code, 403)
        self.assertEqual(self.get(public, "community/feed?nickname=" + private_nick).json["items"], [])
        self.assertNotIn(private_nick, json.dumps(self.get(second, "community/ranking").json))
        self.assertEqual(self.get(owner, "community/finance").status_code, 401)

    def test_existing_account_without_workspace_migrates_on_use(self):
        client = Client(self.app, Response)
        resp = self.post(client, "community/register", dict(email="old@example.org", password=secrets.token_urlsafe(18), nickname="old"))
        self.assertEqual(resp.status_code, 200)
        with self.app.community.db(True) as db:
            db.execute("DELETE FROM member_spaces WHERE investor=(SELECT id FROM investors WHERE nickname='old')")
        for _ in range(2):
            resp = self.get(client, "community/finance?month=2026-12")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json["individual_workspace"])
        with self.app.community.db() as db:
            count = db.execute("SELECT count(*) FROM member_spaces m JOIN investors i ON m.investor=i.id WHERE i.nickname='old'").fetchone()[0]
        self.assertEqual(count, 1)
