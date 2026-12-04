import gzip
import json
import unittest
from datetime import datetime

from market_replay import perp_trend as model


class TrendStudy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.fx = model.load()
        cls.periods, cls.coverage = model.windows(cls.data, cls.fx)
        cls.archive = json.loads(gzip.decompress(model.source.ARCHIVE.read_bytes()))

    def test_calendar_cutoff_and_exact_funding_boundary(self):
        t, _, signals = self.periods[0]
        asset = "BTC"
        cut = t - model.DAY
        provided = self.data[asset]
        sig = signals[asset]
        old = datetime.fromisoformat(sig["from_cutoff"]).timestamp()
        raw = self.archive[asset + "_fundingRate"]["rows"]
        rows = [r for r in raw if old * 1000 < r["fundingTime"] < cut * 1000]
        self.assertEqual(len(rows), sig["funding_payments"])
        expected = sum(float(r["markPrice"]) * float(r["fundingRate"]) for r in rows)
        self.assertAlmostEqual(expected, sig["funding_per_unit"], places=8)
        copied = {**provided, "futures": dict(provided["futures"]), "events": dict(provided["events"])}
        for day in (t - model.DAY, t, t + model.DAY):
            copied["futures"][day] = {"close": 98_765_432}
        for slot in (cut, cut + model.SLOT):
            copied["events"][slot] = {"time": slot + .01, "mark": 555, "usd_per_unit": 789}
        self.assertEqual(model.signal(copied, t), sig)
        self.assertEqual(datetime.fromtimestamp(t, model.UTC).weekday(), 3)
        self.assertFalse(any(v is None for v in rows))

    def test_exclusion_is_common_and_contiguous_after_missing_settlement(self):
        t, _, _ = self.periods[-3]
        broken = {**self.data, "ETH": {**self.data["ETH"], "marks": dict(self.data["ETH"]["marks"])}}
        del broken["ETH"]["marks"][t + model.DAY]
        kept, coverage = model.windows(broken, self.fx)
        self.assertEqual(kept, self.periods[-2:])
        self.assertIn("ETH_missing_daily_data", coverage["excluded"][model.date(t)])

    def test_independent_ledger_from_raw_payments_and_prices(self):
        run = model.portfolio(self.periods, self.data, self.fx, "long_short", False)
        capital = 10_000.0
        signs = set()
        for month in run["months"]:
            start = int(datetime.fromisoformat(month["start"]).timestamp())
            end = int(datetime.fromisoformat(month["end"]).timestamp())
            x0, x1 = self.fx[start]["open"], self.fx[end]["open"]
            principal = capital
            for leg in month["legs"]:
                asset = leg["asset"]
                sign, qty = leg["sign"], leg["quantity"]
                signs.add(sign)
                end_trade = int(datetime.fromisoformat(leg["exit_at"]).timestamp())
                prices = {r[0] // 1000: float(r[1]) for r in self.archive[asset + "_klines"]["rows"]}
                entry, exit_price = prices[start], prices[end_trade]
                self.assertLessEqual(qty * entry * x0, .05 * principal + 1e-8)
                raw = self.archive[asset + "_fundingRate"]["rows"]
                # The modeled holder enters/exits immediately after boundary settlement.
                events = [r for r in raw if start + 60 < r["fundingTime"] / 1000 <= end_trade + 60]
                self.assertEqual(leg["payments"], len(events))
                funding_per_unit = sum(float(e["markPrice"]) * float(e["fundingRate"]) for e in events)
                fees = .001 * qty * (entry + exit_price)
                col = leg["collateral_usdt"]
                result = max(0, col + sign * qty * (exit_price - entry - funding_per_unit) - fees)
                capital += result * x1 * .997 - col * x0 * 1.003
            self.assertAlmostEqual(capital, month["close_chf"], places=8)
        self.assertEqual(signs, {-1, 1})
        self.assertAlmostEqual(capital - 10000, sum(run["attribution_chf"].values()), places=8)
        self.assertGreaterEqual(run["conservative_weekly_dd_bound"], run["worst_monthly_dd"])

    def test_shared_volume_floors_and_causal_next_open_exit(self):
        t, e, signals = self.periods[0]
        a = "BTC"
        tape = self.data[a]
        args = (a, tape, self.fx, t, e, signals[a], -1, 10_000, (.001, .003))
        self.assertIsNone(model.sleeve(*args, dict(BTC=0, fx=1)))
        previous_volume = .01 * tape["futures"][t-model.DAY]["volume"]
        self.assertIsNone(model.sleeve(*args, dict(BTC=previous_volume, fx=1e6)))
        f0 = tape["futures"][t]["open"]
        altered = {**tape, "marks": dict(tape["marks"])}
        altered["marks"][t] = {"low": f0 * .99, "close": f0 * 1.6, "high": f0 * 1.6}
        leg = model.sleeve(a, altered, self.fx, t, e, signals[a], -1, 10_000,
                           (.001, .003), dict(BTC=0, fx=1e6))
        self.assertEqual(leg["reason"], "native_exposure_stop")
        self.assertEqual(leg["exit_at"], t + model.DAY)
        self.assertEqual(leg["exit"], tape["futures"][t + model.DAY]["open"])
        self.assertEqual(leg["payments"], 3)
        altered["marks"][t]["high"] = 5 * f0
        leg = model.sleeve(a, altered, self.fx, t, e, signals[a], -1, 10_000,
                           (.001, .003), dict(BTC=0, fx=1e6))
        self.assertEqual(leg["reason"], "maintenance")
        self.assertLess(leg["shock_ratio"], .05)


if __name__ == "__main__":
    unittest.main()
