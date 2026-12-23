"""Offline contract tests for the pinned specialist channel. All ledgers are temporary."""
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from agents import review_bus as bus, role_advisory
from agents.evidence import Evidence
from agents.registry import Registry
from backend import cluster_compute as cluster
from backend.identity import Denied
from scripts import specialist_kernel as kernel
from scripts.verify_role_coverage import audit


class SpecialistExchange(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1800000000.25
        self.at = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        clock = patch("time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.app = SimpleNamespace(engine=SimpleNamespace(directory=self.root), json=lambda x: x, budget=Mock())
        self.cap = dict(threads=4, free_mib=21000, ram_mib=32000, temp_c=53, plugged=True,
                        battery_pct=100, cpu_pct=15, protocol=2, os="Linux", physical=2)
        self.key = "a" * 64
        self.node = self.enroll(self.key)
        self.pin(self.node)
        self.state = dict(mode="paper", reference="USD", asof=self.at,
                          native_portfolio=dict(reference="USD", mode="paper", orders=["NEVER_SENT"]),
                          _native_ops=dict(at=self.at, health=dict(quick_check="ok", free=5000, bytes=1024),
                                           storage=dict(reviews=90, cycles=5, bytes=1024)))
        self.data = {"policy": Evidence(dict(mode="paper", live_authority=False, secrets_in_sandbox=False),
                                        "diagnóstico", "Control local", self.at)}
        self.prepare()

    def post(self, path, body):
        req = SimpleNamespace(path="/api/cluster/" + path, method="POST")
        return cluster.dispatch(self.app, req, body)

    def enroll(self, key, profile="dedicated"):
        grant = cluster.pair(self.root, profile)
        node = self.post("enroll", dict(code=grant["code"], credential=key, label="Auxiliar de prueba"))
        self.post("claim", dict(credential=key, capacity=self.cap))
        return node["id"]

    def pin(self, node):
        (self.root / bus.OWNER).write_text(json.dumps(dict(node=node, version=kernel.VERSION, enabled=True)))

    def prepare(self):
        bus.produce(self.root, "42", [27, 28, 31], self.state, self.data, self.at)

    def request(self, action="claim", key=None, **kw):
        return self.post(action, dict(credential=key or self.key, specialists={"version":kernel.VERSION, **kw}))

    def complete(self, grant, **changes):
        claims = kernel.calculate(kernel.unpack(grant["packet"]))
        detail = dict(job=grant["job"], token=grant["token"], index=0, count=1, chunk=kernel.pack(claims),
                      usage=dict(at=self.now, ms=3.4, cpu_us=3200, rss_kib=8192))
        return self.request("complete", **{**detail, **changes})

    def row(self):
        with closing(bus.connect(self.root)) as db:
            rows = db.execute("SELECT * FROM batches").fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def registry(self):
        registry = Registry(self.root / "agents.sqlite3")
        self.addCleanup(registry.close)
        with closing(sqlite3.connect(registry.path)) as db, db:
            db.execute("INSERT INTO cycles(cycle,at,digest) VALUES('42',?,'fixture')", (self.at,))
            raw = json.dumps(dict(status="sin datos", summary="Original", source="Registro local", metrics={}))
            db.executemany("INSERT INTO reviews(role,at,output,cycle) VALUES(?,?,?,'42')",
                           [(i, self.at, raw) for i in (12, 27, 28, 31)])
        return registry

    def test_dispatch_fragments_acceptance_consumption_and_replay(self):
        self.prepare()
        grant = self.request()
        self.assertEqual(grant["job"], self.row()["id"])
        self.assertNotEqual(grant["token"], self.row()["token"])
        self.assertIsNone(self.request()["job"])
        packet = kernel.unpack(grant["packet"])
        self.assertNotIn("NEVER_SENT", json.dumps(packet))
        claims = kernel.calculate(packet)
        raw = kernel.pack(claims)
        self.assertEqual(self.complete(grant, count=2, chunk=raw[:30]), {"part":0})
        self.assertIsNone(bus.latest(self.root))
        with self.assertRaises(Denied):
            self.complete(grant, count=2, chunk=raw[:30])
        with self.assertRaises(Denied):
            self.complete(grant, count=3, index=1, chunk=raw[30:])
        reply = self.complete(grant, count=2, index=1, chunk=raw[30:])
        self.assertTrue(reply["accepted"])
        accepted = self.row()
        self.assertIsNone(accepted["used"])
        self.assertIsNone(accepted["fragments"])
        self.assertIsNone(accepted["token"])
        batch = bus.latest(self.root)
        self.assertEqual(batch["reports"], claims)
        self.assertEqual(batch["executor"], "EliteBook")
        self.assertEqual(batch["cycle"], "42")
        self.assertEqual(batch["reports"]["28"]["metrics"]["quick_check"], "ok")
        self.assertEqual(batch["reports"]["31"]["metrics"]["review_rows"], 90)
        with self.assertRaises(Denied):
            self.complete(grant)
        self.assertIsNone(self.request()["job"])
        registry = self.registry()
        registry.suspend(31, True)
        rows = {r["id"]: r for r in registry.list()}
        self.assertEqual(rows[28]["specialist"]["proof"], batch["proof"])
        self.assertTrue(rows[28]["specialist"]["advisory_only"])
        self.assertIsNone(rows[31]["specialist"])
        self.assertIsNone(rows[12]["specialist"])
        used = self.row()["used"]
        self.assertEqual(used, self.now)
        self.now += 2
        registry.list()
        self.assertEqual(self.row()["used"], used)
        self.assertEqual(self.row()["proof"], accepted["proof"])
        self.app.budget.take.assert_called_with("cluster-work", 240)

    def test_stage_is_background_only_paper_bounded_and_deduplicated(self):
        self.addCleanup(bus.LAST.pop, self.root, None)
        with patch.object(bus.threading, "Thread") as thread:
            for state in (dict(self.state, mode="live"), dict(self.state, reference="CHF"),
                          dict(self.state, native_portfolio=None)):
                bus.stage(self.root, "42", {27}, state, self.data, self.at)
            thread.assert_not_called()
            for i in range(2):
                bus.stage(self.root, "42", {27}, dict(self.state, extra="not for export"), self.data, self.at)
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
            self.assertIs(thread.call_args.kwargs["target"], bus.produce)
            self.assertNotIn("extra", thread.call_args.kwargs["args"][3])

    def test_lost_node_partial_delivery_local_recovery_and_expiry(self):
        job = self.request()
        self.complete(job, count=2, chunk=job["packet"][:5])
        self.now += bus.TTL - 1
        bus.recover(self.root, self.now)
        self.assertIsNone(bus.latest(self.root))
        self.now += 2
        bus.recover(self.root, self.now)
        local = bus.latest(self.root)
        self.assertEqual(local["executor"], "ZBook")
        self.assertEqual(local["reports"], kernel.calculate(kernel.unpack(job["packet"])))
        self.assertIsNone(self.row()["used"])
        self.post("claim", dict(credential=self.key, capacity=self.cap))
        with self.assertRaises(Denied):
            self.complete(job)
        bus.recover(self.root, self.now)
        self.assertEqual(bus.latest(self.root)["proof"], local["proof"])
        self.now += bus.AGE
        self.assertIsNone(bus.latest(self.root))
        self.assertIsNone(self.row()["used"])

    def test_invalid_report_is_rejected_then_recomputed(self):
        grant = self.request()
        altered = kernel.calculate(kernel.unpack(grant["packet"]))
        altered["28"]["metrics"]["quick_check"] = "failed"
        self.assertFalse(self.complete(grant, chunk=kernel.pack(altered))["accepted"])
        self.assertIsNotNone(self.row()["failed"])
        self.assertIsNone(self.row()["verified"])
        self.assertIsNone(bus.latest(self.root))
        with self.assertRaises(Denied):
            self.complete(grant)
        self.now += bus.TTL + 1
        bus.recover(self.root, self.now)
        local = bus.latest(self.root)
        self.assertEqual(local["executor"], "ZBook")
        self.assertEqual(local["reports"]["28"]["metrics"]["quick_check"], "ok")

    def test_rejects_usage_and_reservation_mismatch(self):
        grant = self.request()
        with self.assertRaises(Denied):
            self.complete(grant, token="0"*48)
        self.assertFalse(self.complete(grant, usage=dict(at=self.now, ms=-2, cpu_us=1, rss_kib=5))["accepted"])
        self.assertIsNone(bus.latest(self.root))

    def test_private_pin_profile_revocation_and_heartbeat(self):
        other = "b"*64
        self.enroll(other)
        with self.assertRaises(Denied):
            self.request(key=other)
        self.pin(self.enroll("c"*64, profile="balanced"))
        with self.assertRaises(Denied):
            self.request(key="c"*64)
        (self.root / bus.OWNER).unlink()
        with self.assertRaises(Denied):
            self.request()
        self.pin(self.node)
        with self.assertRaises(Denied):
            self.request(version="outdated")
        self.now += 26
        self.assertIsNone(self.request()["job"])
        for conditions in ({"temp_c":78}, {"temp_c":None}, {"free_mib":700}, {"os":"Windows"}, {"plugged":False}):
            self.post("claim", dict(credential=self.key, capacity=dict(self.cap, **conditions)))
            self.assertIsNone(self.request()["job"], conditions)
        self.post("claim", dict(credential=self.key, capacity=self.cap))
        grant = self.request()
        with self.assertRaises(Denied):
            self.complete(grant, key=other)
        cluster.control(self.root, self.node, "revoke")
        with self.assertRaises(Denied):
            self.complete(grant)
        self.assertIsNone(self.row()["verified"])

    def test_specialist_snapshot_and_audit_require_persisted_replay(self):
        registry = self.registry()
        self.assertTrue(self.complete(self.request())["accepted"])
        self.assertIsNone(self.row()["used"])
        self.assertEqual(role_advisory.snapshot(self.root, self.now), "42")
        self.assertEqual(self.row()["used"], self.now)
        self.assertEqual(registry.committees("42"), {})
        with closing(sqlite3.connect(registry.path)) as db:
            self.assertEqual(json.loads(db.execute("SELECT output FROM reviews WHERE role=28").fetchone()[0])
                             ["summary"], "Original")
        with closing(role_advisory.connect(self.root)) as db:
            sources = {r["role"]:json.loads(r["source_json"]) for r in db.execute("SELECT * FROM role_receipts")}
        self.assertNotIn("review_receipt",sources[12])
        self.assertEqual(sources[28]["review_receipt"], self.row()["proof"])
        self.now += bus.AGE + 1
        self.assertIsNone(bus.latest(self.root))
        self.assertEqual(audit(self.root, "42")["cycle"], "42")
        # Even a matching hash of an altered local copy cannot replace the verified report.
        modified = json.dumps(dict(sources[28], summary="altered"))
        with closing(role_advisory.connect(self.root)) as db, db:
            db.execute("UPDATE role_receipts SET source_json=?,fingerprint=? WHERE role=28",
                       (modified, sha256(modified.encode()).hexdigest()))
        with self.assertRaises(ValueError):
            audit(self.root, "42")

    def test_metadata_changes_are_not_consumable(self):
        self.assertTrue(self.complete(self.request())["accepted"])
        original = self.row()
        for field, invalid in (("cycle", "43"), ("proof", "0"*64), ("usage", "{}"),
                               ("result", kernel.pack({})), ("packet", kernel.pack({}))):
            with self.subTest(field=field):
                with closing(bus.connect(self.root)) as db, db:
                    db.execute(f"UPDATE batches SET {field}=?", (invalid,))
                self.assertIsNone(bus.latest(self.root))
                with closing(bus.connect(self.root)) as db, db:
                    db.execute(f"UPDATE batches SET {field}=?", (original[field],))

    def test_audit_replays_even_with_updated_local_hashes(self):
        self.registry()
        self.assertTrue(self.complete(self.request())["accepted"])
        role_advisory.snapshot(self.root, self.now)
        row = self.row()
        reports = kernel.unpack(row["result"])
        reports["28"]["metrics"]["quick_check"] = "failed"
        proof = kernel.digest([row["id"],row["node"],row["executor"],reports,
                               json.loads(row["usage"]),row["verified"]])
        with closing(bus.connect(self.root)) as db, db:
            db.execute("UPDATE batches SET result=?,proof=?", (kernel.pack(reports),proof))
        with closing(role_advisory.connect(self.root)) as db, db:
            for role, report in reports.items():
                raw = json.dumps(dict(report, review_receipt=proof), sort_keys=True, separators=(",",":"))
                db.execute("UPDATE role_receipts SET source_json=?,fingerprint=? WHERE role=?",
                           (raw,sha256(raw.encode()).hexdigest(),int(role)))
        with self.assertRaisesRegex(ValueError,"conciliar el lote"):
            audit(self.root, "42")
