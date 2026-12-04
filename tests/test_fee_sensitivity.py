import json
import sqlite3
import unittest
from contextlib import closing

from paper_trading.fee_sensitivity import fee_scenario
from paper_trading.v2_stream import PUBLIC_SOURCES
from scripts.morning_paper import fee_comparison


class FeeSensitivity(unittest.TestCase):
    def test_public_core_and_historical_two_leg_receipts(self):
        btc = {"asset":"BTC", "source":next(iter(PUBLIC_SOURCES))}
        eth = {"asset":"ETH", "market_key":"kraken:ETHUSD", "fx_book":{"bid":"0.8"},
               "source":"kraken · ETHUSD × Kraken USDCHF"}
        self.assertEqual(fee_scenario(btc,10000)["fee_cents"],80)
        fees = fee_scenario(eth,10000)
        self.assertEqual((fees["fee_cents"],fees["per_side_bps"],fees["origin"]),
                         (101,[80,20],"reconstructed_scenario"))
        self.assertIsNone(fee_scenario({**eth,"source":"origen desconocido"},10000))
        self.assertIsNone(fee_scenario({**eth,"execution_legs":1},10000))
        self.assertIsNone(fee_scenario({**btc,"source":"prueba"},10000))

    def test_recorded_symbol_tier_survives_changes_and_unknowns(self):
        fill = {"asset":"DOGE", "market_key":"mexc:DOGEUSDT", "fx_book":{"bid":"0.8"},
                "quote_currency":"USDT", "execution_legs":2, "cost_schedule":{
                    "schedule_checked":"2026-12-03", "per_side_bps":[5,20],
                    "basis":["mexc_public_symbol_taker","kraken_stable_base_or_fx_tier1"]}}
        self.assertEqual(fee_scenario(fill,10000)["fee_cents"],31)
        self.assertEqual(fee_scenario(fill,100)["fee_cents"],10)
        self.assertEqual(fee_scenario(fill,100)["origin"],"recorded_at_fill")
        for broken in ({"per_side_bps":[20]}, {"per_side_bps":[5,float("nan")]}, {"basis":None}):
            estimate = fee_scenario({**fill,"cost_schedule":{**fill["cost_schedule"],**broken}},10000)
            self.assertIsNone(estimate)

    def test_account_comparison_uses_sealed_fill_ids_and_never_totals_partial_coverage(self):
        btc = {"asset":"BTC", "source":next(iter(PUBLIC_SOURCES))}
        start = dict(core=0, extended=0, core_n=0, extended_n=0, equity=1000000, capital=1000000)
        end = {**start, "equity":1000100, "core":1, "core_n":1}
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("CREATE TABLE fills(id,cycle,asset,gross,fee); CREATE TABLE cycles(id,source);"
                             "CREATE TABLE market_fills(receipt,gross,fee);")
            db.execute("INSERT INTO cycles VALUES(1,?)",(btc["source"],))
            db.execute("INSERT INTO fills VALUES(1,1,'BTC',10000,10)")
            db.execute("INSERT INTO market_fills VALUES(?,10000,10)",(json.dumps({"source":"unknown"}),))
            complete = fee_comparison(db,start,end)
            self.assertIn("1 de 1",complete)
            self.assertIn("**0,30 CHF**",complete)
            incomplete = fee_comparison(db,start,{**end,"extended":1,"extended_n":1})
            self.assertIn("1 de 2",incomplete)
            self.assertNotIn("resultado del tramo sería",incomplete)
