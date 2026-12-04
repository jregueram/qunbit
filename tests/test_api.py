"""OIDC, dos clientes, aislamiento de la cuenta y veto a órdenes manuales en V0.2."""

from pathlib import Path
import json
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import urlsplit, parse_qs
from unittest.mock import patch
from werkzeug.test import Client
from werkzeug.wrappers import Response
from backend.identity import Settings, Accounts, Denied
from backend.server import Application
from paper_trading.v2_engine import Engine
from agents.registry import Registry


class Access(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.settings = Settings(
            "https://qunbit.test", "client", "fixture", "owner@example.com"
        )
        self.claims = {
            "iss": "https://accounts.google.com",
            "sub": "verified-42",
            "aud": "client",
            "email": "owner@example.com",
            "email_verified": True,
            "hd": "example.com",
        }
        self.accounts = Accounts(
            self.directory / "identity.sqlite3", self.settings, lambda *_: self.claims
        )
        self.roles = Registry(self.directory / "agents.sqlite3")
        self.engine = Engine(self.directory, self.roles)
        app = Application(self.settings, self.accounts, self.engine, self.roles)
        self.pc = Client(app, Response)
        self.tablet = Client(app, Response)
        self.password = "test only complex passphrase"

    def get(self, c, path):
        return c.get(path, base_url=self.settings.origin)

    def post(self, c, path, payload, origin=None):
        return c.post(
            path,
            base_url=self.settings.origin,
            json=payload,
            headers={"Origin": origin or self.settings.origin},
        )

    def test_personal_book_authenticated_http_and_statement_cutoff(self):
        path = "/api/personal-finance"
        self.assertEqual(self.get(self.pc, path).status_code, 401)
        self.register()
        opening = dict(action="account", id="wallet", name="Wallet", kind="cash",
                       currency="CHF", opening="25.50", date="2020-05-01")
        self.assertEqual(self.post(self.pc, path, opening).status_code, 200)
        later = dict(action="movement", id="june-pay", kind="income", account="wallet",
                     amount="10.00", date="2020-06-01")
        self.assertEqual(self.post(self.pc, path, later).status_code, 200)
        report = self.get(self.pc, path+"?month=2020-05")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json["accounts"][0]["balance"], "25.50")
        self.assertEqual(report.json["movements"], [])
        self.assertEqual(report.json["as_of"], "2020-05-31")

    def test_committee_panel_protects_recent_opportunities_and_keeps_vetoes(self):
        from paper_trading.universe_strategy import UniverseStrategy
        path = "/api/committee/opportunities"
        self.assertEqual(self.get(self.pc,path).status_code,401)
        self.register()
        self.assertEqual(self.get(self.pc,path).json["markets"],[])
        worker = UniverseStrategy(self.engine)
        self.engine.universe_strategy = worker
        verdict = {"veto":True,"contributors":[{"id":i,"weight_bps":250} for i in range(1,41)]}
        for cycle in range(50):
            worker.record_committee("fixture:ABC","buy",cycle,cycle,verdict)
        reading={"provider":"fixture","target_pct":0,"job_id":"test"}
        worker.record_committee("fixture:ABC","buy",49,49,verdict,[reading])
        rows=self.get(self.pc,path).json["markets"]
        self.assertEqual(len(rows),48)
        self.assertEqual(rows[0]["provider_measurements"],[reading])
        self.assertTrue(rows[0]["verdict"]["veto"])
        self.assertEqual(rows[-1]["signal_cycle"],2)

    def test_learning_panel_access_and_empty_journals(self):
        path = "/api/learning/evidence"
        self.assertEqual(self.get(self.pc, path).status_code, 401)
        self.register()
        response = self.get(self.pc, path)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json["training"])
        self.assertIn('href="#aprendizaje"', self.get(self.pc, "/").text)
        self.assertFalse((self.directory / "public-learning.sqlite3").exists())

    def test_hybrid_catalogue_requires_owner_and_covers_all_ids(self):
        path = "/api/hybrid/capabilities"
        self.assertIn(self.get(self.pc, path).status_code, (401, 403))
        self.register()
        response = self.get(self.pc, path)
        self.assertEqual(response.status_code, 200)
        items = response.json["items"]
        self.assertEqual({row["id"] for row in items}, {f"F{i:03}" for i in range(1,471)})
        self.assertTrue(all(row["status"] and row["name"] and isinstance(row["limitation"], str) for row in items))

    def begin(self, c):
        res = self.get(c, "/auth/google/start")
        self.assertEqual(res.status_code, 303)
        args = parse_qs(urlsplit(res.location).query)
        self.claims["nonce"] = args["nonce"][0]
        self.assertEqual(args["code_challenge_method"], ["S256"])
        return "/auth/google/callback?code=fixture&state=" + args["state"][0]

    def register(self):
        cb = self.begin(self.pc)
        self.assertEqual(self.get(self.tablet, cb).status_code, 403)
        self.assertEqual(self.get(self.pc, cb).status_code, 303)
        self.assertEqual(self.get(self.pc, cb).status_code, 403)
        res = self.post(self.pc, "/api/register", {"password": self.password})
        self.assertEqual(res.status_code, 200)
        cookie = res.headers.getlist("Set-Cookie")[0]
        for attr in ("__Host-", "HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(attr, cookie)

    def test_quantum_observer_reports_only_public_fields_to_the_owner(self):
        source = self.directory / "quantum-free-pool-status.json"
        report = {"mode":"shadow", "updated_at":"2026-12-03T19:00:00+00:00", "private_key":"never-share",
                  "providers":[dict(provider="Prueba", ready=True, reason="Medición disponible",
                                    state="Completado", job_id="trabajo-1", backend="procesador-1",
                                    shots=128, agreement=False, credentials="never-share")]}
        source.write_text(json.dumps(report),encoding="utf-8")
        self.assertEqual(self.get(self.tablet,"/api/state").status_code,401)
        self.assertEqual(self.get(self.tablet,"/"+source.name).status_code,404)
        self.register()
        state = self.get(self.pc,"/api/state").get_json()["quantum_observer"]
        self.assertEqual(state["providers"][0]["shots"],128)
        self.assertIs(state["providers"][0]["agreement"],False)
        self.assertNotIn("never-share",json.dumps(state))
        source.write_text("invalid",encoding="utf-8")
        state = self.get(self.pc,"/api/state").get_json()["quantum_observer"]
        self.assertEqual(state,{"mode":"shadow","updated_at":None,"providers":[]})

    def test_google_registration_then_email_password_on_both_clients(self):
        self.assertEqual(
            self.post(
                self.tablet, "/api/register", {"password": self.password}
            ).status_code,
            403,
        )
        self.register()
        self.assertEqual(self.get(self.tablet, "/api/state").status_code, 401)
        self.assertEqual(
            self.post(
                self.tablet,
                "/api/login",
                {"email": "OWNER@example.com", "password": self.password},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.get(self.pc, "/api/me").json, self.get(self.tablet, "/api/me").json
        )
        self.assertEqual(
            self.get(self.tablet, "/api/me").json["email"], "owner@example.com"
        )
        self.assertEqual(
            self.post(self.tablet, "/api/control", {"action": "halt"}).status_code, 200
        )
        self.assertTrue(self.get(self.pc, "/api/state").json["halted"])
        for path in ("/api/demo", "/api/pair", "/api/mode"):
            self.assertEqual(self.post(self.pc, path, {}).status_code, 404)
        self.assertEqual(self.post(self.pc, "/api/logout", {}).status_code, 200)
        self.assertEqual(self.get(self.pc, "/api/state").status_code, 401)
        self.assertEqual(self.get(self.tablet, "/api/state").status_code, 200)
        self.assertIn("items", self.get(self.tablet, "/api/news").json)
        cb = self.begin(self.pc)
        self.assertEqual(self.get(self.pc, cb).status_code, 303)
        self.assertEqual(self.get(self.pc, "/api/me").status_code, 200)

    def test_email_only_registration_shared_between_devices(self):
        self.settings = Settings("http://127.0.0.1:8765")
        store = Accounts(self.directory / "local.sqlite3", self.settings)
        app = Application(self.settings, store, self.engine, self.roles)
        pc, tablet = Client(app, Response), Client(app, Response)
        creds = {"email": "user@example.com", "password": self.password}
        config = self.get(pc, "/api/config").json
        self.assertTrue(config["registration_available"])
        self.assertFalse(config["google_available"])
        self.assertEqual(self.post(pc, "/api/register", creds).status_code, 200)
        self.assertEqual(self.post(tablet, "/api/login", creds).status_code, 200)
        self.assertEqual(self.get(pc, "/api/me").json, self.get(tablet, "/api/me").json)
        self.assertEqual(self.post(tablet, "/api/register", creds).status_code, 409)

    def test_remote_signup_verifies_mailbox_before_choosing_password(self):
        self.settings = Settings(
            "https://qunbit.test",
            "client",
            "fixture",
            "owner@example.com",
            "smtp.example.com",
            "sender@example.com",
        )
        notices = []
        store = Accounts(
            self.directory / "mail.sqlite3",
            self.settings,
            lambda *_: self.claims,
            lambda *message: notices.append(message),
        )
        app = Application(self.settings, store, self.engine, self.roles)
        pc, tablet = Client(app, Response), Client(app, Response)
        requested = {"email": "owner@example.com", "password": "old test password only"}
        self.assertEqual(self.post(pc, "/api/register", requested).status_code, 202)
        self.assertFalse(store.has_owner())
        self.assertEqual(self.post(pc, "/api/login", requested).status_code, 401)
        payload = {"password": self.password, "verification_token": notices[0][2]}
        self.assertEqual(self.post(tablet, "/api/register", payload).status_code, 200)
        self.assertEqual(self.post(pc, "/api/register", payload).status_code, 403)
        self.assertEqual(self.post(pc, "/api/login", requested).status_code, 401)
        cb = self.begin(pc)
        self.assertEqual(self.get(pc, cb).status_code, 303)
        self.assertEqual(self.get(pc, "/api/me").status_code, 200)
        self.claims["sub"] = "unrelated-account"
        self.assertEqual(self.get(pc, self.begin(pc)).status_code, 403)

    def test_untrusted_domain_audience_expiry_and_foreign_accounts(self):
        for key, bad in (
            ("sub", ""),
            ("aud", "other"),
            ("iss", "other"),
            ("email", "other@example.com"),
            ("email_verified", False),
            ("nonce", "OTHER"),
        ):
            with self.subTest(key=key):
                cb = self.begin(self.pc)
                val = self.claims[key]
                self.claims[key] = bad
                self.assertEqual(self.get(self.pc, cb).status_code, 403)
                self.claims[key] = val
        self.assertEqual(
            self.post(
                self.pc, "/api/login", {}, origin="https://other.test"
            ).status_code,
            403,
        )
        self.assertEqual(
            self.pc.get("/api/config", base_url="https://other.test").status_code, 403
        )
        cb = self.begin(self.pc)
        with patch("backend.identity.time.time", return_value=10**11):
            self.assertEqual(self.get(self.pc, cb).status_code, 403)

    def test_no_google_configuration_fails_closed(self):
        s = Settings("http://127.0.0.1:8765")
        cfg = Accounts(self.directory / "test.sqlite3", s)
        with self.assertRaises(Denied):
            cfg.begin()
        with self.assertRaises(ValueError):
            Settings("http://external.example")
        with self.assertRaises(Denied):
            cfg.register("invented", None, self.password)

    def test_oidc_library_rejects_bad_signatures_and_wrong_audience(self):
        from datetime import datetime, timezone, timedelta
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from google.auth import crypt, jwt
        from google.oauth2.id_token import verify_oauth2_token
        import json, time

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signing = crypt.RSASigner(key, key_id="fixture")
        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test issuer")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256())
        )

        class Certs:
            status = 200
            data = json.dumps(
                {"fixture": cert.public_bytes(serialization.Encoding.PEM).decode()}
            ).encode()

        claims = {**self.claims, "iat": int(time.time()), "exp": int(time.time()) + 120}
        token = jwt.encode(signing, claims)
        transport = lambda *a, **kw: Certs()
        self.assertEqual(
            verify_oauth2_token(token, transport, "client")["sub"], claims["sub"]
        )
        for invalid, aud in [
            (
                jwt.encode(
                    crypt.RSASigner(
                        rsa.generate_private_key(public_exponent=65537, key_size=2048),
                        key_id="fixture",
                    ),
                    claims,
                ),
                "client",
            ),
            (token, "other"),
        ]:
            from google.auth.exceptions import GoogleAuthError

            with self.assertRaises((ValueError, GoogleAuthError)) as exc:
                verify_oauth2_token(invalid, transport, aud)
            self.assertTrue(
                "signature" in str(exc.exception).lower()
                or "audience" in str(exc.exception).lower()
            )
