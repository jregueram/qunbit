"""Isolated order book and concurrency checks for the owner shadow sampler."""
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from agents import native_market_evidence as evidence, native_pair_capture as capture
from paper_trading.native_currency import NativeQuote, settle
from paper_trading.native_l2_depth88 import fetch_l2
from paper_trading.native_signal_pipeline import policy_for


NOW = 1771000000.0
PLAN = {"fee_minima": {"USDT": ".05"}}


class Catalog:
    def __init__(self):
        self.rows = {}
        for venue, symbol, bps, step in (("gate", "BTC_USDT", 20, ".000001"),
                                         ("mexc", "BTCUSDT", 5, ".00000001")):
            key = venue + ":" + symbol
            self.rows[key] = dict(venue=venue, market_key=key, market_id=symbol, base="BTC", quote="USDT",
                                  catalog_fee_bps=bps, catalog_observed_at=NOW-3600, manual_available=True,
                                  quantity_step=step, min_quantity=".000001", min_quote="3", private="SECRET")

    def native_reference(self, key, now):
        return self.rows.get(key)


def public(url, params):
    if "currency_pair" in params:
        return dict(update=(NOW-2)*1000, bids=[["46000.09", "1"]], asks=[["46021.08", "1"]])
    return dict(timestamp=(NOW-1)*1000, bids=[["46000.01", "1"]], asks=[["46001.03", "1"]])


class PairCapture(unittest.TestCase):
    def setUp(self):
        self.u = Catalog()
        self.pair = capture._capture(self.u, ".05", clock=lambda:NOW, transport=public)
        self.assertEqual(len(self.pair), 2)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def reviews(self, pair, when=NOW+5):
        packet = evidence.extract(self.root, dict(native_market_pair=pair), when)
        wire = json.dumps(packet, sort_keys=True, allow_nan=False)
        self.assertNotIn("SECRET", wire)
        return evidence.calculate(json.loads(wire))

    def test_paper_cost_matches_native_settlement_for_the_exact_same_lot(self):
        self.pair[0]["private"] = "SECRET"
        reports = self.reviews(self.pair)
        best, cross = reports[17]["metrics"], reports[18]["metrics"]
        self.assertEqual(best["skew_s"], 2)
        self.assertEqual(best["catalog_fee_bps"]["mexc:BTCUSDT"], 5.)
        self.assertEqual(best["paper_fee_bps"], {"gate:BTC_USDT": 20., "mexc:BTCUSDT": 10.})
        self.assertFalse(best["execution_authority"])
        self.assertTrue(cross["indicative_only"])
        quantity = D(best["quantity"])
        totals = {}
        for key, row in self.u.rows.items():
            policy = policy_for(PLAN, row, None, NOW, operational=True)
            book = fetch_l2(row, fetch=public, clock=lambda:NOW).top(NOW)
            quote = NativeQuote(row["venue"], key, "BTC", "USDT", book)
            for side in ("buy", "sell"):
                fill = settle(quote, side, quantity, NOW, policy, lot_step=row["quantity_step"],
                              min_quantity=row["min_quantity"], min_notional=row["min_quote"])
                totals[key,side] = fill.cash_delta
            self.assertLessEqual(-totals[key,"buy"], D("10"))
            self.assertAlmostEqual(best["unit_cost_quote"][key], float(-totals[key,"buy"]/quantity))
        edge = totals[cross["from_venue"],"buy"] + totals[cross["to_venue"],"sell"]
        self.assertAlmostEqual(cross["lot_edge_quote"], float(edge))
        self.assertAlmostEqual(cross["edge_quote"], float(edge/quantity))

    def test_tied_costs_are_labelled_as_a_tie(self):
        self.pair[0]["ask"] = self.pair[1]["ask"]
        result = self.reviews(self.pair)[17]
        self.assertTrue(result["metrics"]["tied"])
        self.assertIn("Empate", result["summary"])

    def test_pair_is_indivisible_and_must_precede_cycle(self):
        invalid = [self.pair[:1], [self.pair[0]]*2]
        for key,value in [("at", NOW+6), ("catalog_at", NOW-21600), ("market", "mexc:SOLUSDT"),
                          ("currency", "USD"), ("bid_at", NOW-20), ("received_at", NOW+1),
                          ("bid_size", "0.00000001"), ("minimum_fee", "100"), ("step", "0"),
                          ("fee_fraction", "0"), ("increment", ".001"), ("min_notional", "500")]:
            broken = deepcopy(self.pair)
            broken[1][key] = value
            invalid.append(broken)
        for sample in invalid:
            with self.subTest(sample=sample):
                reports = self.reviews(sample)
                self.assertEqual(reports[17]["status"], "sin datos")
                self.assertEqual(reports[18]["status"], "sin datos")
        self.assertEqual(self.reviews(self.pair, NOW+60)[17]["status"], "sin datos")

    def test_reject_bad_catalogue_before_connecting(self):
        for key, value in (("catalog_observed_at", NOW-21600), ("market_id", "BTC_USD"),
                           ("manual_available", False), ("quote", "USD"), ("catalog_fee_bps", None)):
            with self.subTest(key=key):
                u = Catalog()
                u.rows["mexc:BTCUSDT"][key] = value
                self.assertEqual(capture._capture(u, ".05", clock=lambda:NOW, transport=self.fail), [])

    def test_snapshot_never_waits_reenters_or_leaks_a_different_epoch(self):
        sampler = capture._Sampler()
        started, release = threading.Event(), threading.Event()
        helpers = []

        def delayed(*args, **kwargs):
            helpers.append(threading.current_thread())
            started.set()
            release.wait(3)
            return self.pair

        with patch.object(capture, "_capture", side_effect=delayed) as observe:
            self.assertEqual(sampler.snapshot(self.u, {}, NOW), [])
            self.assertFalse(observe.called)
            try:
                self.assertEqual(sampler.snapshot(self.u, PLAN, NOW), [])
                self.assertTrue(started.wait(1))
                self.assertTrue(helpers[0].is_alive())
                for _ in range(4):
                    self.assertEqual(sampler.snapshot(self.u, PLAN, NOW), [])
            finally:
                release.set()
                for thread in helpers:
                    thread.join(1)
            self.assertEqual(sampler.snapshot(self.u, PLAN, NOW-.1), [])
            self.assertEqual(sampler.snapshot(self.u, PLAN, NOW+5), self.pair)
            self.assertEqual(sampler.snapshot(Catalog(), PLAN, NOW+5), [])
            self.assertEqual(sampler.snapshot(self.u, {"fee_minima": {"USDT": ".10"}}, NOW+5), [])
            self.assertEqual(sampler.snapshot(self.u, PLAN, NOW+61), [])
            self.assertEqual(observe.call_count, 1)


if __name__ == "__main__":
    unittest.main()
