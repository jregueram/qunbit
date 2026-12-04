import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from engines.quantum.ibm_provider import BudgetUnavailable
from agents.quantum_allocation import allocation
from engines.quantum.physical import ASYNC_PAPER, REQUIRED, Physical
from engines.quantum.setup_ibm import save_policy
from engines.quantum.strategic import SYMBOL
from market_replay.qpu_contribution import approvals
from paper_trading.v2_market import stamp
from strategies.diversified import WEEK, allocation_problem
from tests.test_physical_quantum import FixtureDevice


class StrategicQPU(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.week = 2969 * WEEK
        self.now = self.week + 123
        self.device = FixtureDevice()
        base_poll = self.device.poll
        self.device.poll = lambda *a: (*base_poll(*a), stamp(self.now - 1), 2)
        self.hist = {
            a: [100 * rate**i for i in range(40)]
            for a, rate in [("BTC", 1.01), ("ETH", 0.98), ("PAXG", 1.02)]
        }
        self.weights = [0.0, 0.0, 0.0]
        self.q = self.engine()

    def engine(self, profile=ASYNC_PAPER):
        save_policy(self.directory, enable=True, profile=profile)
        return Physical(
            self.directory, factory=lambda: self.device, clock=lambda: self.now
        )

    def offer(self, **kw):
        args = {
            "week_end": self.week,
            "known_at": self.now,
            "history": self.hist,
            "current_weights": self.weights,
            "problem": allocation_problem(self.hist, self.weights),
            "source": "Kraken · datos de la prueba",
        }
        return self.q.propose_strategic(**{**args, **kw})

    def complete(self):
        self.q.tick()
        self.now += 3
        self.q.tick()

    def urgent_intraday(self):
        end = self.now - self.now % 300
        series = {"BTC": [(end-(31-i)*300, 100*1.01**i, end) for i in range(32)]}
        _, response = allocation({"source": "fixture", "asof": stamp(self.now), "bars": series})
        key = self.q.prepare(response["allocation"], series)["proposal_batch_hash"]
        self.assertTrue(self.q.request(key, "BTC", "sell", .02, .003))
        return "qunbit-" + key[:40]

    def test_receipt_recovery_weights_and_no_intraday_or_portfolio_effect(self):
        proposal = self.offer()
        key = proposal["input_hash"]
        self.assertEqual(proposal["fallback_weights"], [0.1, 0, 0.3])
        self.assertIsNone(proposal["weights"])
        self.q.tick()
        self.assertEqual(self.q.strategic_status(key)["status"], "pending")
        self.q = self.engine()
        self.now += 3
        self.q.tick()
        res = self.q.strategic_status(key)
        self.assertTrue(res["quality"]["accepted"], res)
        self.assertEqual((res["shots"], sum(res["counts"].values())), (512, 512))
        self.assertEqual(res["weights"], [0.1, 0, 0.3])
        self.assertIsNone(res["fallback_weights"])
        self.assertFalse(res["differs_from_classical"])
        self.assertFalse(res["differs_from_committee"])
        self.assertEqual(res["quality"]["state"], 5)
        self.assertNotIn("target_pct", res["quality"])
        self.assertEqual(res["received_at"], self.now)
        self.assertIsNone(self.q.strategic_status(key, now=self.now - 2)["weights"])
        self.assertIsNone(self.q.strategic_status(key, now=self.week))
        self.q = self.engine()
        self.assertEqual(self.offer()["input_hash"], key)
        self.assertEqual(self.q.strategic_status(key), res)
        self.q.tick()
        self.assertEqual(len(self.device.sent), 1)
        self.assertEqual(self.q.results, {})
        self.assertEqual(self.q.recent_markets(self.now), {})
        self.assertIsNone(self.q.last["job_id"])
        self.assertFalse((self.directory / "paper_v2.sqlite3").exists())
        self.now = self.week + WEEK
        expired = self.q.strategic_status(key)
        self.assertEqual(expired["status"], "expired")
        self.assertIsNone(expired["weights"])
        self.assertIsNone(expired["fallback_weights"])
        self.assertEqual(expired["job_id"], res["job_id"])

    def test_temporal_history_validation_immutability_and_receipt_fingerprint(self):
        for bad in [
            {"week_end": self.week + 1},
            {"known_at": self.now + 1},
            {"history": {**self.hist, "BTC": self.hist["BTC"][:-1]}},
            {
                "problem": dict(
                    allocation_problem(self.hist, self.weights), targets=[1, 0, 0]
                )
            },
        ]:
            with self.subTest(bad=list(bad)), self.assertRaises(ValueError):
                self.offer(**bad)
        p = self.offer()
        with self.assertRaises(ValueError):
            self.offer(source="otro origen")
        self.complete()
        with closing(self.q.connect()) as db, db:
            db.execute("UPDATE jobs SET specs='{}'")
        self.assertEqual(
            self.q.strategic_status(p["input_hash"])["status"], "invalid_evidence"
        )
        self.assertIsNone(self.q.strategic_status(p["input_hash"])["weights"])

    def test_unavailable_pending_expired_quota_and_no_advice_for_strict_profile(self):
        self.q = self.engine(REQUIRED)
        self.device.seconds = 0
        p = self.offer()
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.assertIsNone(p["fallback_weights"])
        self.assertIsNone(self.q.strategic_status(p["input_hash"])["weights"])
        self.assertEqual(self.q.health["schedule"]["stage"], "insufficient_quota")
        self.device.seconds = 600
        self.q.tick()
        self.now = self.week + WEEK + 1
        self.q.tick()
        r = self.q.strategic_status(p["input_hash"])
        self.assertEqual(r["status"], "expired")
        self.assertIsNone(r["weights"])
        self.assertIsNone(r["fallback_weights"])

    def test_noisy_and_forbidden_measurement_never_authorize_portfolio(self):
        p = self.offer()
        self.device.out = [{"010": 512}]
        self.complete()
        r = self.q.strategic_status(p["input_hash"])
        self.assertEqual(r["status"], "inconclusive")
        self.assertEqual(r["quality"]["reason"], "not_classical_optimum")
        self.assertIsNone(r["weights"])
        self.assertEqual(r["fallback_weights"], [0.1, 0, 0.3])

    def test_accepted_zero_exposure_compared_to_both_baselines(self):
        self.hist = {a: [100 * 1.00001**i for i in range(40)] for a in self.hist}
        key = self.offer()["input_hash"]
        self.complete()
        r = self.q.strategic_status(key)
        self.assertEqual(r["weights"], [0, 0, 0], r)
        self.assertEqual(r["classical_weights"], [0, 0, 0])
        self.assertEqual(r["committee_weights"], [0.1, 0.1, 0.3])
        self.assertFalse(r["differs_from_classical"])
        self.assertTrue(r["differs_from_committee"])

    def test_corrupt_pending_study_cannot_send_or_interrupt_intraday_scheduler(self):
        p = self.offer()
        with closing(self.q.connect()) as db, db:
            db.execute("UPDATE strategic_proposals SET inputs='unreadable'")
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.assertEqual(self.q.health["schedule"]["stage"], "awaiting_candidate")
        res = self.q.strategic_status(p["input_hash"])
        self.assertEqual(res["status"], "invalid_evidence")
        self.assertIsNone(res["weights"])

    def test_distinct_portfolio_has_no_urgency_and_cannot_take_intraday_burst(self):
        p = self.offer()
        booked = self.now - 301
        with closing(self.q.connect()) as db, db:
            db.execute(
                "INSERT INTO jobs(input_hash,created,expires,status,specs,job_id,used_seconds) "
                "VALUES('charged',?,?,'failed',?,'spent',6)",
                (booked, self.now - 1, "{}"),
            )
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.assertEqual(self.q.health["schedule"]["stage"], "quota_reserve")
        self.assertEqual(self.q.strategic_status(p["input_hash"])["status"], "queued")

    def test_quota_reserve_limits_network_calls_and_regularly_probes_hardware(self):
        self.offer()
        self.device.remaining = Mock(return_value=600)
        self.device.connection_probe = Mock(return_value=600)
        with closing(self.q.connect()) as db, db:
            db.execute(
                """INSERT INTO jobs(input_hash,created,expires,status,specs,job_id,used_seconds)
                   VALUES('recent',?,?,'completed','{}','real-history-test',6)""",
                (self.now - 301, self.now - 1),
            )
        for _ in range(31):
            self.q.tick()
            self.now += 10
        self.assertEqual(self.device.sent, [])
        self.assertEqual(self.device.connection_probe.call_count, 2)
        self.assertLessEqual(self.device.remaining.call_count, 6)
        self.assertEqual(self.q.health["schedule"]["stage"], "quota_reserve")

    def test_pre_submission_budget_failure_can_recover_same_weekly_fingerprint(self):
        key = self.offer()["input_hash"]
        submit = self.device.submit
        self.device.submit = Mock(side_effect=BudgetUnavailable("quota unavailable before submission"))
        self.q.tick()
        self.assertEqual(self.q.strategic_status(key)["status"], "budget_limit")
        self.device.submit = submit
        self.q = self.engine()
        self.now += 299
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.now += 1
        self.complete()
        self.assertEqual(len(self.device.sent), 1)
        self.assertEqual(self.q.strategic_status(key)["status"], "accepted")
        self.q.tick()
        self.assertEqual(len(self.device.sent), 1)

    def test_exhausted_balance_is_cached_until_published_retry_and_recovers(self):
        self.offer()
        self.device.seconds = 2
        self.device.remaining = Mock(side_effect=lambda: self.device.seconds)
        self.device.connection_probe = Mock(side_effect=lambda: self.device.seconds)
        self.q.tick()
        deadline = self.now + 300
        while self.now < deadline - 5:
            self.now += 5
            self.q.tick()
            self.assertEqual(self.q.health["schedule"]["next_at"], stamp(deadline))
        self.assertEqual(self.device.remaining.call_count, 1)
        self.assertEqual(self.device.connection_probe.call_count, 1)
        self.assertEqual(len(self.device.sent), 0)
        self.device.seconds = 600
        self.now = deadline
        self.q.tick()
        self.assertEqual(self.device.remaining.call_count, 2)
        self.assertEqual(self.device.connection_probe.call_count, 2)
        self.assertEqual(len(self.device.sent), 1)

    def test_priority_and_weekly_evidence_excluded_from_intraday_statistics(self):
        key = self.offer()["input_hash"]
        end = self.now - self.now % 300
        series = {
            "BTC": [(end - (31 - i) * 300, 100 * 1.01**i, end) for i in range(32)]
        }
        _, r = allocation(
            {"source": "fixture", "asof": stamp(self.now), "bars": series}
        )
        opportunity = self.q.prepare(r["allocation"], series)
        intraday = opportunity["proposal_batch_hash"]
        self.assertTrue(self.q.request(intraday, "BTC", "sell", 0.02, 0.003))
        self.complete()
        self.assertEqual(self.device.sent, ["qunbit-" + intraday[:40]])
        self.assertEqual(self.q.strategic_status(key)["status"], "queued")
        # Ordinary quota opens later. The pending weekly study survives the restart.
        self.now += 40000
        self.q = self.engine()
        self.complete()
        self.assertEqual(len(self.device.sent), 2)
        self.assertEqual(self.q.strategic_status(key)["status"], "accepted")
        with closing(self.q.connect()) as db:
            jobs, seen = approvals(db, self.now)
        self.assertEqual(jobs, 1)
        self.assertTrue(seen)

    def test_week_of_continuous_urgent_arrivals_cannot_starve_weekly_after_restart(self):
        key = self.offer()["input_hash"]
        initial = self.now
        self.device.seconds = 563
        for i in range(28):
            self.now = initial + 6*3600*i
            urgent = self.urgent_intraday()
            sent = len(self.device.sent)
            self.complete()
            self.device.seconds -= 2*(len(self.device.sent)-sent)
            if i == 0:
                self.assertEqual(self.device.sent, [urgent])
                self.assertEqual(self.q.strategic_status(key)["status"], "queued")
                self.q = self.engine()
            if i == 1:
                self.assertEqual(self.device.sent[-1], "qunbit-" + key[:40])
                self.assertEqual(self.q.strategic_status(key)["status"], "accepted")
        self.assertEqual(self.device.sent.count("qunbit-" + key[:40]), 1)
        self.now = self.week + WEEK
        self.assertEqual(self.q.strategic_status(key)["status"], "expired")
        with closing(self.q.connect()) as db:
            row = db.execute("SELECT completed,counts FROM jobs WHERE input_hash=?", (key,)).fetchone()
        self.assertLess(row["completed"], self.week + WEEK)
        self.assertIsNotNone(row["counts"])

    def test_one_low_latency_burst_then_regular_slot_protected_without_extra_quota(self):
        with closing(self.q.connect()) as db, db:
            db.execute("INSERT INTO jobs(input_hash,created,expires,status,specs,job_id,used_seconds) "
                       "VALUES('old',?,?,'completed','{}','oldjob',2)", (self.now-301,self.now-1))
        weekly = self.offer()["input_hash"]
        first = self.urgent_intraday()
        self.complete()
        self.assertEqual(self.device.sent, [first])
        self.now += 305
        self.q = self.engine()
        self.urgent_intraday()
        self.q.tick()
        self.assertEqual(len(self.device.sent),1)
        schedule = self.q.health["schedule"]
        self.assertEqual((schedule["stage"],schedule["turn"]), ("quota_reserve","weekly_regular"))
        self.assertTrue(schedule["weekly_regular_reserved"] and schedule["intraday_preemption_used"])
        self.assertIn("plan semanal", self.q.health["reason"])
        self.now += 40000
        self.urgent_intraday()
        self.complete()
        self.assertEqual(self.device.sent, [first,"qunbit-"+weekly[:40]])
        self.assertEqual(self.q.strategic_status(weekly)["status"], "accepted")

    def test_already_waited_weekly_wins_an_open_slot_before_its_first_preemption(self):
        key = self.offer()["input_hash"]
        self.now += 301
        self.urgent_intraday()
        self.complete()
        self.assertEqual(self.device.sent, ["qunbit-"+key[:40]])
        self.assertEqual(self.q.strategic_status(key)["status"], "accepted")

    def test_provider_times_and_exact_shots(self):
        p = self.offer()
        self.device.out = [{"101": 511}]
        self.complete()
        self.assertEqual(self.q.strategic_status(p["input_hash"])["status"], "failed")
        with closing(self.q.connect()) as db, db:
            db.execute(
                "UPDATE jobs SET status='completed',completed=?,counts=?,provider_finished=?",
                (self.now, '{"' + SYMBOL + '":{"101":512}}', stamp(self.now + 4)),
            )
        self.assertEqual(
            self.q.strategic_status(p["input_hash"])["status"], "invalid_evidence"
        )
