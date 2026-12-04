"""Independent financial identities, constraints and leakage boundary tests."""
import unittest
from itertools import product

import numpy as np

from qunbit_extension import portfolio, risk, valuation, validation


class PortfolioTests(unittest.TestCase):
    def test_minimum_variance_analytic_solution(self):
        cov = np.diag([0.01, 0.04])
        w = portfolio.mean_variance_weights([0, 0], cov)
        np.testing.assert_allclose(w, [0.8, 0.2], atol=1e-6)
        capped = portfolio.mean_variance_weights([0, 0], cov, bounds=(0, 0.6))
        np.testing.assert_allclose(capped, [0.6, 0.4], atol=1e-6)

    def test_turnover_penalty_can_preserve_current_allocation(self):
        w = portfolio.mean_variance_weights([0.01, 0.02], np.diag([0.01, 0.01]),
                                            current_weights=[0.6, 0.4], turnover_penalty=1)
        np.testing.assert_allclose(w, [0.6, 0.4], atol=1e-6)

    def test_optimizer_rejects_bad_covariance_and_infeasible_bounds(self):
        with self.assertRaises(ValueError):
            portfolio.mean_variance_weights([0, 0], [[1, 2], [2, 1]])
        with self.assertRaises(ValueError):
            portfolio.mean_variance_weights([0, 0], np.eye(2), bounds=(0, 0.4))
        with self.assertRaises(RuntimeError):
            portfolio.mean_variance_weights([0.01, 0.02], np.eye(2), target_return=0.1)

    def test_cvar_chooses_deterministic_asset(self):
        r = np.array([[0.02, 0.005], [-0.1, 0.005], [0.04, 0.005], [-0.05, 0.005]])
        np.testing.assert_allclose(portfolio.cvar_weights(r, confidence=0.75), [0, 1], atol=1e-8)
        with self.assertRaises(RuntimeError):
            portfolio.cvar_weights(r, target_return=0.1)

    def test_risk_parity_diagonal_analytic_solution(self):
        cov = np.diag([0.04, 0.09])
        w = portfolio.risk_parity_weights(cov)
        np.testing.assert_allclose(w, [0.6, 0.4], atol=1e-5)
        contributions = w * (cov @ w)
        self.assertAlmostEqual(contributions[0], contributions[1], places=7)

    def test_qubo_matches_original_objective_for_every_bit_string(self):
        mu = np.array([0.01, 0.03, -0.02])
        cov = np.diag([0.04, 0.09, 0.16])
        q, offset = portfolio.portfolio_qubo(mu, cov, 2, risk_aversion=3, penalty=2,
                                             linear_constraints=[([1, 0, 1], 1, 4)])
        for bits in product([0, 1], repeat=3):
            x = np.asarray(bits)
            expected = 3 * (x / 2) @ cov @ (x / 2) - mu @ (x / 2)
            expected += 2 * (x.sum() - 2) ** 2 + 4 * (x[0] + x[2] - 1) ** 2
            self.assertAlmostEqual(portfolio.qubo_energy(bits, q, offset), expected, places=12)

    def test_cardinality_search_and_heuristics_keep_exact_count(self):
        mu = [0.1, 0.2, 0.3, 0.4]
        cov = np.eye(4) * 0.01
        exact = portfolio.select_cardinality(mu, cov, 2)
        self.assertEqual(list(exact["selected"]), [2, 3])
        self.assertTrue(exact["optimality_proven"])
        for method in ("local", "annealing"):
            result = portfolio.select_cardinality(mu, cov, 2, method=method, steps=100, seed=3)
            self.assertEqual(np.count_nonzero(result["weights"]), 2)
            self.assertAlmostEqual(result["weights"].sum(), 1)
            self.assertFalse(result["optimality_proven"])
        with self.assertRaises(ValueError):
            portfolio.select_cardinality(np.zeros(30), np.eye(30), 15)

    def test_public_optimizer_api_and_nan_rejection(self):
        r = np.random.default_rng(1).normal(0.001, 0.01, (100, 4))
        for method in ("mean_variance", "min_variance", "cvar", "risk_parity", "equal_weight"):
            w = portfolio.optimize_weights(r, method)
            self.assertEqual(w.shape, (4,))
            self.assertAlmostEqual(w.sum(), 1, places=6)
            self.assertTrue(np.all(w >= -1e-8))
        r[0, 0] = np.nan
        with self.assertRaises(ValueError):
            portfolio.optimize_weights(r)

    def test_rebalance_accounts_for_cost_and_cash(self):
        plan = portfolio.rebalance_plan([0.5, 0.5], [1, 0], 100, fee_bps=100)
        self.assertAlmostEqual(plan["post_equity"], 100 / 1.01, places=10)
        self.assertAlmostEqual(plan["post_equity"] + plan["cost"], 100)
        self.assertAlmostEqual(-sum(plan["trade_notionals"]) - plan["cost"], plan["post_cash"])
        partial = portfolio.rebalance_plan([0, 0], [0.2, 0.3], 100, fee_bps=10)
        self.assertAlmostEqual(100 - sum(partial["trade_notionals"]) - partial["cost"], partial["post_cash"])

    def test_calendar_and_drift_triggers(self):
        self.assertFalse(portfolio.should_rebalance("2026-01-20", "2026-01-01"))
        self.assertTrue(portfolio.should_rebalance("2026-02-01", "2026-01-31"))
        self.assertTrue(portfolio.should_rebalance("2026-01-20", "2026-01-01",
                                                   current_weights=[0.6, 0.4], target_weights=[0.5, 0.5],
                                                   drift_threshold=0.05))


class RiskTests(unittest.TestCase):
    def test_expected_shortfall_fractional_tail_mass(self):
        result = risk.historical_var_cvar([-0.1, 0, 0.1, 0.2], confidence=0.625)
        self.assertAlmostEqual(result["var"], 0)
        self.assertAlmostEqual(result["cvar"], 0.1 / 1.5)
        self.assertLess(risk.historical_var_cvar([0.01, 0.02])["cvar"], 0)

    def test_drawdown_includes_recovery(self):
        result = risk.drawdown([100, 120, 90, 120, 100])
        self.assertAlmostEqual(result["max_drawdown"], 0.25)
        self.assertEqual((result["peak_index"], result["trough_index"], result["recovery_index"]), (1, 2, 3))
        self.assertAlmostEqual(risk.drawdown([100, 0])["max_drawdown"], 1)

    def test_kelly_and_stop_position_sizing(self):
        self.assertAlmostEqual(risk.fractional_kelly(0.6, 1, fraction=0.25), 0.05)
        self.assertEqual(risk.fractional_kelly(0.4, 1), 0)
        self.assertEqual(risk.position_size(10000, 0.01, 50, 45, lot_size=3), 18)
        self.assertEqual(risk.position_size(10000, 0.01, 50, 55, side="short", max_notional=500), 10)
        with self.assertRaises(ValueError):
            risk.position_size(10000, 0.01, 50, 51)

    def test_exposure_and_stress(self):
        w = [0.4, -0.2, 0.4]
        report = risk.exposure_report(w, covariance=np.eye(3), groups=["A", "B", "A"])
        self.assertAlmostEqual(report["net_exposure"], 0.6)
        self.assertAlmostEqual(report["gross_exposure"], 1)
        self.assertAlmostEqual(report["hhi"], 0.36)
        self.assertAlmostEqual(report["groups"]["A"]["gross"], 0.8)
        result = risk.stress_test(w, [[-0.1, -0.1, -0.1]], equity=100)
        self.assertAlmostEqual(result["worst_pnl"], -6)

    def test_monte_carlo_reproducibility_and_zero_risk(self):
        result = risk.monte_carlo_risk([0, 0], np.zeros((2, 2)), [0.5, 0.5], simulations=100)
        self.assertEqual(result["cvar"], 0)
        a = risk.monte_carlo_risk([0.001], [[0.0001]], [1], simulations=100, seed=77)
        b = risk.monte_carlo_risk([0.001], [[0.0001]], [1], simulations=100, seed=77)
        np.testing.assert_array_equal(a["returns"], b["returns"])

    def test_risk_checks_fail_closed_and_threshold_is_inclusive(self):
        kwargs = dict(equity=100, peak_equity=100, day_start_equity=100, data_age_seconds=0)
        self.assertTrue(risk.check_risk([0.25] * 4, **kwargs)["allowed"])
        self.assertFalse(risk.check_risk([np.nan], **kwargs)["allowed"])
        self.assertIn("manual_kill", risk.check_risk([0.25] * 4, manual_kill=True, **kwargs)["reasons"])
        kwargs["equity"] = 80
        self.assertIn("drawdown_limit", risk.check_risk([0.25] * 4, **kwargs)["reasons"])


class ValuationTests(unittest.TestCase):
    def test_black_scholes_reference_and_put_call_parity(self):
        self.assertAlmostEqual(valuation.black_scholes(100, 100, 1, 0.05, 0.2), 10.450583572185565, places=10)
        c = valuation.black_scholes(100, 105, 2, 0.04, 0.3, dividend=0.02)
        p = valuation.black_scholes(100, 105, 2, 0.04, 0.3, dividend=0.02, option="put")
        self.assertAlmostEqual(c - p, 100 * np.exp(-0.02 * 2) - 105 * np.exp(-0.04 * 2), places=11)

    def test_analytic_greeks_against_finite_differences(self):
        s, k, t, r, v, h = 100, 105, 1.5, 0.03, 0.25, 1e-3
        g = valuation.black_scholes_greeks(s, k, t, r, v)
        f = valuation.black_scholes
        self.assertAlmostEqual(g["delta"], (f(s+h,k,t,r,v)-f(s-h,k,t,r,v))/(2*h), places=6)
        self.assertAlmostEqual(g["gamma"], (f(s+h,k,t,r,v)-2*f(s,k,t,r,v)+f(s-h,k,t,r,v))/h**2, places=6)
        self.assertAlmostEqual(g["vega"], (f(s,k,t,r,v+h)-f(s,k,t,r,v-h))/(2*h), places=3)
        self.assertAlmostEqual(g["theta"], -(f(s,k,t+h,r,v)-f(s,k,t-h,r,v))/(2*h), places=5)

    def test_expiry_zero_volatility_and_implied_vol_round_trip(self):
        self.assertEqual(valuation.black_scholes(110, 100, 0, 0.05, 0.2), 10)
        self.assertAlmostEqual(valuation.black_scholes(100, 100, 1, 0.05, 0), 100 - 100*np.exp(-0.05))
        price = valuation.black_scholes(100, 100, 1, 0.05, 0.27)
        self.assertAlmostEqual(valuation.implied_volatility(price, 100, 100, 1, 0.05), 0.27, places=10)
        with self.assertRaises(ValueError):
            valuation.implied_volatility(200, 100, 100, 1, 0.05)

    def test_binomial_converges_and_american_put_dominates(self):
        bs = valuation.black_scholes(100, 100, 1, 0.05, 0.2)
        cr = valuation.binomial_option_price(100, 100, 1, 0.05, 0.2, steps=800)
        self.assertLess(abs(bs-cr), 0.005)
        eur = valuation.binomial_option_price(80, 100, 1, 0.05, 0.2, option="put")
        amer = valuation.binomial_option_price(80, 100, 1, 0.05, 0.2, option="put", american=True)
        self.assertGreaterEqual(amer, eur)
        self.assertGreaterEqual(amer, 20)

    def test_option_monte_carlo_and_pair_standard_error(self):
        result = valuation.monte_carlo_option_price(100, 100, 1, 0.05, 0.2, simulations=50000, seed=17)
        bs = valuation.black_scholes(100, 100, 1, 0.05, 0.2)
        self.assertLess(abs(result["price"]-bs), 4 * result["standard_error"])
        with self.assertRaises(ValueError):
            valuation.monte_carlo_option_price(100, 100, 1, 0.05, 0.2, simulations=101)

    def test_bond_par_yield_and_duration(self):
        self.assertAlmostEqual(valuation.bond_price(100, 0.05, 10, 0.05), 100, places=10)
        price = valuation.bond_price(100, 0.04, 5, 0.07)
        self.assertAlmostEqual(valuation.bond_yield(price, 100, 0.04, 5), 0.07, places=10)
        d = valuation.bond_duration(100, 0, 5, 0.04)
        self.assertAlmostEqual(d["macaulay_duration"], 5)
        h = 1e-5
        derivative = (valuation.bond_price(100, 0, 5, 0.04+h)-valuation.bond_price(100, 0, 5, 0.04-h))/(2*h)
        self.assertAlmostEqual(-derivative/d["price"], d["modified_duration"], places=6)

    def test_forward_and_fx_identities(self):
        fair = valuation.fx_forward(1.1, 1, 0.05, 0.02)
        self.assertAlmostEqual(fair, 1.1*np.exp(0.03))
        self.assertAlmostEqual(valuation.forward_value(1.1, fair, 1, 0.05, income_yield=0.02), 0)
        self.assertAlmostEqual(valuation.fx_option_price(1.1, 1.1, 1, 0.05, 0.02, 0.2),
                               valuation.black_scholes(1.1, 1.1, 1, 0.05, 0.2, dividend=0.02))


class ValidationTests(unittest.TestCase):
    def test_net_costs_and_metrics_have_explicit_units(self):
        net = validation.apply_transaction_costs([0.1, -0.1], [1, 2], fee_bps=10, slippage_bps=10)
        np.testing.assert_allclose(net, [0.098, -0.104])
        m = validation.performance_metrics([0.1, -0.1], periods_per_year=2, trade_pnls=[10, -5, 0])
        self.assertAlmostEqual(m["total_return"], -0.01)
        self.assertAlmostEqual(m["cagr"], -0.01)
        self.assertAlmostEqual(m["max_drawdown"], 0.1)
        self.assertAlmostEqual(m["profit_factor"], 2)
        self.assertAlmostEqual(m["win_rate"], 1/3)
        self.assertAlmostEqual(m["expectancy"], 5/3)
        self.assertEqual(m["pnl_statistics_basis"], "trades")

    def test_total_loss_and_initial_drawdown(self):
        m = validation.performance_metrics([-0.2, 0.1], periods_per_year=2)
        self.assertAlmostEqual(m["max_drawdown"], 0.2)
        m = validation.performance_metrics([-1, 0], periods_per_year=2)
        self.assertEqual(m["total_return"], -1)
        self.assertEqual(m["cagr"], -1)

    def test_walkforward_never_trains_on_test_or_gap(self):
        splits = validation.walk_forward_splits(30, 10, 5, gap=2)
        for train, test in splits:
            self.assertLess(train.max() + 2, test.min())
            self.assertEqual(len(train), 10)
            self.assertEqual(len(test), 5)
        self.assertEqual(splits[0][1][0], 12)

    def test_purging_removes_label_overlap_and_embargo(self):
        n = 30
        ends = np.minimum(np.arange(n) + 3, n - 1)
        splits = validation.purged_kfold_splits(n, n_splits=5, event_ends=ends, embargo=2)
        for train, test in splits:
            start, end = test.min(), ends[test].max()
            for i in train:
                self.assertFalse(i <= end and ends[i] >= start)
                self.assertFalse(end < i <= end + 2)

    def test_block_bootstrap_is_seeded_and_has_original_length(self):
        r = np.arange(20, dtype=float)
        a = validation.block_bootstrap(r, block_size=4, n_bootstrap=100, seed=4)
        b = validation.block_bootstrap(r, block_size=4, n_bootstrap=100, seed=4)
        np.testing.assert_array_equal(a["estimates"], b["estimates"])
        self.assertEqual(a["observed"], 9.5)
        sizes = validation.block_bootstrap(r, block_size=7, n_bootstrap=10, statistic=len)
        np.testing.assert_array_equal(sizes["estimates"], np.full(10, len(r)))

    def test_psr_and_dsr_decrease_with_multiple_testing(self):
        r = np.random.default_rng(2).normal(0.001, 0.02, 200)
        psr = validation.probabilistic_sharpe(r)
        dsr = validation.deflated_sharpe(r, n_trials=100, trials_sharpe_std=0.1)
        self.assertTrue(0 <= dsr["probability"] < psr["probability"] <= 1)
        self.assertAlmostEqual(validation.deflated_sharpe(r, n_trials=1)["probability"], psr["probability"])
        with self.assertRaises(ValueError):
            validation.deflated_sharpe(r, n_trials=100)

    def test_cscv_detects_deliberate_selection_reversal(self):
        # Every IS winner becomes the OOS loser when the two blocks swap.
        first = np.tile([0.02, -0.01], (4, 1))
        second = np.tile([-0.01, 0.02], (4, 1))
        result = validation.probability_backtest_overfitting(np.vstack([first, second]), partitions=2, metric="mean")
        self.assertEqual(result["pbo"], 1)
        self.assertEqual(result["splits"], 2)
        # A strategy which dominates in every block must rank above median OOS.
        stable = np.tile([0.02, -0.01], (8, 1))
        result = validation.probability_backtest_overfitting(stable, partitions=2, metric="mean")
        self.assertEqual(result["pbo"], 0)


if __name__ == "__main__":
    unittest.main()
