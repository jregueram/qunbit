"""Public throughput is attributed to installations, independently of slot count."""
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend import cluster_compute as cluster, cooperative_compute as public
from backend.compute_team import snapshot
from backend.pool_resources import DIRECTION
from backend.research_pool import NEWS
from scripts import quant_kernel, risk_kernel


NOW = 200000.
NODE = "a1" * 12


class ClusterTeam(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.jobs = []

    def node(self, nid=NODE, *, age=90, slots=4, state="active", label="EliteBook"):
        cap = dict(threads=4, physical=2, ram_mib=32000, os="Linux", protocol=2,
                   free_mib=24000, plugged=True, temp_c=53, battery_pct=90, cpu_pct=12,
                   unrecognized_field="do-not-forward")
        with cluster.registry(self.root) as db:
            db.execute("""INSERT INTO nodes(id,credential,label,profile,state,seen,capacity,slots,accepted)
                       VALUES(?,?,?,'dedicated',?,?,?,?,999)""",
                       (nid, "secret-" + nid, label, state, NOW-age, json.dumps(cap), slots))

    def job(self, worker, kind, *, age=5, count=0, owner=public.POOL, state="completed",
            created=-12, lease=15, expires=60):
        finished = None if state == "running" else NOW-age
        self.jobs.append((str(len(self.jobs)), owner, kind, state, NOW+created if finished is None else finished-3,
                          NOW+expires, worker, NOW+lease, json.dumps(dict(count=count)), finished))

    def snapshot(self):
        with closing(public.queue.connect(self.root)) as db, db:
            db.executemany("""INSERT INTO jobs(id,owner,kind,priority,payload,state,created,expires,
                               worker,lease_until,token,result,finished)
                               VALUES(?,?,?,10,'{}',?,?,?,?,?,'private-lease',?,?)""", self.jobs)
        peers = dict(devices=[dict(device="server", name="ZBook", last_seen=NOW)])
        return snapshot(self.root, "fixture", peers, NOW)

    def test_four_slots_one_installation_and_local_research_one_hp(self):
        self.node()
        workers = [cluster.worker_id(NODE, i) for i in range(4)]
        for i, kind in enumerate((public.KIND, public.history.KIND, NEWS, DIRECTION,
                                  risk_kernel.KIND, quant_kernel.KIND)):
            self.job(workers[i % 4], kind, age=i, count=17)
        self.job("hp-risk-lab", risk_kernel.KIND)
        self.job("hp-quant-research", quant_kernel.KIND)
        self.job("hp", public.KIND, count=5)
        data = self.snapshot()
        self.assertEqual(data["registered_devices"], 2)
        self.assertEqual(data["recent_devices"], 2)
        self.assertEqual(data["contributing_devices"], 2)
        self.assertEqual(data["public_contributing_devices"], 2)
        self.assertEqual(data["unattributed_workers_5m"], 0)
        self.assertEqual(data["totals_5m"], dict(tasks=9, numerical=8, forecasts=1, returns=22))
        self.assertEqual(data["totals_24h"], data["totals_5m"])
        devices = {row["family"]: row for row in data["devices"]}
        aux = devices["cluster"]
        self.assertEqual(aux["window_5m"], dict(tasks=6, numerical=5, forecasts=1, returns=17))
        self.assertEqual(aux["kinds_5m"], dict(summaries=1, histories=1, forecasts=1, grid=1, news=1, risk=1))
        self.assertEqual(data["kinds_5m"], dict(summaries=2, histories=1, forecasts=1, grid=2, news=1, risk=2))
        self.assertEqual(aux["last_receipt"], NOW)
        self.assertTrue(aux["recent_contact"])
        self.assertEqual(aux["slots"], 0)  # A 90-second contact is not a live 25-second slot grant.
        self.assertEqual(aux["share_pct"], 66.67)
        self.assertEqual(devices["hp"]["window_5m"], dict(tasks=3, numerical=3, forecasts=0, returns=5))
        for raw in (NODE, "dedicated-", "private-lease", "do-not-forward", "credential", "hp-risk-lab",
                    "hp-quant-research"):
            self.assertNotIn(raw, json.dumps(data))

    def test_contact_is_not_a_receipt_and_slots_can_be_throttled(self):
        self.node(age=90.01, slots=1)
        self.node("b2"*12, age=-.01, label="Clock skew")
        self.node("c3"*12, age=7, slots=0, label="Idle")
        # A valid old slot survives a capacity reduction within the reporting window.
        self.job(cluster.worker_id(NODE, 3), risk_kernel.KIND, age=300)
        self.job(cluster.worker_id(NODE, 1), NEWS, age=300.01)
        self.job(cluster.worker_id(NODE, 0), public.KIND, age=86400, count=15)
        self.job(cluster.worker_id(NODE, 0), public.KIND, age=86400.01, count=16)
        self.job(cluster.worker_id(NODE, 0), public.KIND, age=-.01, count=17)
        self.job(cluster.worker_id(NODE, 0), quant_kernel.KIND, owner="private")
        self.job(cluster.worker_id(NODE, 0), risk_kernel.KIND, state="failed")
        data = self.snapshot()
        self.assertEqual(data["registered_devices"], 4)
        self.assertEqual(data["recent_devices"], 2)
        self.assertEqual(data["contributing_devices"], 1)
        self.assertEqual(data["totals_5m"], dict(tasks=1, numerical=1, forecasts=0, returns=0))
        self.assertEqual(data["totals_24h"], dict(tasks=3, numerical=3, forecasts=0, returns=15))
        aux, = [row for row in data["devices"] if row["contributed"]]
        self.assertFalse(aux["recent_contact"])
        self.assertEqual(aux["last_receipt"], NOW-300)
        self.assertEqual(aux["window_24h"], data["totals_24h"])
        self.assertEqual(data["unattributed_24h"]["tasks"], 0)

    def test_revocation_and_unregistered_slots_keep_unattributed_history(self):
        self.node(slots=0, age=130, state="paused")
        retired = "d4"*12
        self.node(retired, state="revoked", label="Removed")
        self.job(cluster.worker_id(NODE, 2), quant_kernel.KIND, age=400)
        self.job(cluster.worker_id(retired, 0), public.KIND, count=7)
        self.job(cluster.worker_id(retired, 0), risk_kernel.KIND)
        self.job(cluster.worker_id(NODE, cluster.MAX_SLOTS), NEWS)
        self.job("removed-worker", DIRECTION, age=301)
        data = self.snapshot()
        self.assertEqual(data["registered_devices"], 2)
        self.assertEqual(data["contributing_devices"], 0)
        self.assertEqual(data["unattributed_workers_5m"], 2)
        self.assertEqual(data["unattributed_5m"], dict(tasks=3, numerical=3, forecasts=0, returns=7))
        self.assertEqual(data["unattributed_24h"], dict(tasks=4, numerical=3, forecasts=1, returns=7))
        self.assertEqual(data["totals_24h"]["tasks"], 5)
        aux, = [row for row in data["devices"] if row["family"] == "cluster"]
        self.assertEqual(aux["window_24h"]["tasks"], 1)
        self.assertNotIn(retired, json.dumps(data))

    def test_active_leases_are_not_completed_work(self):
        self.node()
        worker = cluster.worker_id(NODE, 0)
        for i, kind in enumerate((risk_kernel.KIND, quant_kernel.KIND)):
            self.job(cluster.worker_id(NODE, i), kind, state="running")
        self.job("hp-risk-lab", risk_kernel.KIND, state="running")
        self.job("hp-quant-research", quant_kernel.KIND, state="running")
        self.job("removed-worker", NEWS, state="running")
        for invalid in (dict(lease=0), dict(created=1), dict(expires=0), dict(owner="private")):
            self.job(worker, public.KIND, state="running", **invalid)
        data = self.snapshot()
        self.assertEqual(data["active_tasks"], 5)
        self.assertEqual({row["family"]: row["active_tasks"] for row in data["devices"]},
                         {"cluster": 2, "hp": 2})
        self.assertEqual(data["contributing_devices"], 0)
        self.assertEqual(data["totals_24h"]["tasks"], 0)
        self.assertTrue(all(row["share_pct"] is None for row in data["devices"]))

    def test_verified_and_consumed_use_the_same_node_receipt_and_window(self):
        self.node(age=25)
        worker = cluster.worker_id(NODE, 0)
        with cluster.registry(self.root) as db:
            for ident, age in enumerate((300, 301, 5, 5, 5, 5, 5, 5)):
                self.job(worker, risk_kernel.KIND, age=age)
                db.execute("""INSERT INTO receipts(job,node,worker,kind,finished,usage,sha,validation,source)
                              VALUES(?,?,?,?,?,'{}',?,?,'fresh')""",
                           (str(ident), NODE, worker, risk_kernel.KIND, NOW-age, f"sha-{ident}",
                            "verified" if ident != 7 else "rejected"))
            for ident, nid, age, proof in ((0, NODE, 0, "sha-0"), (1, NODE, 1, "sha-1"),
                                           (2, NODE, 4, "mismatch"), (3, "other", 2, "sha-3"),
                                           (4, NODE, 6, "sha-4"), (5, NODE, -1, "sha-5"),
                                           (7, NODE, 2, "sha-7")):
                db.execute("""INSERT INTO used(job,node,consumer,at,receipt_sha)
                              VALUES(?,?,'study',?,?)""", (str(ident), nid, NOW-age, proof))
        data = self.snapshot()
        aux, = [row for row in data["devices"] if row["family"] == "cluster"]
        self.assertEqual(aux["slots"], 4)
        self.assertEqual(aux["window_5m"]["tasks"], 7)
        self.assertEqual(aux["verified_5m"], 6)
        # Both receipts have a matching consumer. Only one has a consistent chronology.
        self.assertEqual(aux["consumed_5m"], 2)
        self.assertEqual(aux["clock_anomalies_5m"], 1)
        self.assertEqual(aux["consumed_5m"] - aux["clock_anomalies_5m"], 1)

    def test_private_batches_separate_view_from_advisory_and_from_public_work(self):
        from agents import review_bus
        with closing(review_bus.connect(self.root)) as db, db:
            for job, executor, age in (("a", "EliteBook", 300), ("b", "EliteBook", 10),
                                        ("c", "ZBook", 15), ("d", "ZBook", 301), ("e", "ZBook", -1)):
                db.execute("""INSERT INTO batches(id,cycle,created,expires,packet,executor,verified)
                              VALUES(?,'1',?,?,'private-packet',?,?)""",
                           (job, NOW-age-1, NOW-age+30, executor, NOW-age))
            db.executemany("INSERT INTO consumers VALUES(?,?,?)",
                           [("a", "registry", NOW-20), ("a", "role_receipts", NOW-20),
                            ("b", "registry", NOW), ("b", "role_receipts", NOW+1),
                            ("d", "registry", NOW)])
        data = self.snapshot()
        self.assertEqual(data["totals_5m"]["tasks"], 0)
        self.assertEqual(data["contributing_devices"], 0)
        self.assertCountEqual(data["specialists_5m"], [
            dict(executor="EliteBook", batches=2, viewed=2, advisory=1),
            dict(executor="ZBook", batches=1, viewed=0, advisory=0)])
        self.assertNotIn("private-packet", json.dumps(data))
