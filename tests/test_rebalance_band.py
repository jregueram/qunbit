import gzip
import json
import unittest

from market_replay import rebalance_band as band


class RebalanceBandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blob = json.loads(gzip.decompress(band.replay.ARCHIVE.read_bytes()))
        cls.tape = band.replay.unpack(cls.blob)

    def test_width_has_known_costs_and_boundaries(self):
        width = band.HALF_WIDTH
        self.assertAlmostEqual(width**3, 0.25 * 0.04**2 * 0.96**2 * (1 - 0.994**2 / 1.006**2))
        low, high = 0.04 - width, 0.04 + width
        for w in (low, 0.04, high):
            self.assertEqual(band.band_target(w), w)
        self.assertEqual(band.band_target(0), low)
        self.assertEqual(band.band_target(0.20), high)

    def test_equal_funding_and_identical_initial_order(self):
        zero = dict.fromkeys(band.ASSETS, 0.0)
        args = (self.tape, band.replay.START, zero, 10_000)
        initial = band.requests(*args, "periodic")
        self.assertEqual(band.requests(*args, "band"), initial)
        self.assertEqual(band.requests(*args, "matched", initial[1]), initial)
        self.assertTrue(all(q > 0 for q in initial[0].values()))

    def test_interior_does_not_create_rounding_orders(self):
        t = band.replay.START + 4 * band.replay.WEEK
        seen = t - 2 * band.replay.WEEK
        prices = {a: self.tape[a][seen][1] * self.tape["FX"][seen][1] for a in band.ASSETS}
        units = {a: 400 / price for a, price in prices.items()}
        buys, gross = band.requests(self.tape, t, units, 8000, "band")
        self.assertEqual(set(buys.values()), {0.0})
        self.assertAlmostEqual(gross, 0.2)

    def test_matched_budget_and_temporal_boundary(self):
        t = band.replay.START + 4 * band.replay.WEEK
        seen = t - 2 * band.replay.WEEK
        # The decision must succeed with all bars later than its last closed input absent.
        early = {a: {seen: rows[seen]} for a, rows in self.tape.items()}
        units = dict.fromkeys(band.ASSETS, 0.0)
        asks, gross = band.requests(early, t, units, 10000, "band")
        self.assertEqual((asks, gross), band.requests(self.tape, t, units, 10000, "band"))
        matched, _ = band.requests(early, t, units, 10000, "matched", gross)
        for a in band.ASSETS:
            self.assertAlmostEqual(matched[a] * early[a][seen][1] * early["FX"][seen][1],
                                   10000 * gross / 5)

    def test_periodic_reproduces_archive_and_cash_is_flat(self):
        previous = json.loads(band.replay.REPORT.read_text("utf-8"))
        for c in (60, 100):
            want = previous["scenarios_bps_per_leg"][str(c)]["portfolios"]["equal"]
            got, _, _ = band.run_arm(self.tape, "periodic", c)
            for key, value in want.items():
                self.assertEqual(got[key], value, key)
        cash, path, _ = band.run_arm(self.tape, "cash", 100)
        self.assertEqual(cash["orders"], 0)
        self.assertEqual(set(path), {10000})

    def test_rejects_another_archive(self):
        with self.assertRaisesRegex(ValueError, "preregistered"):
            band.study({"sha256": "wrong"})


if __name__ == "__main__":
    unittest.main()
