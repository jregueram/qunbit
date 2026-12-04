import unittest
from concurrent.futures import Future
from unittest.mock import patch
from paper_trading import hybrid_allocation as model

class LiveCostTests(unittest.TestCase):
    def test_book_change_reprices_same_forecast_while_preserving_forecast_identity(self):
        job = Future()
        params = dict(symbol="FIXTURE", closes=[(i, 1.) for i in range(52)], as_of=60,
                      position_fraction=.1, cash_fraction=.9, spread_fraction=.001,
                      fee_fraction=.001, committee={}, side="buy")
        with patch.object(model, "_jobs", {}), patch.object(model._pool, "submit", return_value=job) as submit:
            self.assertIsNone(model.propose(**params)["target_fraction"])
            job.set_result(dict(forecast={"combined_return_prediction":.01}, variance=.001, risk_aversion=5))
            first = model.propose(**params)
            second = model.propose(**dict(params, spread_fraction=.1))
            self.assertEqual(first["input_digest"], second["input_digest"])
            self.assertAlmostEqual(first["target_fraction"], .85)
            self.assertAlmostEqual(second["target_fraction"], .1)
            submit.assert_called_once()

    def test_flat_risk_curve(self):
        self.assertEqual(model._live_weight(-.01, 0, 5, .2, .001), 0)
        self.assertEqual(model._live_weight(.01, 0, 5, .2, .001), 1)
        self.assertEqual(model._live_weight(.001, 0, 5, .2, .001), .2)
