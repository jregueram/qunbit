import gzip
import json
import unittest

from market_replay import diversified_robustness as ledger
from market_replay import matched_exposure as study
from market_replay import diversified_study as source
from strategies.diversified import LEGS, LIMITS, WEEK


class MatchedExposure(unittest.TestCase):
    def test_strategic_mix_preserves_all_eight_gross_targets_and_caps(self):
        for state in range(8):
            weights = tuple(cap if state & (1 << i) else 0 for i, cap in enumerate(LIMITS))
            mixed = study.fixed_mix(weights)
            self.assertAlmostEqual(sum(weights), sum(mixed))
            self.assertTrue(all(0 <= w <= cap for w, cap in zip(mixed, LIMITS, strict=True)))
            for w, proportion in zip(mixed, (.2, .2, .6), strict=True):
                self.assertAlmostEqual(w, sum(weights) * proportion)

    def test_delayed_first_fill_and_round_trip_friction(self):
        times = [(1000 + k) * WEEK for k in range(-40, 4)]
        native = [{t: (100, 100, 1e8) for t in times} for _ in range(3)]
        fx = {t: (1, 1, 1e8) for t in times}
        # A 50% gross target has 1,000 + 1,000 direct and 3,000 on two legs.
        activity = []
        result, path = ledger.run_portfolio((native, fx, LEGS), times[-4:], None, "scheduled", .006,
                                            target_schedule={times[-4]: LIMITS}, weekly_activity=activity)
        self.assertEqual(path[:2], [10000, 10000])
        self.assertGreater(activity[1]["gross_exposure"], 0)
        self.assertAlmostEqual(result["friction_chf"], 96)
        self.assertEqual(result["pnl_chf"], -96)
        with self.assertRaises(KeyError):
            ledger.run_portfolio((native, fx, LEGS), times[-4:], None, "scheduled", .006,
                                 target_schedule={times[-3]: LIMITS})
        with self.assertRaises(ValueError):
            ledger.run_portfolio((native, fx, LEGS), times[-4:], None, "scheduled", .006,
                                 target_schedule={times[-4]: (.25, .25, 0)})

    def test_no_future_prices_in_schedule(self):
        times = [(1000 + k) * WEEK for k in range(-40, 13)]
        measured = times[-13:]
        def replay(later):
            def prices(i, t, n):
                p = (1.01 + .001*i)**n * 100
                if t >= measured[8]:
                    p *= later
                return (p, p, 1e8)
            legs = [{t: prices(i, t, n) for n, t in enumerate(times)} for i in range(3)]
            tape = (legs, {t: (1, 1, 1e8) for t in times}, LEGS)
            log = {}
            ledger.run_portfolio(tape, measured, None, "exact", .006, decision_log=log)
            schedule = {at: study.fixed_mix(w) for at, w in log.items()}
            _, path = ledger.run_portfolio(tape, measured, None, "scheduled", .006, target_schedule=schedule)
            return schedule, path
        base, prices = replay(1)
        changed, new_prices = replay(.20)
        self.assertEqual({at: w for at, w in base.items() if at <= measured[8]},
                         {at: w for at, w in changed.items() if at <= measured[8]})
        self.assertEqual(prices[:9], new_prices[:9])
        self.assertNotEqual(prices[9], new_prices[9])

    def test_matched_dates_preserve_frozen_endpoints_and_telescoping_identity(self):
        archived = json.loads(ledger.REPORT.read_bytes())
        r = study.study()
        for name, reference_name in (("kraken", "kraken_matched"), ("binance", "binance_kraken_fx")):
            for bps, case in r["venues"][name].items():
                published = archived[reference_name]["cases"]["full"][bps]
                for policy, baseline in (("exact", "exact"), ("buy_hold", "passive")):
                    for key, wanted in published[baseline].items():
                        self.assertEqual(json.loads(json.dumps(case["policies"][policy][key])), wanted)
                self.assertEqual(case["executable_decisions"], 71)
                self.assertEqual(case["max_target_gap_pp"], 0)
                delta = case["net_attribution_chf"]
                components = sum(v for k, v in delta.items() if k != "total_exact_vs_buy_and_hold")
                self.assertAlmostEqual(components, delta["total_exact_vs_buy_and_hold"], places=2)

    def test_exact_schedule_replays_every_week_identically(self):
        archive = json.loads(gzip.decompress(source.ARCHIVE.read_bytes()))
        series, _ = source.load_prices(archive)
        tape = ([series[name] for name in source.PAIRS[:3]], series["USDCHF"], LEGS)
        times = ledger.period(tape)
        log = {}
        expected = ledger.run_portfolio(tape, times, None, "exact", .006, decision_log=log)
        replicated = ledger.run_portfolio(tape, times, None, "scheduled", .006, target_schedule=log)
        self.assertEqual(expected, replicated)
