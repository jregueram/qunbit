import gzip
import json
import unittest

from market_replay import perpetual_carry as carry


class CarryAudit(unittest.TestCase):
    def setUp(self):
        self.t = carry.FIRST
        t = self.t
        self.tape = {
            k: {
                i: dict(open=100.0, close=100.0, high=100.0, low=100.0, volume=1000000)
                for i in range(t - 2 * carry.DAY, t + carry.HOLD + 1, carry.DAY)
            }
            for k in ("spot", "futures", "marks")
        }
        self.tape["events"] = {
            i: {"usd_per_unit": 0.0}
            for i in range(t - carry.HOLD, t + carry.HOLD + 1, carry.SLOT)
        }
        self.fx = {t: (0.9, 0.9, 1e9), t + carry.HOLD: (0.9, 0.9, 1e9)}
        self.fees = (0.0015, 0.0008, 0.003)

    def test_decision_is_prior_and_signed_settlements_have_correct_endpoints(self):
        t = self.t
        s = self.tape
        s["events"][t - carry.SLOT]["usd_per_unit"] = 0.9
        s["events"][t]["usd_per_unit"] = 1000000
        s["events"][t + carry.SLOT]["usd_per_unit"] = -0.3
        s["events"][t + carry.HOLD]["usd_per_unit"] = 1.3
        self.assertAlmostEqual(carry.known_interest(s, t), 0.9)
        p = carry.episode(s, t, 5000, 1e6, self.fx, (0, 0, 0))
        self.assertEqual(p["settled_funding_events"], 84)
        self.assertAlmostEqual(p["pnl_chf"], p["units"] * 0.9)
        self.assertLessEqual(p["units"] * 200 * 0.9, 5000)
        self.assertLess(5000 - p["units"] * 200 * 0.9, 0.001)

    def test_full_cost_hurdle_breaks_even_and_delta_neutral_tracks_basis(self):
        t = self.t
        s = self.tape
        threshold = carry.hurdle(s, t, *self.fees)
        s["events"][t + carry.HOLD]["usd_per_unit"] = threshold
        p = carry.episode(s, t, 5000, 1e6, self.fx, self.fees)
        self.assertAlmostEqual(p["pnl_chf"], 0, places=7)
        s["events"][t + carry.HOLD]["usd_per_unit"] = 0
        for book in ("spot", "futures"):
            s[book][t + carry.HOLD]["open"] = 115.0
        neutral = carry.episode(s, t, 5000, 1e6, self.fx, (0, 0, 0))
        self.assertEqual(neutral["basis_chf"], 0)
        self.assertEqual(neutral["pnl_chf"], 0)

    def test_stress_and_actual_trigger_are_distinct(self):
        t = self.t
        s = self.tape
        s["marks"][t]["high"] = 160.0
        shock = carry.episode(s, t, 5000, 1e6, self.fx, self.fees)
        self.assertTrue(shock["additional_shock_breach"])
        self.assertIsNone(shock["forced_exit"])
        s["marks"][t]["high"] = 199.0
        s["spot"][t]["low"] = 96.0
        stopped = carry.episode(s, t, 5000, 1e6, self.fx, self.fees)
        self.assertEqual(stopped["forced_exit"], carry.original.utc(t))
        self.assertLess(stopped["pnl_chf"], 0)

    def test_reconstruct_published_periods_and_funding_directly_from_original_events(
        self,
    ):
        blob = json.loads(gzip.decompress(carry.ARCHIVE.read_bytes()))
        expected = json.loads(carry.REPORT.read_bytes())
        self.assertEqual(carry.study(blob), expected)
        for row in expected["runs"]["standalone"]["base"]["periods"]:
            start = carry.datetime.fromisoformat(row["start"]).timestamp()
            end = carry.datetime.fromisoformat(row["end"]).timestamp()
            for a, r in row["assets"].items():
                trade = r["position"]
                if not trade:
                    continue
                raw = blob[a + "_fundingRate"]["rows"]
                received = [
                    v for v in raw if start + 60 < v["fundingTime"] / 1000 <= end + 60
                ]
                self.assertEqual(len(received), 84)
                credit = sum(
                    float(v["fundingRate"]) * float(v["markPrice"]) * trade["units"]
                    for v in received
                )
                self.assertAlmostEqual(
                    credit * trade["fx_out"], trade["funding_chf"], places=7
                )
