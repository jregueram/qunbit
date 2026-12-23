"""Dos perfiles reales en bases temporales y libros de prueba controlados, sin red."""

import base64
import hashlib
import io
import json
import secrets
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from werkzeug.test import Client
from werkzeug.wrappers import Response

from agents.registry import Registry
from backend.community import IMAGE_BYTES, POST_BYTES, Community
from backend.identity import Accounts, Denied, Settings
from backend.server import Application
from memory.vault import backup, restore
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from paper_trading.v2_stream import WS_SOURCE


class Investors(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "isolated"
        self.data.mkdir()
        self.now = 1800000000
        self.origin = "http://127.0.0.1:8765"
        settings = Settings(self.origin)
        accounts = Accounts(self.data / "identity.sqlite3", settings)
        self.owner_creds = {
            "email": "authority@example.org",
            "password": secrets.token_urlsafe(24),
        }
        accounts.email_register(**self.owner_creds)
        roles = Registry(self.data / "agents.sqlite3")
        self.engine = Engine(self.data, roles)
        self.app = Application(settings, accounts, self.engine, roles)
        self.app.community.clock = lambda: self.now
        self.first = self.client()
        self.second = self.client()
        self.password = secrets.token_urlsafe(24)
        self.first_signup = self.post(
            self.first,
            "community/register",
            {"email": "a@example.org", "nickname": "@Alice", "password": self.password},
        )
        self.assertEqual(self.first_signup.status_code, 200)
        self.assertEqual(
            self.post(
                self.second,
                "community/register",
                {
                    "email": "b@example.org",
                    "nickname": "bob",
                    "password": self.password,
                },
            ).status_code,
            200,
        )

    def client(self):
        return Client(self.app, Response)

    def get(self, client, route):
        return client.get("/api/" + route, base_url=self.origin)

    def post(self, client, route, body, origin=None):
        return client.post(
            "/api/" + route,
            json=body,
            headers={"Origin": origin or self.origin},
            base_url=self.origin,
        )

    @staticmethod
    def image():
        file = io.BytesIO()
        photo = Image.new("RGB", (24, 16), "blue")
        exif = Image.Exif()
        exif[270] = "fixture-private-description"
        photo.save(file, "JPEG", exif=exif, comment=b"private-comment")
        return base64.b64encode(file.getvalue()).decode()

    def snapshot(self, bid, ask, volume="200", source=WS_SOURCE):
        book = Book(
            Decimal(bid),
            Decimal(ask),
            Decimal(volume),
            Decimal(volume),
            self.now,
            self.now,
            self.now,
        )
        books = {"BTC": book.record(), "ETH": book.record()}
        with closing(sqlite3.connect(self.engine.db)) as db, db:
            db.execute(
                "INSERT INTO cycles(at,source,books,equity,decisions,duration_ms) VALUES(?,?,?,1000000,'{}',1)",
                (self.now, source, json.dumps(books)),
            )

    def test_performance_publication_is_private_and_off_the_state_poll(self):
        private = {"status": "available", "probe": "private-fixture"}
        with patch.object(self.app.owner_performance, "get", return_value=private) as read:
            for client in (self.client(), self.first):
                stats = self.get(client, "stats")
                self.assertEqual(stats.status_code, 401)
                self.assertNotIn(b"private-fixture", stats.data)
            owner = self.client()
            self.assertEqual(self.post(owner, "login", self.owner_creds).status_code, 200)
            state = self.get(owner, "state")
            self.assertEqual(state.status_code, 200)
            self.assertNotIn("owner_performance", state.json)
            read.assert_not_called()
            stats = self.get(owner, "stats")
            self.assertEqual(stats.status_code, 200)
            self.assertEqual(stats.json["owner_performance"], private)
            self.assertIn("no-store", stats.headers["Cache-Control"])
            read.assert_called_once_with()
        self.assertEqual(self.first.get("/rendimiento-titular.json", base_url=self.origin).status_code, 404)

    def test_isolated_credentials_and_owner_permissions(self):
        guest = self.client()
        owner = self.client()
        self.assertEqual(self.post(owner, "login", self.owner_creds).status_code, 200)
        for route in [
            "community/me",
            "community/feed",
            "community/ranking",
            "community/photo/" + "f" * 64,
        ]:
            self.assertEqual(self.get(guest, route).status_code, 401)
            self.assertEqual(self.get(owner, route).status_code, 401)
        for route in ["me", "stats", "state", "orders", "watch", "agents"]:
            self.assertEqual(self.get(self.first, route).status_code, 401)
        self.assertEqual(
            self.post(self.second, "control", {"action": "halt"}).status_code, 401
        )
        self.assertEqual(
            self.post(
                self.second,
                "paper-fund",
                {"asset": "CHF", "quantity": "1", "request_id": str(uuid4())},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.post(
                self.first, "community/post", {}, origin="https://elsewhere.example"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                guest,
                "community/register",
                {
                    "email": "x@example.org",
                    "nickname": "carol",
                    "password": self.password,
                },
                origin="https://elsewhere.example",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                guest,
                "community/register",
                {
                    "email": "x@example.org",
                    "nickname": "ALICE",
                    "password": self.password,
                },
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                guest,
                "community/login",
                {"email": "a@example.org", "password": "incorrect"},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.post(
                guest,
                "community/login",
                {"email": "A@example.org", "password": self.password},
            ).json["nickname"],
            "alice",
        )
        self.assertIn("HttpOnly", self.first_signup.headers["Set-Cookie"])
        self.assertEqual(self.first_signup.json["cash_chf"], 100)
        self.assertEqual(self.get(self.first, "community/me").json["nickname"], "alice")
        self.assertEqual(self.get(self.second, "community/me").json["nickname"], "bob")
        both = self.first
        self.assertEqual(self.post(both, "login", self.owner_creds).status_code, 200)
        self.assertEqual(self.post(both, "community/logout", {}).status_code, 200)
        self.assertEqual(self.get(both, "community/me").status_code, 401)
        self.assertEqual(self.get(both, "me").status_code, 200)
        self.assertEqual(self.get(self.second, "community/me").status_code, 200)

    def test_photographic_feed_likes_storage_and_restore(self):
        image = self.image()
        key = str(uuid4())
        payload = {
            "text": "Artículo de Alice",
            "image_base64": image,
            "request_id": key,
        }
        with patch("backend.community.GALLERY_BYTES", 1):
            self.assertEqual(
                self.post(self.first, "community/post", payload).status_code, 507
            )
            self.assertEqual(self.get(self.first, "community/feed").json["items"], [])
        posted = self.post(self.first, "community/post", payload)
        self.assertEqual(posted.status_code, 200)
        self.assertEqual(
            self.post(self.first, "community/post", payload).json, posted.json
        )
        self.assertEqual(
            self.post(
                self.first, "community/post", {**payload, "text": "Texto distinto"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.post(
                self.first, "community/post", {**payload, "nickname": "bob"}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                self.first, "community/post", {"text": "texto", "image_base64": "YQ=="}
            ).status_code,
            400,
        )
        self.assertEqual(
            self.post(
                self.first,
                "community/post",
                {"text": "texto", "image_base64": "A" * (POST_BYTES + 1)},
            ).status_code,
            413,
        )
        self.assertEqual(
            self.post(self.first, "community/post", {"text": "texto"}).status_code, 400
        )
        self.assertEqual(
            self.post(
                self.first, "community/post", {"text": " ", "image_base64": image}
            ).status_code,
            400,
        )
        social_id = posted.json["id"]
        row = self.get(self.second, "community/feed").json["items"][0]
        self.assertEqual(
            (row["nickname"], row["text"], row["likes"], row["liked"]),
            ("alice", payload["text"], 0, False),
        )
        self.assertNotIn("email", row)
        photo = self.second.get(row["image_url"], base_url=self.origin)
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo.content_type, "image/jpeg")
        self.assertIn("private", photo.cache_control.to_header())
        self.assertLessEqual(len(photo.data), IMAGE_BYTES)
        self.assertTrue(
            row["image_url"].endswith(hashlib.sha256(photo.data).hexdigest())
        )
        self.assertNotIn(b"fixture-private-description", photo.data)
        self.assertNotIn(b"private-comment", photo.data)
        with Image.open(io.BytesIO(photo.data)) as result:
            self.assertEqual(result.size, (24, 16))
            self.assertFalse(dict(result.getexif()))
        self.assertEqual(
            self.client().get(row["image_url"], base_url=self.origin).status_code, 401
        )
        self.assertEqual(
            self.get(self.second, "community/photo/" + "0" * 64).status_code, 404
        )
        expected = {"id": social_id, "liked": True, "likes": 1}
        for _ in range(2):
            self.assertEqual(
                self.post(
                    self.second, "community/like", {"post_id": social_id, "liked": True}
                ).json,
                expected,
            )
        self.assertEqual(
            self.post(
                self.second, "community/like", {"post_id": social_id, "liked": "1"}
            ).status_code,
            400,
        )
        rows = self.get(self.first, "community/feed").json["items"]
        self.assertEqual([(r["likes"], r["liked"]) for r in rows], [(1, False)])
        self.assertEqual(
            self.post(
                self.first, "community/like", {"post_id": 987654, "liked": True}
            ).status_code,
            404,
        )
        archive = self.root / "backup.vault"
        restored = self.root / "restored"
        secret = secrets.token_urlsafe(24)
        backup(self.data, archive, secret)
        restore(archive, restored, secret)
        copy = Community(
            restored / "community.sqlite3",
            restored / "paper_v2.sqlite3",
            clock=lambda: self.now,
        )
        old = self.first.get_cookie("qunbit-community", domain="127.0.0.1").value
        with self.assertRaises(Denied):
            copy.user(old)
        bob = copy.user(copy.login("b@example.org", self.password))
        self.assertTrue(copy.feed(bob)["items"][0]["liked"])
        self.assertEqual(copy.photo(row["image_url"].split("/")[-1]).data, photo.data)

    def test_member_chart_records_own_equity_not_owner_and_rejects_stale_books(self):
        chart=lambda client:self.get(client,"community/paper-chart")
        guest=self.client()
        self.assertEqual(chart(guest).status_code,401)
        owner=self.client()
        self.assertEqual(self.post(owner,"login",self.owner_creds).status_code,200)
        self.assertEqual(chart(owner).status_code,401)
        first=chart(self.first).json
        self.assertEqual(first["state"]["equity_chf"],100)
        self.assertEqual(len(first["stats"]["equity"]),1)
        self.assertEqual(chart(self.first).json["stats"],first["stats"])
        self.assertEqual(self.get(self.first,"community/paper-chart?investor=2").status_code,400)
        self.now+=31
        self.snapshot("10","10")
        self.assertEqual(self.post(self.first,"community/allocation",dict(asset="BTC",percent=100,request_id=str(uuid4()))).status_code,200)
        bought=chart(self.first).json
        self.assertEqual(bought["state"]["equity_chf"],99.9)
        self.assertEqual(bought["state"]["pnl_chf"],-.1)
        self.assertEqual(len(bought["stats"]["equity"]),2)
        self.assertEqual(chart(self.second).json["stats"]["equity"][-1]["value_chf"],100)
        self.now+=31
        self.snapshot("11","12")
        self.assertEqual(chart(self.first).json["state"]["equity_chf"],109.89)
        self.now+=61
        stale=chart(self.first).json
        self.assertIsNone(stale["state"]["equity_chf"])
        self.assertFalse(stale["state"]["valuation_fresh"])
        self.assertEqual(stale["stats"]["equity"][-1]["value_chf"],109.89)
        self.assertEqual(len(stale["stats"]["equity"]),3)
        self.snapshot("11","12")
        self.assertEqual(self.post(self.first,"community/allocation",dict(asset="BTC",percent=0,request_id=str(uuid4()))).status_code,200)
        sold=chart(self.first).json
        self.assertEqual(sold["state"]["equity_chf"],109.78)
        self.assertEqual(sold["stats"]["equity"][-1]["value_chf"],109.78)
        self.assertEqual(chart(self.second).json["state"]["equity_chf"],100)
        with closing(sqlite3.connect(self.engine.db)) as db:
            self.assertEqual(db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0],1000000)
            self.assertEqual(db.execute("SELECT count(*) FROM fills").fetchone()[0],0)

    def test_scored_public_books_fees_depth_rollback_and_staleness(self):
        def allocate(client, asset="BTC", percent=100, **extra):
            return self.post(
                client,
                "community/allocation",
                dict(asset=asset, percent=percent, **extra),
            )

        def ranking():
            return self.get(self.second, "community/ranking").json

        self.assertEqual(ranking()["status"], "unavailable")
        self.assertEqual(allocate(self.first).status_code, 503)
        self.snapshot("10", "10", source="fixture sintética inadmisible")
        self.assertEqual(allocate(self.first).status_code, 503)
        self.snapshot("10", "10")
        self.assertEqual(allocate(self.first, percent=110).status_code, 400)
        key = str(uuid4())
        result = allocate(self.first, request_id=key)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(allocate(self.first, request_id=key).json, result.json)
        self.assertEqual(
            allocate(self.first, percent=10, request_id=key).status_code, 409
        )
        held = self.get(self.first, "community/me").json
        self.assertEqual(held["units"], "9.99")
        self.assertEqual(held["cash_chf"], 0)
        self.assertEqual(len(held["trades"]), 1)
        fill = held["trades"][0]
        self.assertEqual(
            (fill["side"], fill["price_chf"], fill["gross_chf"], fill["fee_chf"]),
            ("buy", "10", 99.9, 0.1),
        )
        self.assertEqual(
            (fill["source"], fill["book"]["ask_at"]), (WS_SOURCE, self.now)
        )
        self.assertEqual(self.get(self.second, "community/me").json["trades"], [])
        self.now += 1
        self.snapshot("11", "12", volume="0.001")
        self.assertEqual(allocate(self.first, asset="ETH").status_code, 409)
        self.assertEqual(self.get(self.first, "community/me").json, held)
        board = ranking()
        self.assertEqual(
            (board["participants"], board["source"], board["asof"], board["status"]),
            (2, WS_SOURCE, stamp(self.now), "fresh"),
        )
        self.assertEqual(
            [(x["nickname"], x["equity_chf"], x["return_pct"]) for x in board["items"]],
            [("alice", 109.89, 9.89), ("bob", 100, 0)],
        )
        self.now += 61
        self.assertEqual(ranking()["status"], "stale")
        self.assertEqual(allocate(self.first, percent=0).status_code, 503)
        self.snapshot("11", "12")
        self.assertEqual(allocate(self.first, percent=0).status_code, 200)
        ended = self.get(self.first, "community/me").json
        self.assertEqual(
            (ended["asset"], ended["units"], ended["cash_chf"]), (None, "0", 109.78)
        )
        self.assertEqual(
            (ended["trades"][0]["gross_chf"], ended["trades"][0]["fee_chf"]),
            (109.89, 0.11),
        )
        self.assertEqual(ranking()["items"][0]["pnl_chf"], 9.78)
        with closing(sqlite3.connect(self.engine.db)) as db:
            self.assertEqual(
                db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()[0],
                1000000,
            )
            self.assertEqual(db.execute("SELECT count(*) FROM fills").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
