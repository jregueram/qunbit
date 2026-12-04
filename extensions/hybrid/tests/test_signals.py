"""Semantic and chronology tests for analytics, proposals and online learning."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal

from qunbit_extension import indicators as ind
from qunbit_extension.analysis import (
    parse_strategy_dsl, evaluate_strategy_dsl, discounted_cash_flow,
    fundamental_ratios, real_return, fx_translate, score_news, macro_events_as_of,
)
from qunbit_extension.models import DelayedOnlineSGD, make_model, make_ensemble, make_calibrated_model
from qunbit_extension.strategies import generate_signals


def candles(n=160, start="2024-01-01 00:30:00+00:00", freq="30min"):
    t = np.arange(n, dtype=float)
    close = 100 + .05 * t + 2 * np.sin(t / 4)
    opening = close + .1 * np.cos(t)
    return pd.DataFrame({"open": opening, "high": np.maximum(opening, close) + .5,
                         "low": np.minimum(opening, close) - .5, "close": close,
                         "volume": 1000 + t * 5 + 80 * np.sin(t)},
                        index=pd.date_range(start, periods=n, freq=freq))


class IndicatorSemantics(unittest.TestCase):
    def test_all_features_are_prefix_invariant(self):
        data = candles(160)
        before = ind.compute_indicators(data.iloc[:120])
        after = ind.compute_indicators(data)
        assert_frame_equal(before, after.iloc[:120])

    def test_rsi_handles_rising_falling_and_flat(self):
        self.assertAlmostEqual(ind.rsi(pd.Series(np.arange(1., 40.))).iloc[-1], 100)
        self.assertAlmostEqual(ind.rsi(pd.Series(np.arange(40., 1., -1))).iloc[-1], 0)
        self.assertAlmostEqual(ind.rsi(pd.Series(np.ones(40))).iloc[-1], 50)

    def test_channel_excludes_scored_bar(self):
        data = candles(30)
        previous_high = data.high.iloc[-21:-1].max()
        data.loc[data.index[-1], "high"] = 10000
        self.assertAlmostEqual(ind.support_resistance(data).resistance.iloc[-1], previous_high)

    def test_pivot_is_reported_at_confirmation_not_in_past(self):
        prices = pd.Series([2., 3., 1., 3., 4.])
        result = ind.confirmed_pivots(prices, left=1, right=1)
        self.assertTrue(pd.isna(result.pivot_low.iloc[2]))
        self.assertEqual(result.pivot_low.iloc[3], 1.)
        assert_frame_equal(result.iloc[:3], ind.confirmed_pivots(prices.iloc[:3], left=1, right=1))

    def test_zero_volume_is_not_invented_vwap(self):
        data = candles(5)
        data["volume"] = 0.
        self.assertTrue(ind.vwap(data).isna().all())

    def test_higher_timeframe_never_exposes_unfinished_bucket(self):
        data = candles(7)
        result = ind.resample_ohlcv(data, "1h", expected_source_interval="30min")
        self.assertEqual(result.index[-1], pd.Timestamp("2024-01-01 03:00:00+00:00"))
        self.assertEqual(len(result), 3)
        joined = ind.align_completed_timeframes(data, result[["close"]])
        self.assertTrue(pd.isna(joined.close_higher.iloc[0]))
        self.assertEqual(joined.close_higher.iloc[2], result.close.iloc[0])
        self.assertEqual(joined.close_higher.iloc[-1], result.close.iloc[-1])

    def test_multi_timeframe_features_are_prefix_invariant(self):
        data = candles(160)
        before = ind.multi_timeframe_features(data.iloc[:119], rules=("1h",))
        after = ind.multi_timeframe_features(data, rules=("1h",))
        assert_frame_equal(before, after.iloc[:119])

    def test_invalid_prices_and_reordered_bars_rejected(self):
        data = candles(10)
        with self.assertRaises(ValueError):
            ind.compute_indicators(data.iloc[::-1])
        data.loc[data.index[-1], "high"] = .1
        with self.assertRaises(ValueError):
            ind.compute_indicators(data)


class ProposalSemantics(unittest.TestCase):
    def test_momentum_produces_a_proposal_not_an_execution(self):
        data = candles(80)
        proposals = generate_signals(data, "momentum", {"lookback": 60, "threshold": .001}, "TEST")
        self.assertEqual(len(proposals), 1)
        self.assertIn("requires_risk_approval", proposals[0].status)
        self.assertIsNone(proposals[0].quantity)

    def test_quotes_require_inventory_and_cash(self):
        data = candles()
        p = {"quantity": 1., "cash": 200., "inventory": 0., "half_spread_bps": 10}
        proposals = generate_signals(data, "market_making", p, "TEST")
        self.assertEqual([x.side for x in proposals], ["buy"])
        p.update(cash=0., inventory=1.)
        self.assertEqual([x.side for x in generate_signals(data, "market_making", p)], ["sell"])
        with self.assertRaises(ValueError):
            generate_signals(data, "grid", {"lower": 80, "upper": 120})

    def test_grid_is_bounded_and_inventory_backed(self):
        data = candles()
        p = {"lower": 80, "upper": 120, "levels": 10, "quantity": .5, "cash": 100, "inventory": .5}
        result = generate_signals(data, "grid", p)
        self.assertEqual(len(result), 2)
        self.assertTrue(result[0].limit_price < data.close.iloc[-1] < result[1].limit_price)
        self.assertEqual(generate_signals(data, "grid", p | {"lower": 20, "upper": 40}), [])

    def test_pair_legs_use_prior_fit_and_require_same_timestamp(self):
        data = candles(80)
        peer = pd.Series(np.linspace(45, 50, 80), index=data.index)
        close = 2 * peer + np.sin(np.arange(80)) * .2
        close.iloc[-1] += 5
        data["open"] = close
        data["close"] = close
        data["high"] = close + .5
        data["low"] = close - .5
        p = {"peer_prices": peer, "peer_symbol": "PEER", "window": 60, "quantity": 1}
        proposals = generate_signals(data, "pairs", p, "MAIN")
        self.assertEqual([x.side for x in proposals], ["sell", "buy"])
        self.assertAlmostEqual(proposals[1].quantity, 2, delta=.05)
        self.assertFalse(proposals[0].metadata["cointegration_verified"])
        self.assertEqual(generate_signals(data, "pairs", p | {"peer_prices": peer.iloc[:-1]}, "MAIN"), [])

    def test_dca_has_explicit_budget_and_schedule(self):
        self.assertEqual(generate_signals(candles(20), "dca", {"budget": 10, "interval_bars": 20}), [])
        proposal = generate_signals(candles(21), "dca", {"budget": 10, "interval_bars": 20})[0]
        self.assertAlmostEqual(proposal.quantity * proposal.reference_price, 10)


class AnalysisSemantics(unittest.TestCase):
    def test_safe_dsl_crossing_and_missing_negation(self):
        spec = {"name": "cross", "buy": {"field": "fast", "op": "cross_above", "field2": "slow"}}
        features = pd.DataFrame({"fast": [1, 3], "slow": [2, 2]})
        self.assertEqual(evaluate_strategy_dsl(spec, features)["action"], "buy")
        missing = {"name": "missing", "buy": {"not": {"field": "rsi", "op": ">", "value": 30}}}
        self.assertEqual(evaluate_strategy_dsl(missing, {})["action"], "hold")
        self.assertFalse(evaluate_strategy_dsl(missing, {})["ready"])

    def test_dsl_rejects_code_attributes_and_duplicate_keys(self):
        attacks = ["__import__('os').system('x')", '{"name":"x","name":"y"}',
                   '{"name":"x","buy":{"field":"price.__class__","op":">","value":1}}',
                   '{"name":"x","buy":{"field":"x","op":">","value":NaN}}',
                   '{"name":"x","code":"print(1)"}']
        for attack in attacks:
            with self.subTest(attack=attack), self.assertRaises(ValueError):
                parse_strategy_dsl(attack)

    def test_conflicting_dsl_rules_hold(self):
        rule = {"field": "rsi", "op": ">", "value": 20}
        result = evaluate_strategy_dsl({"name": "conflict", "buy": rule, "sell": rule}, {"rsi": 50})
        self.assertTrue(result["conflict"])
        self.assertEqual(result["action"], "hold")

    def test_valuation_units_and_missing_data(self):
        expected = 100 / 1.1 + (100 + 100 * 1.02 / (.1 - .02)) / 1.1**2
        result = discounted_cash_flow([100, 100], .1, .02, net_debt=20, shares_outstanding=10)
        self.assertAlmostEqual(result["enterprise_value"], expected)
        self.assertAlmostEqual(result["value_per_share"], (expected-20)/10)
        ratios = fundamental_ratios({"market_cap": 1000, "net_income": -20})
        self.assertIsNone(ratios["price_to_earnings"])
        self.assertIsNone(ratios["enterprise_value"])
        self.assertAlmostEqual(real_return(.1, .05), 1.1/1.05 - 1)
        self.assertEqual(fx_translate(100, 1.2, "EUR", "USD")["translated_amount"], 120)
        with self.assertRaises(ValueError):
            discounted_cash_flow([100], .02, .03)

    def test_news_and_macro_filter_receipt_and_release_time(self):
        item = {"title": "Profit growth", "text": "recovery", "source": "test fixture",
                "source_url": "https://example.test/1", "published_at": "2024-01-01T10:00:00Z",
                "received_at": "2024-01-01T12:00:00Z"}
        self.assertEqual(score_news([item], "2024-01-01T11:00:00Z")["eligible_items"], 0)
        scored = score_news([item, item], "2024-01-01T13:00:00Z")
        self.assertEqual(scored["eligible_items"], 1)
        self.assertGreater(scored["score"], 0)
        self.assertEqual(scored["items"][0]["confidence_kind"], "heuristic_lexicon_coverage")
        event = {"name": "CPI", "actual": 3., "consensus": 2.8, "source": "test fixture",
                 "released_at": "2024-01-01T10:00:00Z", "received_at": "2024-01-01T12:00:00Z"}
        self.assertEqual(macro_events_as_of([event], "2024-01-01T11:00:00Z"), [])


class ModelSemantics(unittest.TestCase):
    def test_factory_estimator_trains_and_ensemble_is_real(self):
        x = np.arange(60, dtype=float).reshape(-1, 1)
        y = (np.arange(60) % 4 < 2).astype(int)
        logistic = make_model("logistic").fit(x, y)
        self.assertEqual(logistic.predict_proba(x[-3:]).shape, (3, 2))
        ensemble = make_ensemble({"logistic": make_model("logistic"), "rf": make_model("rf", n_estimators=5)})
        self.assertEqual(ensemble.fit(x, y).predict(x[-3:]).shape, (3,))
        calibrated = make_calibrated_model(make_model("logistic"), splits=2, gap=1)
        self.assertEqual(calibrated.fit(x, y).predict_proba(x[-2:]).shape, (2, 2))

    def test_online_model_refuses_premature_labels_and_time_travel(self):
        model = DelayedOnlineSGD(["x"])
        first = model.predict_and_queue("a", {"x": 1}, "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z")
        self.assertIsNone(first["prediction"])
        self.assertEqual(model.mature("2024-01-01T12:00:00Z")["trained_now"], 0)
        with self.assertRaises(ValueError):
            model.provide_label("a", 1, "2024-01-01T18:00:00Z")
        self.assertEqual(model.trained_samples, 0)
        model.provide_label("a", 1, "2024-01-02T00:00:00Z")
        self.assertEqual(model.mature("2024-01-02T00:00:00Z")["trained_now"], 1)
        self.assertEqual(model.evaluated_samples, 0)  # cold-start prediction was unavailable
        with self.assertRaises(ValueError):
            model.predict_and_queue("back", [1], "2024-01-01T00:00:00Z", "2024-01-03T00:00:00Z")

    def test_online_checkpoint_preserves_pending_data_and_learning(self):
        model = DelayedOnlineSGD(["x", "y"])
        model.predict_and_queue("a", [1, 5], "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z")
        model.provide_label("a", 1, "2024-01-02T00:00:00Z")
        model.mature("2024-01-02T00:00:00Z")
        prediction = model.predict_and_queue("b", [2, 3], "2024-01-03T00:00:00Z", "2024-01-04T00:00:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            path = model.save(Path(tmp) / "state.json")
            json.loads(path.read_text())
            restored = DelayedOnlineSGD.load(path)
        for learner in (model, restored):
            learner.provide_label("b", 0, "2024-01-04T00:00:00Z")
            learner.mature("2024-01-04T00:00:00Z")
        self.assertEqual(model.metrics(), restored.metrics())
        self.assertEqual(model.evaluated_samples, 1)
        self.assertEqual(model.correct, int(prediction["prediction"] == 0))
        np.testing.assert_array_equal(model.estimator.coef_, restored.estimator.coef_)
        np.testing.assert_array_equal(model.scaler.mean_, restored.scaler.mean_)
        p1 = model.predict_and_queue("c", [4, 6], "2024-01-05T00:00:00Z", "2024-01-06T00:00:00Z")
        p2 = restored.predict_and_queue("c", [4, 6], "2024-01-05T00:00:00Z", "2024-01-06T00:00:00Z")
        self.assertEqual(p1, p2)

    def test_regression_uses_prediction_from_before_label(self):
        model = DelayedOnlineSGD(["x"], task="regression")
        model.predict_and_queue("a", [1], "2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z")
        model.provide_label("a", 2., "2024-01-02T00:00:00Z")
        model.mature("2024-01-02T00:00:00Z")
        recorded = model.predict_and_queue("b", [2], "2024-01-03T00:00:00Z", "2024-01-04T00:00:00Z")
        model.provide_label("b", 3., "2024-01-04T00:00:00Z")
        model.mature("2024-01-04T00:00:00Z")
        self.assertAlmostEqual(model.metrics()["mse"], (recorded["prediction"] - 3.)**2)
        with tempfile.TemporaryDirectory() as tmp:
            restored = DelayedOnlineSGD.load(model.save(Path(tmp) / "reg.json"))
        np.testing.assert_array_equal(model.estimator.coef_, restored.estimator.coef_)


if __name__ == "__main__":
    unittest.main()
