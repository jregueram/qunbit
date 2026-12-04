import gzip
import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from paper_trading.market_orders import SCHEMA
from paper_trading.v2_liquidity import SCHEMA as CORE_SCHEMA
from paper_trading.v2_market import SCALE
from scripts.portfolio_exit_depth import catalog_rules, comparison, portfolio

AT = 1800000000


def quote(size, bid="1", at=AT):
    return {
        "bid": bid,
        "ask": bid,
        "bid_size": size,
        "ask_size": size,
        "bid_at": at,
        "ask_at": at,
        "received_at": at,
    }


def product(venue, product, fxsize):
    return {
        "source": venue + " · " + product + " × Kraken USDCHF",
        "native_book": quote("15"),
        "fx_book": quote(fxsize),
    }


def rules(base, currency):
    return {
        "base": base,
        "quote": currency,
        "quantity_step": "0.001",
        "min_quantity": "1",
        "min_quote": "0.1",
        "catalog_observed_at": AT,
    }


class PortfolioExitDepth(unittest.TestCase):
    def setUp(self):
        self.a = "@gate:A_USD"
        self.b = "@mexc:AUSD"
        self.marks = {
            self.a: product("gate", "A_USD", "15"),
            self.b: product("mexc", "AUSD", "15"),
            "USD": {"source": "Kraken · USDCHF", "native_book": quote("15")},
        }
        self.rules = {
            self.a[1:]: rules("A", "USD"),
            self.b[1:]: rules("A", "USD"),
            "kraken:USDCHF": rules("USD", "CHF"),
        }

    def test_used_depth_after_shared_fx_sales_and_fresh_level_after_withdrawal(self):
        wallet = sqlite3.connect(":memory:")
        self.addCleanup(wallet.close)
        wallet.row_factory = sqlite3.Row
        wallet.executescript(SCHEMA + CORE_SCHEMA)
        key = "kraken:USDCHF"
        wallet.execute("INSERT INTO market_used_levels VALUES(?,?,?,?,?,NULL)",
                       (key, "sell", "1", "7", AT - 2))
        holdings = {"CHF": 500, "USD": 2 * SCALE, self.a: 8 * SCALE}

        def result():
            with patch("scripts.portfolio_exit_depth.catalog_rules", return_value=self.rules):
                return comparison(holdings, holdings, 0, 1500, self.marks, AT, Path("."), wallet=wallet)

        first = result()
        live, kept = first["operada"], first["conservada"]
        self.assertTrue(live["cobertura_conjunta_en_punta"])
        self.assertEqual(live["patas"][key]["cantidad_admisible_paper"], "8")
        self.assertEqual(Decimal(live["patas"][key]["cantidad_requerida_paper"]), Decimal("9.996"))
        self.assertEqual(live["patas_no_cubiertas_tras_diario"], 1)
        self.assertIsNone(live["neto_paper_chf_centimos"])
        # 500 cash + (199 gross - 5) direct + (799 gross - 10) via FX.
        self.assertEqual(kept["neto_paper_chf_centimos"], 1483)
        self.assertEqual(wallet.total_changes, 1)

        wallet.execute("UPDATE market_used_levels SET withdrawn=?", (AT - 1,))
        self.assertEqual(result()["operada"]["neto_paper_chf_centimos"], 1483)
        wallet.execute("INSERT INTO spent_levels VALUES('USD','sell','1',?,NULL)", (AT,))
        self.assertIsNone(result()["operada"]["neto_paper_chf_centimos"])

    def test_missing_execution_ledger_and_already_consumed_native_bid(self):
        key = "gate:EXAMPLE_CHF"
        holdings = {"CHF": 500, "@" + key: 8 * SCALE}
        marks = {"@" + key: {"source": "gate · EXAMPLE_CHF", "native_book": quote("10")}}
        wallet = sqlite3.connect(":memory:")
        self.addCleanup(wallet.close)
        wallet.row_factory = sqlite3.Row
        with patch("scripts.portfolio_exit_depth.catalog_rules", return_value={key: rules("EXAMPLE", "CHF")}):
            def result():
                return comparison(holdings, holdings, 0, 1300, marks, AT, Path("."), wallet=wallet)

            self.assertIsNone(result()["operada"]["patas"][key]["cantidad_admisible_paper"])
            wallet.executescript(SCHEMA + CORE_SCHEMA)
            self.assertEqual(result()["operada"]["neto_paper_chf_centimos"], 1294)
            wallet.execute("INSERT INTO market_used_levels VALUES(?,?,?,?,?,NULL)", (key, "sell", "1", "7", AT))
            audit = result()
            self.assertEqual(audit["operada"]["patas"][key]["cantidad_admisible_paper"], "3")
            self.assertIsNone(audit["operada"]["neto_paper_chf_centimos"])
            self.assertEqual(audit["conservada"]["neto_paper_chf_centimos"], 1294)

    def test_separate_scenarios_share_fx_with_other_markets_and_direct_balance(self):
        active = {"CHF": 500, "USD": 6 * SCALE, self.a: 10 * SCALE, self.b: 10 * SCALE}
        frozen = {"CHF": 500, self.a: 10 * SCALE}
        with patch(
            "scripts.portfolio_exit_depth.catalog_rules", return_value=self.rules
        ):
            report = comparison(active, frozen, 45, 3000, self.marks, AT, Path("."))
        operated, fixed = report["operada"], report["conservada"]
        self.assertEqual(operated["depositos_con_libros"], 3)
        self.assertEqual(operated["patas_insuficientes"], 1)
        self.assertEqual(operated["patas"]["kraken:USDCHF"]["cantidad_requerida"], "26")
        self.assertIsNone(operated["neto_paper_chf_centimos"])
        self.assertTrue(fixed["completa_con_costes_y_lotes"])
        self.assertEqual(
            fixed["neto_paper_chf_centimos"], 1534
        )  # 545 CHF cents + 999 gross - 10 fees.
        self.assertEqual(report["efectivo"]["neto_paper_chf_centimos"], 3045)

    def test_unknown_rules_stale_or_missing_depth_and_unsellable_dust(self):
        for key in ("quantity_step", "min_quantity", "min_quote"):
            missing = {**self.rules, self.a[1:]: {**self.rules[self.a[1:]], key: None}}
            result = portfolio({self.a: 10 * SCALE}, self.marks, missing, AT)
            self.assertTrue(result["cobertura_conjunta_en_punta"])
            self.assertIsNone(result["neto_paper_chf_centimos"])
        for amount in (SCALE + 1, 150 * SCALE, SCALE // 100):
            self.assertIsNone(
                portfolio({self.a: amount}, self.marks, self.rules, AT)[
                    "neto_paper_chf_centimos"
                ]
            )
        too_old = {
            **self.marks,
            self.a: {**self.marks[self.a], "native_book": quote("40", at=AT - 61)},
        }
        self.assertFalse(
            portfolio({self.a: SCALE}, too_old, self.rules, AT)[
                "cobertura_conjunta_en_punta"
            ]
        )
        no_sizes = {"USD": {"source": "Kraken · USDCHF"}}
        self.assertIsNone(
            portfolio({"CHF": 999, "USD": 4 * SCALE}, no_sizes, self.rules, AT)[
                "neto_paper_chf_centimos"
            ]
        )
        fx_dust = portfolio({self.a: 1001 * SCALE // 1000}, self.marks, self.rules, AT)
        self.assertIsNone(fx_dust["neto_paper_chf_centimos"])
        self.assertTrue(any("resto" in s for s in fx_dust["limitaciones"][self.a]))

    def test_catalogue_cannot_use_rules_from_after_historical_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "market-universe.json.gz"
            key = "kraken:USDCHF"
            record = {**self.rules[key], "market_key": key, "market_id": "USDCHF"}
            with gzip.open(path, "wt", encoding="utf-8") as file:
                json.dump({"schema": 1, "venues": {"kraken": {key: record}}}, file)
            os.utime(path, (AT + 2, AT + 2))
            self.assertEqual(catalog_rules(Path(tmp), AT, {key}), {})
            self.assertEqual(
                catalog_rules(Path(tmp), AT + 2, {key})[key]["min_quote"], "0.1"
            )
