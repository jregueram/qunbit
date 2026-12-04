import sqlite3
from contextlib import closing
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents.registry import Registry
from engines.quantum import paper_limits
from engines.quantum.physical import Physical
from engines.quantum.setup_ibm import save_policy
from paper_trading.v2_engine import Engine
from tests.test_physical_quantum import FixtureDevice
from tests.test_v2_engine import Frames


class ProviderDecisions(unittest.TestCase):
    def test_strict_core_waits_and_keeps_cycling_without_four_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_policy(directory, enable=True, decision_quorum="all_four")
            registry = Registry(directory / "registry.sqlite3")
            device, feed = FixtureDevice(), Frames()
            registry.physical = Physical(
                directory, factory=lambda: device, clock=lambda: feed.now
            )
            with patch.object(registry, "news", return_value={"fresh": True}):
                engine = Engine(directory, registry, feed=feed, clock=lambda: feed.now)
                engine.step()
                feed.now += 1
                state = engine.step()
                self.assertEqual(state["fill_count"], 0)
                self.assertIsNotNone(registry.physical.latest)
                self.assertIn("esperando_cuatro_qpu", str(state))
                registry.physical.tick()
                registry.physical.tick()
                feed.now += 16
                self.assertEqual(engine.step()["fill_count"], 0)
                self.assertTrue(paper_limits.strict(engine))

    def test_missing_receipts_do_not_mask_empty_economic_selection(self):
        from paper_trading.v2_opportunities import scan

        def empty_selection(*args, **kwargs):
            result = scan(*args, **kwargs)
            return dict(result, selected=None, unique_feasible=0)

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_policy(directory, enable=True, decision_quorum="all_four")
            registry = Registry(directory / "registry.sqlite3")
            feed = Frames()
            registry.physical = Physical(directory, factory=FixtureDevice, clock=lambda: feed.now)
            with patch.object(registry, "news", return_value={"fresh": True}), patch(
                "paper_trading.v2_engine.scan", side_effect=empty_selection
            ):
                engine = Engine(directory, registry, feed=feed, clock=lambda: feed.now)
                engine.step()
                feed.now += 1
                self.assertEqual(engine.step()["fill_count"], 0)
                with closing(sqlite3.connect(engine.db)) as db:
                    decisions = db.execute("SELECT decisions FROM cycles ORDER BY id DESC LIMIT 1").fetchone()[0]
                self.assertIn("no_eligible_candidate", decisions)
                self.assertNotIn("esperando_cuatro_qpu", decisions)

    def test_partial_or_duplicate_votes_never_make_a_quorum(self):
        votes = [{"provider": name} for name in paper_limits.REQUIRED_PROVIDERS[1:]]
        self.assertEqual(paper_limits.quorum(votes, True)["missing"], [])
        self.assertEqual(paper_limits.quorum(votes, False)["missing"], ["IBM Quantum"])
        self.assertEqual(
            paper_limits.quorum([votes[0]] * 3, True)["missing"],
            ["Open Quantum", "Quandela Cloud"],
        )

    def test_leave_one_out_buy_and_sell_for_each_provider(self):
        names = paper_limits.REQUIRED_PROVIDERS[1:]
        for side in ("buy", "sell"):
            for decisive in names:
                with self.subTest(side=side, decisive=decisive):

                    def scan(bound):
                        qty = bound if side == "buy" else 10 - bound
                        return {"selected": {"quantity": str(qty)}}

                    votes = []
                    for name in names:
                        tight = name == decisive
                        target = (
                            (2 if tight else 7)
                            if side == "buy"
                            else (8 if tight else 3)
                        )
                        votes.append(dict(provider=name, target_pct=target))
                    factual, evidence = paper_limits.compare(
                        votes,
                        side,
                        {"selected": {"quantity": "10"}},
                        scan,
                        lambda order: order["quantity"],
                    )
                    self.assertEqual(factual["selected"]["quantity"], "2")
                    for row in evidence:
                        self.assertEqual(
                            row["before_qty"],
                            "7" if row["provider"] == decisive else "2",
                        )

    def test_expired_evidence_cannot_be_recorded(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(paper_limits.SCHEMA)
            vote = dict(
                provider="IQM Resonance",
                backend="garnet",
                instrument="ETH",
                side="buy",
                job_id="test",
                input_hash="x",
                received=5,
                expires=10,
                before_qty="1",
            )
            paper_limits.record(db, vote, 10, "0")
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM provider_qpu_decisions").fetchone()[0],
                0,
            )
            paper_limits.record(db, vote, 9, "0")
            self.assertEqual(
                db.execute("SELECT outcome FROM provider_qpu_decisions").fetchone()[0],
                "veto_qpu",
            )

    def test_strict_fill_needs_each_provider_for_same_opportunity(self):
        for side, absent in (
            (side, absent)
            for side in ("buy", "sell")
            for absent in (None, *paper_limits.REQUIRED_PROVIDERS)
        ):
            with (
                self.subTest(side=side, absent=absent),
                tempfile.TemporaryDirectory() as tmp,
            ):
                directory = Path(tmp)
                save_policy(directory, enable=True, decision_quorum="all_four")
                registry = Registry(directory / "registry.sqlite3")
                device, feed = FixtureDevice(), Frames()
                if side == "sell":
                    original_warmup = feed.warmup

                    def descending():
                        return {
                            a: [
                                (t, str(2 * feed.mid[a] - Decimal(price)))
                                for t, price in rows
                            ]
                            for a, rows in original_warmup().items()
                        }

                    feed.warmup = descending
                registry.physical = Physical(
                    directory, factory=lambda: device, clock=lambda: feed.now
                )

                def measured(directory, opportunity, instrument, side, now):
                    if not opportunity:
                        return []
                    key, expires, _ = opportunity
                    return [
                        dict(
                            provider=name,
                            backend="fixture-device",
                            job_id="fixture-" + name,
                            instrument=instrument,
                            side=side,
                            input_hash=key,
                            received=now,
                            expires=expires,
                            target_pct=12 if side == "buy" else 0,
                        )
                        for name in paper_limits.REQUIRED_PROVIDERS[1:]
                        if name != absent
                    ]

                with (
                    patch.object(registry, "news", return_value={"fresh": True}),
                    patch.object(paper_limits, "readings", side_effect=measured),
                ):
                    engine = Engine(
                        directory, registry, feed=feed, clock=lambda: feed.now
                    )
                    engine.step()
                    if side == "sell":
                        engine.fund("BTC", "0.1", "fixture-BTC")
                    feed.now += 1
                    self.assertEqual(engine.step()["fill_count"], 0)
                    if absent != "IBM Quantum":
                        registry.physical.tick()
                        registry.physical.tick()
                    feed.now += 1
                    engine.step()
                    feed.now += 1
                    state = engine.step()
                    if absent:
                        self.assertEqual(state["fill_count"], 0)
                    else:
                        self.assertGreater(
                            state["fill_count"], 0, str(state["screen"])[:2000]
                        )
                        for order in state["orders"]:
                            self.assertEqual(order["side"], side)
                            self.assertEqual(order["quantum_job_id"], "fixture-job")
                            self.assertEqual(len(order["provider_measurements"]), 3)
