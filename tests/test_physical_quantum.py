from copy import deepcopy
from datetime import datetime
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from agents.quantum_allocation import allocation
from agents.registry import Registry
from engines.quantum.ibm_provider import SHOTS
from engines.quantum.physical import (
    Physical,
    REQUIRED,
    ASYNC_PAPER,
    bar_hash,
    hardware_permission,
)
from engines.quantum.setup_ibm import save_policy
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import stamp
from paper_trading.v2_opportunities import scan
from tests.test_v2_engine import Frames
from tests.test_v2_quantum import END, bars


class FixtureDevice:
    """Local fixture for transport contracts. It never contacts IBM."""

    def __init__(self):
        self.sent = []
        self.out = None
        self.after_send_error = False
        self.seconds = 600

    def remaining(self):
        return self.seconds

    def usage_of(self, job_id):
        return 5

    def submit(self, tag, specs):
        self.sent.append(tag)
        self.expected = [[round(p * SHOTS) for p in s["probabilities"]] for s in specs]
        for row in self.expected:
            row[row.index(max(row))] += SHOTS - sum(row)
        if self.after_send_error:
            raise TimeoutError()
        return "fixture-job", "fixture-device"

    def find(self, tag):
        return ("fixture-job", "fixture-device") if tag in self.sent else None

    def poll(self, job_id, backend_name, tag):
        return "completed", self.out if self.out is not None else [
            {
                format(i, f"0{(len(row) - 1).bit_length()}b"): n
                for i, n in enumerate(row)
            }
            for row in self.expected
        ]


class HardwareDecisions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.t = END + 2
        self.rows = {
            "BTC": bars([100 * 1.01**i for i in range(32)]),
            "ETH": bars([100 * 0.99**i for i in range(32)]),
        }
        self.device = FixtureDevice()
        save_policy(self.path, enable=True)
        self.q = Physical(self.path, factory=lambda: self.device, clock=lambda: self.t)

    def decision(self, rows=None, demand=True):
        series = rows or self.rows
        _, r = allocation(dict(source="fixture", asof=stamp(self.t), bars=series))
        out = self.q.prepare(r["allocation"], series)
        if demand:
            self.q.request(out["proposal_batch_hash"], "BTC", "buy", 0.02, 0.003)
        return out

    def test_idle_uses_zero_quota_and_remaining_is_checked_for_a_real_prospect(self):
        self.decision(demand=False)
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.device.seconds = 0
        self.decision()
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.assertEqual(self.q.last["status"], "budget_limit")
        self.assertTrue(self.q.last["next_eligible_at"])
        self.assertEqual(self.q.health["schedule"]["next_at"], self.q.last["next_eligible_at"])

    def test_validate_recover_without_resubmit_and_expire_on_new_bar(self):
        self.assertFalse(self.decision()["hardware"]["physical"])
        self.q.tick()
        self.assertEqual(self.q.last["status"], "pending")
        # A new worker recovers the submitted job without another submission.
        self.q = Physical(self.path, factory=lambda: self.device, clock=lambda: self.t)
        self.decision()
        self.q.tick()
        op = self.decision()
        self.assertEqual(self.device.sent.__len__(), 1)
        self.assertTrue(op["hardware"]["physical"])
        self.assertTrue(op["hardware"]["applicable"])
        for a in self.rows:
            row = op["assets"][a]
            self.assertEqual(row["exposure_source"], "qpu")
            self.assertTrue(
                hardware_permission(op, a, self.t, bar_hash(a, "fixture", self.rows[a]))
            )
            self.assertFalse(
                hardware_permission(op, a, self.t + 330, row["input_hash"])
            )
        self.assertEqual(op["assets"]["BTC"]["physical_target_pct"], 12)
        self.assertEqual(op["assets"]["ETH"]["physical_target_pct"], 0)
        corrected = deepcopy(self.rows)
        corrected["BTC"][0] = (corrected["BTC"][0][0], 100.05, END)
        mismatch = self.decision(corrected)
        self.assertTrue(mismatch["hardware"]["applicable"])
        self.assertFalse(
            hardware_permission(
                mismatch, "BTC", self.t, bar_hash("BTC", "fixture", corrected["BTC"])
            )
        )
        self.assertTrue(
            hardware_permission(
                mismatch, "ETH", self.t, bar_hash("ETH", "fixture", corrected["ETH"])
            )
        )
        self.assertEqual(
            mismatch["assets"]["ETH"]["physical_quality"]["batch_assets"], 2
        )
        fake_name = self.decision({"mexc:ETH": corrected["ETH"]}, demand=False)
        self.assertFalse(fake_name["hardware"]["applicable"])

    def test_insufficient_time_to_apply_measurement_waits_for_new_candles(self):
        self.t = END + 310
        self.decision()
        self.q.tick()
        self.assertEqual(self.device.sent, [])
        self.assertEqual(self.q.last["status"], "awaiting_fresh_bar")
        self.t += 1
        self.rows = {
            a: [(t + 300, p, min(known + 300, self.t)) for t, p, known in s]
            for a, s in self.rows.items()
        }
        self.decision()
        self.q.tick()
        self.assertEqual(len(self.device.sent), 1)

    def test_receipt_notifies_both_strategies_and_commit_rechecks_the_exact_asset(self):
        events = [threading.Event(), threading.Event()]
        for event in events:
            self.q.subscribe(event)
        self.decision()
        self.q.tick()
        self.assertFalse(any(event.is_set() for event in events))
        self.q.tick()
        self.assertTrue(all(event.is_set() for event in events))
        fingerprint = bar_hash("ETH", "fixture", self.rows["ETH"])
        self.assertEqual(self.q.accepted_job("ETH", fingerprint, self.t), "fixture-job")
        self.assertIsNone(self.q.accepted_job("BTC", fingerprint, self.t))
        self.assertIsNone(self.q.accepted_job("ETH", fingerprint, self.t + 330))
        for event in events:
            self.q.unsubscribe(event)

    def test_idle_heartbeat_and_reconnection_resume_the_same_job(self):
        self.q.supervised_tick()
        self.assertEqual(self.q.health["status"], "available")
        self.assertTrue(self.q.health["connected"] and self.q.health["available"])
        self.assertEqual(self.q.health["quota_remaining_s"], 600)
        self.assertEqual(self.device.sent, [])
        self.decision()
        self.q.supervised_tick()
        self.assertEqual(self.q.health["active_job_id"], "fixture-job")
        contact = self.q.health["last_contact_at"]
        with patch.object(
            self.device, "poll", side_effect=TimeoutError("nonpublic detail")
        ) as failing:
            self.assertEqual(self.q.supervised_tick(), 2)
            self.assertEqual(self.q.health["status"], "reconnecting")
            self.assertEqual(self.q.health["active_job_id"], "fixture-job")
            self.assertEqual(self.q.health["last_contact_at"], contact)
            self.assertNotIn("nonpublic", self.q.health["reason"])
            self.q.supervised_tick()
            self.assertEqual(failing.call_count, 1)
            self.t += 2
            self.assertEqual(self.q.supervised_tick(), 4)
        self.t += 4
        self.q.supervised_tick()
        self.assertEqual(self.q.last["status"], "completed")
        self.assertEqual(self.q.health["consecutive_failures"], 0)
        self.assertEqual(self.q.health["status"], "available")
        self.assertEqual(len(self.device.sent), 1)

    def test_connection_classifies_authentication_and_zero_quota_separately(self):
        class NoCredentials(Exception):
            status_code = 401

        self.q.factory = lambda: (_ for _ in ()).throw(NoCredentials())
        self.assertEqual(self.q.supervised_tick(), 300)
        self.assertEqual(self.q.health["status"], "credentials_required")
        self.assertFalse(self.q.health["connected"])
        self.q.factory = lambda: self.device
        self.device.seconds = 0
        self.t += 300
        self.q.supervised_tick()
        self.assertTrue(self.q.health["connected"])
        self.assertEqual(self.q.health["status"], "quota_exhausted")
        self.assertFalse(self.q.health["available"])
        self.assertEqual(self.device.sent, [])

    def test_ambiguous_submission_and_invalid_or_tardy_counts(self):
        self.device.after_send_error = True
        self.decision()
        with self.assertRaises(TimeoutError):
            self.q.tick()
        self.device.out = [{"00": 1}, {"11": 511}]
        self.q.tick()
        self.assertEqual(len(self.device.sent), 1)
        self.assertEqual(self.q.last["status"], "failed")
        self.assertFalse(self.decision()["hardware"]["applicable"])

    def test_first_viable_signal_schedules_then_verified_readout_enables_fill(self):
        registry = Registry(self.path / "registry.sqlite3", quantum_profile=REQUIRED)
        feed = Frames()
        registry.physical = Physical(
            self.path, factory=lambda: self.device, clock=lambda: feed.now
        )
        engine = Engine(self.path, registry, feed=feed, clock=lambda: feed.now)
        with patch.object(registry, "news", return_value={"fresh": True}):
            engine.step()
            self.assertIsNone(registry.physical.latest)
            feed.now += 1
            second = engine.step()
            self.assertEqual(second["fill_count"], 0)
            self.assertTrue(
                any(
                    r.get("hardware_candidate", {}).get("preflight") == "eligible"
                    for r in second["screen"].values()
                )
            )
            self.assertIsNotNone(registry.physical.latest)
            registry.physical.tick()
            registry.physical.tick()
            self.assertEqual(len(self.device.sent), 1)
            feed.now += 1
            engine.step()
            feed.now += 1
            fourth = engine.step()
            self.assertGreater(fourth["fill_count"], 0)
            for o in fourth["orders"]:
                self.assertEqual(o["quantum_job_id"], "fixture-job")
                self.assertEqual(o["quantum_source"], "qpu")
            self.assertEqual(fourth["quantum"]["hardware"]["qubits"], 3)

    def test_asynchronous_core_first_signal_and_restart_preserve_idempotency(self):
        save_policy(self.path, enable=True, profile=ASYNC_PAPER)
        feed = Frames()
        registry = Registry(self.path / "async-registry.sqlite3")
        registry.physical = Physical(
            self.path, factory=lambda: self.device, clock=lambda: feed.now
        )
        self.assertEqual(registry.quantum_profile, ASYNC_PAPER)
        with patch.object(registry, "news", return_value={"fresh": True}):
            engine = Engine(self.path, registry, feed=feed, clock=lambda: feed.now)
            engine.step()
            feed.now += 1
            second = engine.step()
            self.assertEqual(second["fill_count"], 4)
            self.assertTrue(
                all(
                    o["quantum_status"] == "sin_dictamen_qpu"
                    and o["quantum_job_id"] is None
                    for o in second["orders"]
                )
            )
            self.assertTrue(
                all(o["committee"]["applied"] > 0 for o in second["orders"])
            )
            self.assertIsNotNone(registry.physical.latest)
            registry.physical.tick()
            registry.physical.tick()
            restored = Engine(self.path, registry, feed=feed, clock=lambda: feed.now)
            feed.now += 17
            restored.step()
            feed.now += 1
            state = restored.step()
            self.assertTrue(state["quantum"]["hardware"]["applicable"])
            self.assertEqual(state["fill_count"], 4)
            self.assertTrue(
                all(o["quantum_status"] == "sin_dictamen_qpu" for o in state["orders"])
            )

    def test_burst_for_a_sell_when_measured_cost_and_quota_allow_it(self):
        self.decision()
        self.q.tick()
        self.q.tick()
        self.t += 300
        self.rows = {
            a: [(t + 300, p, known + 300) for t, p, known in s]
            for a, s in self.rows.items()
        }
        op = self.decision(demand=False)
        self.q.request(op["proposal_batch_hash"], "BTC", "buy", 0.004, 0.003)
        self.q.tick()
        self.assertEqual(len(self.device.sent), 1)
        self.assertEqual(self.q.last["status"], "budget_limit")
        self.assertEqual(self.q.health["schedule"]["stage"], "quota_reserve")
        self.q.request(op["proposal_batch_hash"], "ETH", "sell", -0.004, 0.003)
        self.q.tick()
        self.assertEqual(len(self.device.sent), 2)

    def test_no_physical_evidence_blocks_both_sides_even_with_inventory(self):
        save_policy(self.path, enable=False)
        registry = Registry(self.path / "test.sqlite3", quantum_profile=REQUIRED)
        # Disable the fixture transport; production lacks a configured IBM account.
        registry.physical.enabled = False
        feed = Frames()
        engine = Engine(self.path, registry, feed=feed, clock=lambda: feed.now)
        with patch.object(registry, "news", return_value={"fresh": True}):
            engine.step()
            engine.fund("BTC", "0.01", "deposit-QPU-demo")
            feed.now += 1
            buy = engine.step()
            self.assertTrue(
                all(v == "esperando_qpu" for v in buy["decisions"].values())
            )
            self.assertGreater(sum(x["candidates"] for x in buy["screen"].values()), 0)
            for a in feed.mid:
                feed.mid[a] *= __import__("decimal").Decimal(".88")
            feed.now += 20
            engine.step()
            feed.now += 1
            sell = engine.step()
            self.assertIn("sell", sell["signals"].values())
            self.assertEqual(sell["fill_count"], 0)

    def test_physical_target_controls_both_order_sides(self):
        book = Frames().snapshot()["BTC"]
        path = [float(book.mid) * (0.80 + 0.005 * i) for i in range(32)]
        args = dict(
            now=END,
            signal="buy",
            cash_chf=10_000,
            equity_chf=10_000,
            held_units=0,
            can_buy=True,
            max_buy_target_pct=12,
        )
        self.assertIsNone(
            scan("BTC", path, book, physical_target_pct=-1, **args)["selected"]
        )
        self.assertEqual(
            scan("BTC", path, book, physical_target_pct=4, **args)["selected"][
                "target_pct"
            ],
            4,
        )
        args.update(signal="sell", held_units=0.02)
        self.assertIsNone(
            scan("BTC", path, book, physical_target_pct=12, **args)["selected"]
        )
        self.assertEqual(
            scan("BTC", path, book, physical_target_pct=0, **args)["selected"]["side"],
            "sell",
        )
