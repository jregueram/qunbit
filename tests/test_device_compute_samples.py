"""Each displayed sample belongs to one actual device, independent of its last heartbeat."""

from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

from backend import cooperative_compute as public
from backend import qwen_peer


class DeviceSamples(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.d = Path(temp.name)
        for account, device in (("one","pad"), ("one","phone"), ("two","pad")):
            qwen_peer.note_ready(self.d, account, device, device, 990)

    def report(self, at=1000):
        return {r["device"]: r for r in qwen_peer.compute_share(self.d,"one",at)["devices"]}

    def test_paper_receipts_are_per_device_even_without_joint_hp_review(self):
        with closing(sqlite3.connect(self.d/"qwen-final.sqlite3")) as db, db:
            qwen_peer.schema(db)
            for seq, acc, dev, issued, expiry, end, duration in (
                    (10, "one", "pad", 600, 650, 612, 11000),
                    (20, "one", "phone", 900, 960, 930, None),
                    (30, "two", "pad", 940, 970, 952, 11400),
                    (40, "one", "pad", 978, 992, None, None),
                    (50, "one", "phone", 1020, 1060, 1030, 9000)):
                db.execute("INSERT INTO peer_leases VALUES (?,?,?,?,?,?,?)",
                           (seq,acc,dev,"fixture",expiry,"WAIT" if end else None,end))
                db.execute("INSERT INTO peer_timings VALUES (?,?,?,?,?,?)",
                           (seq,acc,dev,issued,end if duration else None,duration))
        rows = self.report()
        self.assertTrue(rows["pad"]["online"])
        self.assertEqual(rows["pad"]["paper"], {
            "window_count": 0, "last": dict(seq=10, finished=612, duration_ms=11000, opinion="WAIT"),
            "last_offer": dict(seq=40, issued=978, expires=992, state="expired_without_result")})
        self.assertEqual(rows["phone"]["paper"]["window_count"], 1)
        self.assertEqual(rows["phone"]["paper"]["last"], dict(seq=20, finished=930, duration_ms=None, opinion="WAIT"))
        self.assertEqual(rows["phone"]["paper"]["last_offer"]["state"], "completed")
        self.assertEqual(self.report(980)["pad"]["paper"]["last_offer"]["state"], "open")
        self.assertIsNone(rows["server"]["paper"]["last"])
        self.assertEqual(rows["pad"]["ms"],0)

    def test_controls_require_owner_proposal_and_timely_receipt_and_ignore_replay(self):
        with closing(sqlite3.connect(self.d / "qwen-final.sqlite3")) as db, db:
            db.execute("CREATE TABLE decision_history (id TEXT, at REAL, body TEXT)")
            def append(body):
                return db.execute("INSERT INTO decision_history VALUES(NULL,?,?)",
                                  (900, json.dumps(body))).lastrowid
            def proposal(owner, digest):
                return append({"pretrade_required": {"owner": owner, "request_id": "request-" + digest,
                               "compute_policy": "hp-specialists-on-demand-v1", "digest": digest}})
            def decision(seq, digest, end, **extra):
                receipt = dict(seq=seq, policy="hp-specialists-on-demand-v1", hp_opinion="PASS",
                               status="timely", started=end - .019, finished=end, expires=end + 3,
                               proposal_hash=digest, request_id="request-" + digest,
                               routing_evidence={"native_only": True, "observed": 0})
                append({"pretrade_consensus": dict(receipt, **extra)})
            own, foreign = proposal("one", "own"), proposal("two", "other")
            old, future = proposal("one", "old"), proposal("one", "future")
            decision(old, "old", 700)
            decision(own, "own", 900)
            decision(own, "own", 980)
            decision(foreign, "other", 950)
            decision(future, "future", 1020)
            bad = proposal("one", "wrong")
            decision(bad, "wrong", 970, request_id="different")
            decision(bad, "wrong", 971, proposal_hash="different")
            decision(bad, "wrong", 972, expires=971)
        server = self.report()["server"]
        self.assertEqual(server["controls"], {"window_count": 1, "last": dict(seq=own, finished=900,
                         duration_ms=19, opinion="PASS", native_only=True, observed=0)})
        self.assertEqual(server["paper"], {"window_count": 0, "last": None})

    def test_general_verifies_results_and_scopes_owner_and_clock(self):
        payload = dict(instrument="BTC",source=public.SOURCE,end=599,returns_bp=[1,5])
        good = public.summarize(payload["returns_bp"])
        with closing(public.queue.connect(self.d)) as db, db:
            for key,worker,end,valid in (
                    ("old", public.android_id("one","pad"), 630, True),
                    ("phone-at-cutoff", public.android_id("one","phone"), 700, True),
                    ("phone", public.android_id("one","phone"), 755, True),
                    ("hp", "hp", 710, True),
                    ("corrupted", public.android_id("one","pad"), 950, False),
                    ("other-owner",public.android_id("two","pad"),972,True),
                    ("future",public.android_id("one","pad"),1020,True)):
                db.execute("""INSERT INTO jobs(id,owner,kind,priority,payload,state,created,expires,
                           worker,result,finished) VALUES(?,?,?,10,?,'completed',?,?,?, ?,?)""",
                           (key,public.POOL,public.KIND,json.dumps(payload),end-2,end+180,
                            worker,json.dumps(good if valid else dict(good, sum_bp=-999)),end))
        rows = self.report()
        self.assertEqual(rows["pad"]["general"]["window_count"],0)
        self.assertEqual(rows["pad"]["general"]["last"],dict(id="old", finished=630, end=599,
                                                source=public.SOURCE, instrument="BTC"))
        for device,key in (("phone","phone"),("server","hp")):
            self.assertEqual(rows[device]["general"]["window_count"],1)
            self.assertEqual(rows[device]["general"]["last"]["id"],key)
        self.assertIsNone(rows["pad"]["paper"]["last"])
