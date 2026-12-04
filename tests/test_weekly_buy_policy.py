"""Causal weekly protection across the native books and the external paper desk."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.diversified_forward import ORIGIN, DiversifiedForward
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from strategies.diversified import WEEK
from tests.test_diversified_forward import Hardware, inputs
from tests.test_universe_strategy import FixtureUniverse
from tests.test_v2_engine import Advisor, Frames


class WeeklyBuyPolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        self.feed = Frames()
        self.advisor = Advisor()
        self.engine = Engine(
            path, self.advisor, feed=self.feed, clock=lambda: self.feed.now
        )
        self.study = DiversifiedForward(
            path, Hardware(), inputs=inputs, clock=lambda: self.feed.now
        )
        self.engine.diversified = self.study
        self.regime([0.10, 0.10, 0.30])

    def regime(self, targets):
        week = int(self.feed.now // WEEK) * WEEK
        self.study.regime = {
            "week_end": week,
            "known": self.feed.now,
            "expires": week + WEEK,
            "targets": targets,
        }

    def quote(self, base, price):
        p = D(str(price))
        book = Book(
            p * D(".9999"),
            p * D("1.0001"),
            D(10000),
            D(10000),
            self.feed.now,
            self.feed.now,
            self.feed.now,
        )
        key = f"gate:{base}_USDT"
        row = {
            "base": base,
            "market_key": key,
            "market_id": f"{base}_USDT",
            "venue": "gate",
            "quote": "USDT",
            "asset_class": "meme" if base == "DOGE" else "crypto",
            "native_depth": book.record(),
            "source": "test",
        }
        return row, book

    def tick(self):
        self.feed.now += 1
        return self.engine.step()

    def test_asset_classes_time_bounds_physical_only_for_its_own_instrument(self):
        self.regime([0.1, 0, 0.3])
        t = self.feed.now
        r = self.study.regime
        physical = {
            "job_id": "test-weekly",
            "decision_frozen_at": t + 2,
            "expires_at": t + 30,
            "weights": [0, 0, 0.3],
        }
        r["receipt"] = physical
        policy = self.study.buy_policy
        for base, cls in [
            ("USD", "fiat"),
            ("GLD", "commodity_etf"),
            ("XAU", "gold"),
            ("XAUT", "gold_token"),
            ("USDC", "stablecoin"),
            ("AAPL", "stock"),
        ]:
            with self.subTest(base=base):
                self.assertEqual(
                    policy(base, cls, t - 1),
                    {"allow": True, "source": "unrelated_asset"},
                )
        self.assertFalse(policy("BTC", "crypto", t - 1)["allow"])
        self.assertEqual(policy("BTC", "crypto", t)["source"], "weekly_trend")
        self.assertEqual(policy("BTC", "crypto", t + 2)["cap_pct"], 0)
        self.assertEqual(policy("BTC", "crypto", t + 2)["expires"], t + 30)
        self.assertEqual(policy("BTC", "crypto", t + 30)["expires"], r["expires"])
        self.assertEqual(policy("BTC", "crypto", t + 29)["job_id"], physical["job_id"])
        self.assertEqual(policy("BTC", "crypto", t + 30)["cap_pct"], 10)
        self.assertEqual(policy("PAXG", "gold_token", t + 6)["cap_pct"], 30)
        self.assertFalse(policy("ETH", "crypto", t + 1)["allow"])
        self.assertTrue(policy("DOGE", "meme", t + 8)["allow"])
        self.assertTrue(policy("SOL", "crypto", t + 8)["allow"])
        self.assertFalse(policy("SOL", "crypto", r["expires"])["allow"])

    def test_new_week_replaces_proposal_and_survives_restart(self):
        self.feed.now = ORIGIN + 500

        def prices(end):
            payload = inputs(end)
            if end > ORIGIN:
                for series in payload["history"].values():
                    series.reverse()
            return payload

        self.study.inputs = prices
        self.study.step()
        start = self.study.buy_policy("BTC", "crypto", self.feed.now)
        self.assertTrue(start["allow"])
        self.feed.now = ORIGIN + WEEK
        self.assertFalse(self.study.buy_policy("BTC", "crypto", self.feed.now)["allow"])
        self.study.step()
        fresh = self.study.buy_policy("BTC", "crypto", self.feed.now)
        self.assertEqual(
            (fresh["week_end"], fresh["source"], fresh["cap_pct"]),
            (ORIGIN + WEEK, "weekly_trend", 0),
        )
        resumed = DiversifiedForward(
            self.engine.directory,
            Hardware(),
            inputs=prices,
            clock=lambda: self.feed.now,
        )
        resumed.step()
        self.assertEqual(resumed.buy_policy("BTC", "crypto", self.feed.now), fresh)

    def test_lookalike_ticker_does_not_inherit_a_crypto_hardware_receipt(self):
        now = self.feed.now
        self.study.regime["receipt"] = {
            "job_id": "weekly-test", "decision_frozen_at": now,
            "expires_at": now + 60, "weights": [0, 0, 0],
        }
        for ticker, kind in [("ETH", "etf"), ("BTC", "equity"), ("PAXG", "tokenized_equity")]:
            with self.subTest(ticker=ticker, kind=kind):
                self.assertEqual(self.study.buy_policy(ticker, kind, now),
                                 {"allow": True, "source": "unrelated_asset"})
        self.assertEqual(self.study.buy_policy("ETH", "crypto", now)["job_id"], "weekly-test")
        ambiguous = self.study.buy_policy("ETH", "meme", now)
        self.assertIsNone(ambiguous["job_id"])
        self.assertEqual(ambiguous["source"], "weekly_crypto_regime")

    def test_core_negative_buy_regime_preserves_fiat_buys_and_crypto_sales(self):
        self.tick()
        self.advisor.intent = "sell"
        bought = self.tick()
        self.assertEqual(bought["decisions"]["BTC"], "filled")
        self.regime([0, 0, 0])
        self.feed.now += 16
        reduced = self.tick()
        self.assertEqual(reduced["decisions"]["BTC"], "filled")
        self.assertEqual(reduced["decisions"]["ETH"], "filled")
        self.advisor.intent = "buy"
        self.tick()
        self.feed.now += 20
        self.feed.mid = {a: p * D("1.0002") for a, p in self.feed.mid.items()}
        state = self.tick()
        self.assertEqual(state["decisions"]["BTC"], "weekly_regime_protection")
        self.assertEqual(state["decisions"]["ETH"], "weekly_regime_protection")
        self.assertEqual(state["decisions"]["EUR"], "filled")
        self.assertEqual(state["decisions"]["USD"], "filled")

    def test_core_sizes_new_buy_using_same_asset_on_another_venue(self):
        row, book = self.quote("BTC", self.feed.mid["BTC"])
        key = row["market_key"]
        with patch.object(
            self.engine.market_orders, "quote_book", return_value=(row, book)
        ):
            q = self.engine.market_orders.preview(key, "buy", "0.019")
            self.engine.market_orders.execute(
                key, "buy", "0.019", "fixture-btc-01", q["quote_id"]
            )
            before = self.tick()
            state = self.tick()
        owned = {
            r["market_key"]: r["value_chf"]
            for r in state["balances"]
            if r["asset"] == "BTC"
        }
        self.assertEqual(owned[key], 950)
        self.assertGreater(owned[None], 0)
        # Compare with equity at the BTC commit, before independent later orders' fees.
        self.assertLessEqual(sum(owned.values()), before["equity_chf"] * 0.10)
        self.assertEqual(state["decisions"]["BTC"], "filled")

    def test_core_rolls_back_if_weekly_permission_changes_before_commit(self):
        self.tick()
        before = self.engine.state()
        previous = self.engine._consider

        def revise(*args, **kwargs):
            result = previous(*args, **kwargs)
            if result == "filled" and args[1] == "BTC":
                self.regime([0, 0, 0])
            return result

        with (
            patch.object(self.engine, "_consider", side_effect=revise),
            self.assertRaisesRegex(ValueError, "semanal"),
        ):
            self.tick()
        self.assertEqual(self.engine.state()["fill_count"], before["fill_count"])
        self.assertEqual(self.engine.state()["cash_chf"], before["cash_chf"])
        retried = self.tick()
        self.assertEqual(retried["decisions"]["BTC"], "weekly_regime_protection")

    def test_one_positive_benchmark_shares_ten_percent_with_other_crypto_and_memes(self):
        self.regime([0.1, 0, 0.3])
        orders = self.engine.market_orders
        doge, book = self.quote("DOGE", 1)
        with patch.object(orders, "quote_book", return_value=(doge, book)):
            quote = orders.preview(doge["market_key"], "buy", "950")
            orders.execute(doge["market_key"], "buy", "950", "manual-meme-950", quote["quote_id"])
        sol, book = self.quote("SOL", 10)
        with patch.object(orders, "quote_book", return_value=(sol, book)):
            quote = orders.preview(sol["market_key"], "buy", "10")
            with self.assertRaisesRegex(Denied, "presupuesto semanal conjunto"):
                orders.execute(sol["market_key"], "buy", "10", "new-crypto-100", quote["quote_id"],
                               committee_receipt={"side": "buy"})
        first = self.tick()
        second = self.tick()
        bitcoin = next(b for b in second["balances"] if b["asset"] == "BTC")
        self.assertGreater(bitcoin["value_chf"], 0)
        self.assertLess(bitcoin["value_chf"], 50)
        self.assertEqual(second["aggregate_risk"]["directional_crypto_chf"], 950 + bitcoin["value_chf"])
        self.assertLessEqual(second["aggregate_risk"]["directional_crypto_chf"], first["equity_chf"] / 10)
        self.assertEqual(self.study.buy_policy("ETH", "crypto", self.feed.now)["cap_pct"], 0)
        self.assertNotIn("crypto_cap_pct", self.study.buy_policy("PAXG", "gold_token", self.feed.now))

    def test_receipt_must_survive_commit_even_if_fallback_has_identical_weights(self):
        self.tick()
        expiry = self.feed.now + 3
        self.study.regime["receipt"] = {
            "job_id": "test-expiring",
            "weights": [0.1, 0.1, 0.3],
            "decision_frozen_at": self.feed.now,
            "expires_at": expiry,
        }
        before = self.engine.state()
        previous = self.engine._consider

        def finish_after_deadline(*args, **kwargs):
            result = previous(*args, **kwargs)
            if result == "filled" and args[1] == "BTC":
                self.feed.now = expiry
            return result

        with (
            patch.object(self.engine, "_consider", side_effect=finish_after_deadline),
            self.assertRaisesRegex(ValueError, "semanal"),
        ):
            self.tick()
        self.assertEqual(self.engine.state()["fill_count"], before["fill_count"])
        retry = self.tick()
        self.assertEqual(retry["decisions"]["BTC"], "filled")
        self.assertEqual(
            retry["screen"]["BTC"]["weekly_policy"]["source"], "weekly_trend"
        )

    def test_universe_blocks_official_class_before_qpu_and_rechecks_after_preview(self):
        self.advisor.committee_for_external = lambda *a, **k: {
            "veto": False,
            "factor": 1,
        }
        self.engine.universe = FixtureUniverse()
        worker = UniverseStrategy(self.engine, clock=lambda: self.feed.now)
        row, b = self.quote("DOGE", 138)
        t, key = self.feed.now, row["market_key"]
        sample = {
            "row": row,
            "book": b,
            "native": b.mid,
            "source": "local fixture",
            "bars": [(t - (31 - i) * 300, 100 * 1.01**i, t) for i in range(32)],
        }
        state = {
            "cash_chf": 10_000,
            "equity_chf": 10_000,
            "signal_cycle": 1,
            "news_gate": {"fresh": True},
        }
        self.regime([0, 0, 0.3])
        p, r = worker.screen(key, sample, state, t)
        self.assertIsNone(p)
        self.assertEqual(
            (r["status"], r["weekly_policy"]["source"]),
            ("weekly_regime_protection", "weekly_crypto_regime"),
        )
        self.regime([0.1, 0, 0])
        p, _ = worker.screen(key, sample, state, t)
        self.assertEqual(p["side"], "buy")
        with patch.object(
            self.engine.market_orders, "quote_book", return_value=(row, b)
        ):
            ticket = self.engine.market_orders.preview(key, "buy", "0.2")
            self.regime([0, 0, 0.3])
            with self.assertRaisesRegex(Denied, "semanal"):
                self.engine.market_orders.execute(
                    key,
                    "buy",
                    "0.2",
                    "test-regime-cross",
                    ticket["quote_id"],
                    committee_receipt={},
                )
            self.engine.market_orders.execute(
                key, "buy", "0.2", "test-manual-cross", ticket["quote_id"]
            )
            sell = self.engine.market_orders.preview(key, "sell", "0.2")
            self.advisor.quantum_profile = "committee_async_qpu"
            sell_decision = {
                "asset": key,
                "side": "sell",
                "veto": False,
                "factor": 1,
                "decision_at": t,
                "expires_at": t + 60,
                "signal_cycle": "1",
                "applied": 1,
                "profile": self.advisor.quantum_profile,
                "quantum_status": "sin_dictamen_qpu",
            }
            receipt = self.engine.market_orders.execute(
                key,
                "sell",
                "0.2",
                "test-sale-cross",
                sell["quote_id"],
                committee_receipt=sell_decision,
            )
            self.assertEqual(
                (receipt["origin"], receipt["side"]), ("automatic", "sell")
            )
        self.assertEqual(self.engine.market_orders.position_units(key), 0)

    def test_external_reselection_of_same_bar_replaces_expired_job_then_fills_once(
        self,
    ):
        self.advisor.committee_for_external = lambda *a, **k: {
            "veto": False,
            "factor": 1,
            "applied": 1,
            "asset": a[1],
            "side": a[2],
        }
        self.advisor.quantum_profile = "committee_async_qpu"
        self.advisor.physical = SimpleNamespace(
            profile=self.advisor.quantum_profile, enabled=False
        )
        self.engine.universe = catalog = FixtureUniverse()
        row, b = self.quote("BTC", 138)
        key, t = row["market_key"], self.feed.now
        catalog.row, catalog.key = {**row, "manual_available": True}, key
        worker = UniverseStrategy(self.engine, clock=lambda: self.feed.now)
        state = {
            "cash_chf": 10_000,
            "equity_chf": 10_000,
            "signal_cycle": 1,
            "news_gate": {"fresh": True},
            "signal_asof": stamp(t),
            "asof": stamp(t),
        }
        sample = {
            "row": row,
            "book": b,
            "native": b.mid,
            "source": "isolated CHF valuation",
            "bars": [(t - (31 - i) * 300, 100 * 1.01**i, t) for i in range(32)],
        }
        op = {
            "assets": {
                key: {"physical_state": "sin_dictamen_qpu", "max_buy_target_pct": 12}
            },
            "proposal_batch_hash": "fixture-batch",
        }
        self.study.regime["receipt"] = {
            "job_id": "test-weekly-previous",
            "weights": [0.1, 0.1, 0.3],
            "decision_frozen_at": t,
            "expires_at": t + 3,
        }
        orders = self.engine.market_orders
        original_execute = orders.execute

        def cross_deadline(*args, **kwargs):
            self.feed.now = t + 4
            return original_execute(*args, **kwargs)

        frozen = []

        def reconsider():
            now = self.feed.now
            context, report = worker.screen(key, sample, state, now)
            self.assertEqual(context["side"], "buy")
            state["balances"]=self.engine.state()["balances"]
            proposals,reports={key:context},{key:report}
            worker.admit_entries({key:sample},proposals,reports,{},now,state)
            context,report=proposals[key],reports[key]
            frozen[:] = [context, report]
            return worker.consider(key, sample, op, state, now, context, report)

        with patch.object(orders, "quote_book", return_value=(row, b)):
            with (
                patch.object(orders, "execute", side_effect=cross_deadline),
                self.assertRaisesRegex(Denied, "semanal"),
            ):
                reconsider()
            self.assertEqual(self.engine.state()["fill_count"], 0)
            with closing(sqlite3.connect(worker.path)) as db:
                pending = db.execute(
                    "SELECT id,status,receipt FROM attempts"
                ).fetchone()
            self.assertEqual(pending[1], "pending")
            self.assertEqual(
                json.loads(pending[2])["weekly_policy"]["job_id"],
                "test-weekly-previous",
            )
            actual = reconsider()
            self.assertEqual(
                (actual["request_id"], actual["status"]), (pending[0], "ejecutada")
            )
            self.assertEqual(
                worker.consider(key, sample, op, state, self.feed.now, *frozen)[
                    "status"
                ],
                "ya_ejecutada",
            )
        with closing(sqlite3.connect(worker.path)) as db:
            rows = db.execute("SELECT status,receipt FROM attempts").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "executed")
        applied = json.loads(rows[0][1])["weekly_policy"]
        self.assertEqual((applied["source"], applied["job_id"]), ("weekly_trend", None))
        with self.engine._conn() as db:
            fills = db.execute("SELECT receipt FROM market_fills").fetchall()
        self.assertEqual(len(fills), 1)
        self.assertEqual(json.loads(fills[0][0])["committee"]["weekly_policy"], applied)
        # A crash can leave only the original pending proposal in the side journal.
        with closing(sqlite3.connect(worker.path)) as db, db:
            db.execute("UPDATE attempts SET status='pending', receipt=?", (pending[2],))
        recovered = UniverseStrategy(self.engine, clock=lambda: self.feed.now)
        with closing(sqlite3.connect(recovered.path)) as db:
            status, proof = db.execute("SELECT status,receipt FROM attempts").fetchone()
        self.assertEqual(status, "executed")
        self.assertEqual(json.loads(proof)["weekly_policy"], applied)
