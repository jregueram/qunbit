import gzip
import json
import unittest

from market_replay import diversified_robustness as ledger
from market_replay import exit_cost_reserve as study


class ExitCostReserve(unittest.TestCase):
    def test_only_new_exposure_reserves_the_sale_on_each_leg(self):
        # A sale costs 0.6% for a direct coin or 1 - 0.994² on a two-leg route.
        charge = study.exit_reserve([0.1, 0.0, 0.30], [0.1, 0.1, 0.20], (1, 1, 2))
        self.assertAlmostEqual(charge, 0.1 * (1 - 0.994**2))
        self.assertEqual(study.exit_reserve([0] * 3, [.1, .1, .3], (1, 1, 2)), 0)

    def test_borderline_direct_entry_and_existing_position(self):
        # Four weeks of almost 0.22% each pay one 0.6% leg but not the round trip.
        history = {"BTC": [100 * 1.0022**k for k in range(40)],
                   "ETH": [100] * 40, "PAXG": [100] * 40}
        def exact(held, penalty):
            return ledger.target(history, held, None, "exact", (1, 1, 2), extra_penalty=penalty)
        self.assertEqual(exact([0] * 3, None), [.1, 0, 0])
        self.assertEqual(exact([0] * 3, study.exit_reserve), [0, 0, 0])
        self.assertEqual(exact([.1, 0, 0], study.exit_reserve), [.1, 0, 0])

    def test_constant_tape_has_hand_reconciled_turnover_and_execution_cost(self):
        times = [(1000 + k) * ledger.WEEK for k in range(-40, 4)]
        native = [{t: (100, 100, 1e8) for t in times} for _ in range(3)]
        fx = {t: (1, 1, 1e8) for t in times}
        weekly = []
        report, path = ledger.run_portfolio((native, fx, (1, 1, 2)), times[-4:], None,
                                            "passive", 0.006, weekly_activity=weekly)
        # Two direct round trips on 1,000 each plus a two-leg round trip on 3,000.
        self.assertAlmostEqual(report["pnl_chf"], -96)
        self.assertAlmostEqual(report["friction_chf"], 96)
        metrics = study.diagnostics(path, weekly, path)
        self.assertAlmostEqual(metrics["turnover_chf"], 10000)
        self.assertEqual(metrics["weekly_beta_to_passive"], 1)
        self.assertEqual(weekly[-1]["gross_exposure"], 0)

    def test_incumbent_matches_published_independent_reference(self):
        expected = json.loads(ledger.REPORT.read_bytes())["kraken_matched"]["cases"]["full"]["60"]
        series, _ = ledger.original.load_prices(json.loads(gzip.decompress(ledger.original.ARCHIVE.read_bytes())))
        tape = ([series[k] for k in ledger.original.PAIRS[:3]], series["USDCHF"], (1, 1, 2))
        alt = ledger.public_tape(json.loads(gzip.decompress(ledger.ARCHIVE.read_bytes())))
        result = study.compare(tape, ledger.period(alt), 60)
        for policy in ("exact", "passive"):
            for key, value in expected[policy].items():
                actual = result["policies"][policy][key]
                self.assertEqual(json.loads(json.dumps(actual)), value)
        components = result["incremental_at_observed_quantities_chf"]
        self.assertAlmostEqual(sum(components.values()), result["incremental_pnl_chf"], places=2)
