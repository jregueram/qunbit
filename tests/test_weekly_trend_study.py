import gzip
import hashlib
import json
import unittest

from market_replay import weekly_trend_study as replay


def fixture(growing=False):
    data = {k: {} for k in (*replay.PAIRS, replay.FX)}
    for i in range(-181, 7):
        day = replay.START + i * replay.DAY
        for key in data:
            if key == replay.FX:
                price = .8
            else:
                price = 100 * (1.002**i if growing else 1)
            data[key][day] = dict(open=price, close=price, volume=1_000_000)
    return data


class WeeklyReplayTest(unittest.TestCase):
    def test_constant_tape_proves_costs_per_leg_and_no_phantom_signals(self):
        data = fixture()
        start, end = replay.START, replay.START + 7 * replay.DAY
        for bp in (20, 60, 100):
            buy_hold = replay.simulate(data, start, end, bp, "buy_hold")
            round_trip = 6000 * 4 * bp / 10000
            self.assertAlmostEqual(buy_hold["pnl_chf"], -round_trip)
            self.assertAlmostEqual(buy_hold["friction_chf"], round_trip)
            self.assertEqual(buy_hold["venue_legs"], 24)
            self.assertAlmostEqual(buy_hold["fills"][0]["units"], 1000 / (100 * .8))
            weekly = replay.simulate(data, start, end, bp, "weekly")
            self.assertEqual(weekly["orders"], 0)
            self.assertEqual(weekly["final_chf"], 10_000)

    def test_later_prices_and_volumes_cannot_change_existing_weekly_decision_or_quantity(self):
        data = fixture(growing=True)
        start, end = replay.START, replay.START + 7 * replay.DAY
        original = replay.simulate(data, start, end, 20, "weekly")
        for day in (start + i * replay.DAY for i in range(7)):
            for key, series in data.items():
                series[day]["open"] *= 1.1 if key == replay.FX else .9
                series[day]["close"] *= .5
                series[day]["volume"] *= 2
        changed = replay.simulate(data, start, end, 20, "weekly")
        self.assertEqual(original["decisions"], changed["decisions"])
        baseline = [r for r in original["fills"] if r["print"] == "open"]
        amended = [r for r in changed["fills"] if r["print"] == "open"]
        self.assertEqual(len(baseline), 6)
        self.assertEqual([r["units"] for r in baseline], [r["units"] for r in amended])
        self.assertEqual(baseline[0]["execution_day"], str(start + replay.DAY))
        self.assertEqual(baseline[0]["observed_through"], str(start - replay.DAY))
        self.assertNotEqual(original["pnl_chf"], changed["pnl_chf"])

    def test_offline_archive_digests_and_full_report_replay(self):
        data = json.loads(gzip.decompress(replay.ARCHIVE.read_bytes()))
        expected = json.loads(replay.REPORT.read_text(encoding="utf-8"))
        self.assertEqual(hashlib.sha256(replay.canonical(data)).hexdigest(), expected["input_sha256"])
        self.assertEqual(set(data["markets"]), {*replay.PAIRS, replay.FX})
        for market in data["markets"].values():
            self.assertEqual(len(market["candles"]), 181 + 364)
            self.assertTrue(all(b[0] - a[0] == 86400 for a, b in zip(market["candles"], market["candles"][1:])))
        self.assertEqual(replay.study(data), expected)
