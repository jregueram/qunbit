import importlib.util
import unittest

from engines.classical.validation import (
    SIZE,
    nautilus_run,
    plan,
    reference,
    vectorbt_run,
)
from learning.lab import snapshot


class CausalEngineValidation(unittest.TestCase):
    def test_decision_lags_quote_and_liquidates_at_scheduled_end(self):
        rows = [("fixture", 1.0)] * 21 + [("fixture", 1.2)] * 3
        self.assertEqual(plan(rows)[20:], [0, 0, SIZE, -SIZE])
        shocked = rows[:22] + [("fixture", 0.1)] * 2
        self.assertEqual(plan(shocked)[22], SIZE)
        # Two at the same mid: 0.20 CHF spread and 0.50 CHF fees on 1,000 EUR.
        self.assertAlmostEqual(reference(rows)["final_chf"], 9999.30)

    @unittest.skipUnless(
        importlib.util.find_spec("vectorbt")
        and importlib.util.find_spec("nautilus_trader"),
        "Requiere el perfil cuantitativo opcional",
    )
    def test_sdk_fill_count_final_cash_and_fees(self):
        rows = snapshot()
        expected = reference(rows)
        self.assertGreater(expected["fills"], 0)
        for fn in (nautilus_run, vectorbt_run):
            with self.subTest(engine=fn.__name__):
                result = fn(rows)
                self.assertEqual(result["fills"], expected["fills"])
                self.assertAlmostEqual(
                    result["final_chf"], expected["final_chf"], places=6
                )
                self.assertAlmostEqual(
                    result["commission_chf"], expected["commission_chf"], places=6
                )
