"""Regression tests for arrival clocks, net accounting and durable risk controls."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sqlite3
import tempfile
import time
import unittest

import numpy as np
import pandas as pd

from qunbit_extension.contracts import CostModel, Instrument, Order, PaperRiskLimits, Quote, timestamp
from qunbit_extension.execution import PaperBroker
from qunbit_extension.persistence import Ledger
from qunbit_extension.data import validate_ohlcv, synthetic_ohlcv, as_of_join, point_in_time_universe
from qunbit_extension.backtesting import backtest_bars, replay_quotes


def at(minute=0, day=1):
    return (datetime(2024, 1, day, 10, tzinfo=timezone.utc) + timedelta(minutes=minute)).isoformat()


def q(minute=0, price=10, *, symbol="A", size=1000, day=1, available=None):
    return Quote(symbol, at(minute, day), price, price, size, size,
                 available_at=available)


class EngineReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "paper.sqlite"
        self.broker = PaperBroker(self.path, costs=CostModel(0, 0, 0))
        for symbol in ("A", "B"):
            self.broker.register_instrument(Instrument(symbol, quantity_step=0.1, min_quantity=0.1))

    def tearDown(self):
        self.broker.close()
        self.tmp.cleanup()

    def buy(self, quantity=3):
        self.broker.submit(Order("entry", "A", "buy", quantity, at()), q())
        self.broker.on_quote(q(1))

    def test_arrival_time_fills_are_not_backdated(self):
        self.broker.submit(Order("entry", "A", "buy", 1, at()), q())
        late = q(1, available=at(3))
        fill = self.broker.on_quote(late)[0]
        self.assertEqual(fill["at"], timestamp(at(3)))
        self.assertEqual(self.broker.snapshot()["observed_at"], timestamp(at(3)))
        self.broker.submit(Order("second", "A", "buy", 1, at(3)), late)
        # Arriving later does not make an older market observation executable.
        self.assertEqual(self.broker.on_quote(q(2, available=at(4))), [])
        self.assertEqual(self.broker.on_quote(q(4, available=at(5)))[0]["at"], timestamp(at(5)))

    def test_order_expires_while_its_quote_is_delayed(self):
        self.broker.submit(Order("entry", "A", "buy", 1, at(), expires_at=at(2)), q())
        self.assertEqual(self.broker.on_quote(q(1, available=at(3))), [])
        self.assertEqual(self.broker.orders()[0]["status"], "expired")

    def test_global_clock_prevents_cross_symbol_time_travel_and_survives_restart(self):
        self.broker.on_quote(q(5))
        with self.assertRaises(ValueError):
            self.broker.on_quote(q(4, symbol="B"))
        self.broker.close()
        self.broker = PaperBroker(self.path, costs=CostModel(0, 0, 0))
        with self.assertRaises(ValueError):
            self.broker.submit(Order("past", "B", "buy", 1, at(4)), q(4, symbol="B"))
        self.assertEqual(self.broker.snapshot()["observed_at"], timestamp(at(5)))

    def test_replay_decision_uses_availability_and_only_visible_prefix(self):
        def decision(prefix, state):
            if len(prefix) == 1:
                return [Order("late", "A", "buy", 1, prefix[-1].available_at)]
            return []
        result = replay_quotes(self.broker, [q(0, available=at(2)), q(3, available=at(4))], decision)
        self.assertEqual(result["outcomes"][0]["at"], timestamp(at(2)))
        self.assertEqual(result["outcomes"][1]["fills"][0]["at"], timestamp(at(4)))

    def test_replay_rejects_backdated_callback(self):
        def decision(prefix, state):
            return [Order("backdated", "A", "buy", 1, prefix[-1].at)]
        with self.assertRaises(ValueError):
            replay_quotes(self.broker, [q(0, available=at(2))], decision)

    def test_restart_cannot_silently_change_costs_or_risk_policy(self):
        self.broker.close()
        with self.assertRaises(ValueError):
            PaperBroker(self.path, costs=CostModel(1, 0, 0))
        # A failed open released its lease; the original policy can reopen.
        self.broker = PaperBroker(self.path, costs=CostModel(0, 0, 0))

    def test_submission_marks_overnight_gap_before_risk_permission(self):
        self.buy(4)
        # submit is allowed to introduce a fresh decision quote, but it must
        # apply the overnight mark and daily loss gate first.
        result = self.broker.submit(Order("add", "A", "buy", 0.1, at(0, 2)), q(0, 8, day=2))
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(self.broker.snapshot()["reason"], "daily_loss_limit")
        self.assertAlmostEqual(self.broker.snapshot()["day_equity"], 100)
        self.assertAlmostEqual(self.broker.snapshot()["equity"], 92)

    def test_concentration_drift_blocks_new_symbol_but_allows_reduction(self):
        self.buy(4)
        self.broker.on_quote(q(2, 20))
        self.assertEqual(self.broker.snapshot()["reason"], "concentration_limit")
        rejected = self.broker.submit(Order("B-entry", "B", "buy", 1, at(2)), q(2, symbol="B"))
        self.assertEqual(rejected["status"], "rejected")
        reduced = self.broker.submit(Order("trim", "A", "sell", 2, at(2)), q(2, 20))
        self.assertEqual(reduced["status"], "accepted")
        self.assertEqual(len(self.broker.on_quote(q(3, 20))), 1)

    def test_stale_other_asset_valuation_blocks_new_risk(self):
        self.buy(3)
        result = self.broker.submit(Order("B-entry", "B", "buy", 1, at(10)), q(10, symbol="B"))
        self.assertEqual(result["status"], "rejected")
        self.assertIn("Stale portfolio", result["reason"])

    def test_nonfinite_reconciliation_fails_closed(self):
        self.broker.submit(Order("entry", "A", "buy", 1, at()), q())
        result = self.broker.reconcile({"A": float("nan")}, 100)
        self.assertFalse(result["matched"])
        self.assertEqual(result["reason"], "reconciliation_invalid_observation")
        self.assertTrue(self.broker.snapshot()["stopped"])
        self.assertEqual(self.broker.orders()[0]["status"], "cancelled")

    def test_reconciliation_obeys_fencing_token(self):
        self.broker.ledger.acquire_lease(self.broker.account_id, "replacement", ttl=60, now=time.time()+61)
        with self.assertRaises(RuntimeError):
            self.broker.reconcile({}, 100)

    def test_round_trip_cash_and_realized_pnl_include_all_costs(self):
        costs = CostModel(commission_bps=100, minimum_commission=2, slippage_bps=100)
        with PaperBroker(self.path, account_id="costs", costs=costs) as b:
            b.submit(Order("buy", "A", "buy", 2, at()), q())
            b.on_quote(q(1))
            self.assertAlmostEqual(b.snapshot()["cash"], 77.8)
            b.submit(Order("sell", "A", "sell", 2, at(1)), q(1))
            b.on_quote(q(2, 11))
            self.assertAlmostEqual(b.snapshot()["cash"], 97.58)
            self.assertAlmostEqual(sum(f["realized_pnl"] for f in b.fills()), -2.42)

    def test_cumulative_partial_order_notional_limit(self):
        limits = PaperRiskLimits(max_order_notional=40, max_symbol_weight=1)
        with PaperBroker(self.path, account_id="partial", costs=CostModel(0,0,0), limits=limits) as b:
            b.submit(Order("buy", "A", "buy", 3, at()), q())
            self.assertEqual(b.on_quote(q(1, size=20))[0]["quantity"], 2)
            self.assertEqual(b.on_quote(q(2, 30)), [])
            self.assertEqual(b.orders()[0]["reason"], "Order notional limit")

    def test_financing_is_idempotent_nonoverlapping_and_updates_risk(self):
        limits, costs = PaperRiskLimits(allow_short=True), CostModel(0, 0, 0, borrow_rate=365)
        with PaperBroker(self.path, account_id="short", limits=limits, costs=costs) as b:
            b.submit(Order("short", "A", "sell", 3, at()), q())
            b.on_quote(q(1))
            self.assertAlmostEqual(b.accrue_financing(1, at(1, 2)), 30)
            cash = b.snapshot()["cash"]
            self.assertAlmostEqual(b.accrue_financing(1, at(1, 2)), 30)
            self.assertEqual(b.snapshot()["cash"], cash)
            self.assertTrue(b.snapshot()["stopped"])
            with self.assertRaises(ValueError):
                b.accrue_financing(1, at(721, 2))
        with PaperBroker(self.path, account_id="short", limits=limits, costs=costs) as b:
            self.assertAlmostEqual(b.accrue_financing(1, at(1, 2)), 30)
            self.assertEqual(b.snapshot()["cash"], cash)

    def test_sql_content_guards_and_nonfinite_model_gate(self):
        ledger = self.broker.ledger
        ledger.remember("one", "semantic", {"x": 1}, at())
        metrics = {"evaluation": "out_of_sample", "samples": 100, "net_score": 1, "max_drawdown": 0.1}
        ledger.register_model("m1", "family", {}, metrics)
        for statement in ("UPDATE memories SET payload='{}' WHERE id='one'",
                          "UPDATE models SET metrics='{}' WHERE id='m1'",
                          "DELETE FROM events",
                          "UPDATE account_runtime SET configuration='{}'"):
            with self.assertRaises(sqlite3.IntegrityError):
                with ledger.transaction() as con:
                    con.execute(statement)
        for label, score, dd in (("text", "NaN", 0.1), ("negative_dd", 1, -0.1), ("boolean", True, 0.1)):
            ledger.register_model(label, "family", {}, {**metrics, "net_score": score, "max_drawdown": dd})
            with self.assertRaises(ValueError):
                ledger.promote_model(label, 0, 0.2)
        # A legacy malformed row with JSON NaN must never pass comparison gates.
        with ledger.transaction() as con:
            con.execute("INSERT INTO models VALUES(?,?,?,?,?,?,?)", ("legacy", "family", "{}",
                '{"evaluation":"out_of_sample","samples":100,"net_score":NaN,"max_drawdown":0.1}', None, "candidate", timestamp(at())))
        with self.assertRaises(ValueError):
            ledger.promote_model("legacy", 0, 0.2)


class DataReviewTests(unittest.TestCase):
    def test_availability_requires_explicit_timezone(self):
        frame = synthetic_ohlcv(4)
        frame["available_at"] = [x.tz_localize(None).isoformat() for x in frame.index]
        with self.assertRaises(ValueError):
            validate_ohlcv(frame)

    def test_asof_join_normalizes_aware_timezones_and_never_uses_future_release(self):
        events = pd.DataFrame({"x": [1, 2]}, index=pd.DatetimeIndex([at(0), at(2)]).tz_convert("Europe/Madrid"))
        releases = pd.DataFrame({"available_at": [at(1)], "value": [5]})
        joined = as_of_join(events, releases)
        self.assertTrue(np.isnan(joined.value.iloc[0]))
        self.assertEqual(joined.value.iloc[1], 5)

    def test_universe_revision_does_not_leave_superseded_open_interval(self):
        membership = pd.DataFrame({"symbol": ["A", "A"], "valid_from": [at(0), at(0)],
            "valid_to": [None, at(4)], "available_at": [at(0), at(3)]})
        self.assertEqual(point_in_time_universe(membership, at(2)), ["A"])
        self.assertEqual(point_in_time_universe(membership, at(5)), [])

    def test_bar_runner_rejects_strategies_whose_order_semantics_it_cannot_preserve(self):
        frame = synthetic_ohlcv(20)
        for strategy in ("dca", "grid", "market_making", "pairs"):
            with self.assertRaises(ValueError):
                backtest_bars(frame, strategy=strategy, warmup=5, data_kind="synthetic")

    def test_static_benchmark_stays_cash_if_minimum_fee_exceeds_budget(self):
        frame = synthetic_ohlcv(20)
        result = backtest_bars(frame, warmup=5, costs=CostModel(0, 100, 0), data_kind="synthetic")
        self.assertEqual(result["benchmark_static_allocation"]["total_return"], 0)


if __name__ == "__main__":
    unittest.main()
