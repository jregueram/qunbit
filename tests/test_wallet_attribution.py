import json
import sqlite3
import unittest

from market_replay.wallet_attribution import reconcile
from paper_trading.v2_market import SCALE


class WalletAttribution(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE funding(id,asset,units,value_cents,at);
            CREATE TABLE cycles(id INTEGER PRIMARY KEY,at,books);
            CREATE TABLE wallet(asset,units);
            CREATE TABLE fills(id INTEGER PRIMARY KEY,at,units,gross,fee,side,asset,cycle);
            CREATE TABLE scans(cycle INTEGER PRIMARY KEY,report);
            CREATE TABLE market_instruments(wallet_asset,price,marked_at);
            CREATE TABLE market_fills(at,units,gross,fee,side,receipt,origin,wallet_asset);
            INSERT INTO funding VALUES('genesis','CHF',100000,100000,1);
        """)
        # Buy 2 at 10.10 (mid 10), sell 1 at 11.90 (mid 12), keep 1 marked at 13.
        fee = 5
        for side, qty, gross, mid, when in [("buy", 2, 2020, 10, 10), ("sell", 1, 1190, 12, 20)]:
            data = json.dumps({"book": self.book(mid, when)})
            self.db.execute("INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?)",
                            (when, qty * SCALE, gross, fee, side, data, "manual", "@gate:X"))
        self.db.execute("INSERT INTO market_instruments VALUES('@gate:X','13',30)")
        # One unit funded in kind at 5 CHF, sold at 5.80 against a mid of 6.
        self.db.execute("INSERT INTO funding VALUES('deposit','BTC',?,500,1)", (SCALE,))
        self.db.execute("INSERT INTO fills VALUES(1,20,?,580,5,'sell','BTC',1)", (SCALE,))
        self.db.execute("INSERT INTO cycles VALUES(1,20,?)", (json.dumps({"BTC": self.book(6, 20)}),))
        self.db.executemany("INSERT INTO wallet VALUES(?,?)", [("CHF", 99735), ("@gate:X", SCALE)])
        self.db.commit()

    @staticmethod
    def book(mid, at):
        return dict(bid=mid - 0.1, ask=mid + 0.1, bid_at=at, ask_at=at, received_at=at)

    def report(self):
        self.db.commit()
        return reconcile(self.db, lambda: 30)

    def test_closed_open_and_non_cash_deposit_reconcile_to_cent(self):
        result = self.report()
        asset = result["saldos"]["@gate:X"]
        self.assertEqual((asset["movimiento_mercado_centimos"], asset["coste_ejecucion_cubierto_centimos"],
                          asset["comisiones_centimos"], asset["resultado_neto_centimos"]), (500, 30, 10, 460))
        self.assertEqual(result["saldos"]["BTC"]["resultado_neto_centimos"], 75)
        self.assertEqual(result["resumen"]["resultado_neto_centimos"], 535)
        self.assertEqual(result["resumen"]["movimiento_mercado_centimos"], 600)
        self.assertEqual(result["resumen"]["recibos_con_medio"], 3)

    def test_missing_receipt_book_retains_net_without_imputing_market_move(self):
        self.db.execute("UPDATE market_fills SET receipt='{}' WHERE side='sell'")
        self.db.execute("UPDATE market_instruments SET marked_at=-45")
        summary = self.report()["resumen"]
        self.assertEqual(summary["resultado_neto_centimos"], 535)
        self.assertIsNone(summary["movimiento_mercado_centimos"])
        self.assertEqual((summary["recibos_con_medio"], summary["coste_ejecucion_cubierto_centimos"],
                          summary["marcas_antiguas"]), (2, 40, 1))
        self.assertEqual((summary["saldos_con_desglose"], summary["movimiento_en_saldos_con_desglose_centimos"]), (1, 100))

    def test_subsecond_future_quote_is_not_contemporaneous(self):
        book = self.book(12, 20.16)
        self.db.execute("UPDATE market_fills SET receipt=? WHERE side='sell'", (json.dumps({"book":book}),))
        report = self.report()
        self.assertEqual(report["resumen"]["recibos_con_medio"], 2)
        self.assertIsNone(report["saldos"]["@gate:X"]["movimiento_mercado_centimos"])
        self.assertEqual(report["saldos"]["@gate:X"]["resultado_neto_centimos"], 460)

    def test_unpriced_open_position_leaves_total_unknown(self):
        self.db.execute("DELETE FROM market_instruments")
        result = self.report()
        self.assertIsNone(result["resumen"]["resultado_neto_centimos"])
        self.assertIsNone(result["resumen"]["tres_mayores_perdidas_centimos"])
        self.assertEqual(result["saldos"]["BTC"]["resultado_neto_centimos"], 75)

    def test_unexplained_unit_or_cash_difference_prevents_reporting(self):
        for asset in ("CHF", "@gate:X"):
            self.db.execute("UPDATE wallet SET units=units+1 WHERE asset=?", (asset,))
            with self.subTest(asset=asset), self.assertRaises(ValueError):
                self.report()
            self.db.execute("UPDATE wallet SET units=units-1 WHERE asset=?", (asset,))
