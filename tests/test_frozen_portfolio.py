import hashlib
import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from paper_trading.v2_market import Book, stamp
from scripts.frozen_portfolio import NAME, Compare, singleton


def book(t, bid, ask):
    return Book(Decimal(bid), Decimal(ask), Decimal(1000), Decimal(1000), t, t, t)


class FrozenInventoryTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.d = Path(area.name)
        self.primary = self.d / "morning-monitor" / "observation.sqlite3"
        self.primary.parent.mkdir()
        self.owner = self.d / "paper_v2.sqlite3"
        self.t = 1700000000
        self.now = self.t + 100
        genesis = ("genesis", "CHF", 10000, 10000, stamp(self.t - 20))
        with closing(sqlite3.connect(self.owner)) as db, db:
            db.executescript("""
                CREATE TABLE portfolio(id INTEGER);
                INSERT INTO portfolio VALUES(1);
                CREATE TABLE funding(id TEXT PRIMARY KEY,asset,units,value_cents,at);
                CREATE TABLE fills(id INTEGER PRIMARY KEY,asset,side,units,gross,fee,at);
                CREATE TABLE market_fills(market_key,wallet_asset,side,units,gross,fee,at,receipt);
                CREATE TABLE wallet(asset PRIMARY KEY,units);
                CREATE TABLE cycles(id INTEGER PRIMARY KEY,at,books);
                CREATE TABLE market_mark_history(wallet_asset,first_cycle,recorded_at,source,native_book,fx_book);
            """)
            db.execute("INSERT INTO funding VALUES(?,?,?,?,?)", genesis)
            db.execute("INSERT INTO wallet VALUES('CHF',8995),('BTC',100000000)")
            db.execute(
                "INSERT INTO fills VALUES(1,'BTC','buy',100000000,1000,5,?)",
                (self.t - 1,),
            )
            db.execute(
                "INSERT INTO cycles VALUES(1,?,?)",
                (self.t, json.dumps({"BTC": book(self.t, "9", "11").record()})),
            )
        self.ref = {
            "owner": hashlib.sha256(json.dumps(list(genesis)).encode()).hexdigest(),
            "at": self.t,
            "capital": 10000,
            "held": 1,
            "cycle": 1,
            "equity": 9995,
            "stale": 0,
            "missing": 0,
            "core": 1,
            "core_n": 1,
            "core_fees": 5,
            "extended": 0,
            "extended_n": 0,
            "extended_fees": 0,
        }
        with closing(sqlite3.connect(self.primary)) as db, db:
            db.executescript(
                "CREATE TABLE revisions(id INTEGER PRIMARY KEY,name,payload); CREATE TABLE snapshots(slot INTEGER PRIMARY KEY,payload);"
            )
            db.execute(
                "INSERT INTO revisions VALUES(1,?,?)", (NAME, json.dumps(self.ref))
            )
        self.requests = Counter()
        self.market = {("kraken", "XBTCHF"): book(self.now, "11", "13")}

    def tool(self):
        def fetch(exchange, symbol):
            self.requests[exchange, symbol] += 1
            return self.market[exchange, symbol]

        return Compare(self.d, clock=lambda: self.now, fetch=fetch)

    def test_exact_inventory_cash_same_timestamp_funding_and_fills(self):
        with closing(sqlite3.connect(self.owner)) as db, db:
            db.execute(
                "INSERT INTO fills VALUES(2,'BTC','sell',100000000,1100,5,?)", (self.t,)
            )
            db.execute(
                "INSERT INTO funding VALUES('add','CHF',500,500,?)", (stamp(self.t),)
            )
            db.execute(
                "UPDATE wallet SET units=CASE asset WHEN 'CHF' THEN 10590 ELSE 0 END"
            )
        tool = self.tool()
        report = tool.collect()
        self.assertEqual(report["aportaciones_centimos"], 500)
        self.assertEqual(
            report["resultado"],
            {
                "real_paper_centimos": 10590,
                "inventario_fijo_centimos": 10695,
                "efectivo_centimos": 10495,
                "pl_real_paper_centimos": 95,
                "pl_inventario_fijo_centimos": 200,
                "pl_efectivo_centimos": 0,
                "diferencia_real_menos_conservar_centimos": -105,
            },
        )
        self.assertEqual(report["libros"]["BTC"]["origin"], "libro público consultado")
        self.assertEqual(tool.collect()["resultado"], report["resultado"])
        self.assertEqual(self.requests[("kraken", "XBTCHF")], 1)
        with closing(sqlite3.connect(self.owner)) as db, db:
            db.execute(
                "INSERT INTO cycles VALUES(2,?,?)",
                (self.now, json.dumps({"BTC": book(self.now, "11", "13").record()})),
            )
            db.execute("DELETE FROM cycles WHERE id=1")
        report = self.tool().collect()
        self.assertEqual(report["libros"]["BTC"]["origin"], "ciclo")
        with (
            closing(sqlite3.connect(tool.path)) as db,
            db,
            self.assertRaises(sqlite3.IntegrityError),
        ):
            db.execute("UPDATE baseline SET body='{}'")
        with closing(sqlite3.connect(self.owner)) as db, db:
            db.execute("UPDATE wallet SET units=units+1 WHERE asset='CHF'")
        with self.assertRaisesRegex(ValueError, "libro"):
            self.tool().collect()

    def test_refuses_partial_future_stale_and_missing_reception(self):
        for sample in [
            book(self.now + 1, "2", "3"),
            book(self.now - 61, "2", "3"),
            Book(
                Decimal(2), Decimal(3), Decimal(2), Decimal(2), self.now, self.now, None
            ),
        ]:
            with self.subTest(sample=sample):
                self.market["kraken", "XBTCHF"] = sample
                report = self.tool().collect()
                self.assertIsNone(report["resultado"])
                self.assertEqual(report["faltan"], ["BTC"])
                self.assertEqual(
                    report["detalle_faltantes"]["BTC"]["nativo"]["estado"],
                    "fuera de vigencia",
                )
        self.market.clear()
        self.assertIsNone(self.tool().collect()["resultado"])

    def test_fallback_is_batched_uses_same_cutoff_preserves_rest_and_archive(self):
        tool = self.tool()
        calls = []

        def ws(names):
            calls.append(names)
            b = book(self.now, "11", "13")
            return {"XBTCHF": (b, {"symbol": "BTC/CHF", "checksum": 7})}

        tool.snapshot_fetch = ws
        self.market["kraken", "XBTCHF"] = book(self.now - 90, "7", "8")
        result = tool.collect()
        self.assertEqual(calls, [{"XBTCHF"}])
        self.assertEqual(result["activos_valorados_sin_ws"], 0)
        self.assertEqual(result["activos_recuperados_ws"], ["BTC"])
        self.assertEqual(
            result["evidencia_kraken_ws"]["XBTCHF"]["rest_en_ese_corte"]["edad_bid_s"],
            90,
        )
        self.assertEqual(
            result["libros"]["BTC"]["patas_websocket"], {"nativo": "XBTCHF"}
        )
        self.assertIsNotNone(result["resultado"])
        self.assertEqual(tool.anchor["marks"]["BTC"]["origin"], "ciclo")
        self.market["kraken", "XBTCHF"] = book(self.now, "11", "13")
        preferred = tool.collect()
        self.assertEqual(len(calls), 1)
        self.assertEqual(preferred["activos_recuperados_ws"], [])
        self.assertEqual(preferred["resultado"], result["resultado"])
        tool.cache.clear()
        self.market.clear()
        tool.snapshot_fetch = lambda _: {"XBTCHF": (book(self.now + 1, "10", "12"), {})}
        self.assertIsNone(tool.collect()["resultado"])

    def test_archive_reconstructs_historical_actual_without_lookahead_or_network(self):
        with closing(sqlite3.connect(self.owner)) as db, db:
            for i, delta, bid, ask in [(2, 5, "11", "13"), (3, 10, "99", "101")]:
                db.execute(
                    "INSERT INTO cycles VALUES(?,?,?)",
                    (
                        i,
                        self.t + delta,
                        json.dumps({"BTC": book(self.t + delta, bid, ask).record()}),
                    ),
                )
        with closing(sqlite3.connect(self.primary)) as db, db:
            for slot, eq in [(1, 10195), (2, 1234)]:
                snap = {**self.ref, "at": self.t + 5, "cycle": 2, "equity": eq}
                db.execute(
                    "INSERT INTO snapshots VALUES(?,?)", (slot, json.dumps(snap))
                )
        t = self.tool()
        t.backfill()
        t.backfill()
        self.assertFalse(self.requests)
        with closing(sqlite3.connect(t.path)) as db:
            rows = [
                json.loads(r[0])
                for r in db.execute("SELECT body FROM archive ORDER BY slot")
            ]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["resultado"]["pl_real_paper_centimos"], 200)
        self.assertEqual(rows[0]["libros"]["BTC"]["ask_at"], self.t + 5)
        self.assertIsNone(rows[1]["resultado"])
        self.market.clear()
        live = t.collect()
        self.assertIsNone(live["resultado"])
        self.assertEqual(live["ultima_completa"]["observado_utc"], stamp(self.t + 5))

    def test_per_venue_products_share_dated_fx_and_reject_stale_leg(self):
        with closing(sqlite3.connect(self.owner)) as db, db:
            for place, pair in [("gate", "AAA_USDT"), ("mexc", "AAAUSDT")]:
                market = f"{place}:{pair}"
                raw = {
                    "source": f"{place} · {pair} × Kraken USDTCHF",
                    "native_book": book(self.t, "1", "3").record(),
                    "fx_book": book(self.t, "1", "1").record(),
                }
                db.execute(
                    "INSERT INTO market_fills VALUES(?,?,'buy',100000000,200,5,?,?)",
                    (market, "@" + market, self.t + 1, json.dumps(raw)),
                )
                db.execute("INSERT INTO wallet VALUES(?,100000000)", ("@" + market,))
                db.execute("UPDATE wallet SET units=units-205 WHERE asset='CHF'")
                self.market[place, pair] = book(self.now, "1", "3")
        self.market["kraken", "USDTCHF"] = book(self.now, "0.80", "0.90")
        report = self.tool().collect()
        self.assertEqual(self.requests["kraken", "USDTCHF"], 1)
        self.assertIsNotNone(report["resultado"])
        self.assertEqual(report["libros"]["@mexc:AAAUSDT"]["mid"], "1.75")
        self.assertEqual(report["activos_necesarios"], 3)
        self.market["kraken", "USDTCHF"] = book(self.now - 61, "0.80", "0.90")
        stale = self.tool().collect()
        self.assertIsNone(stale["resultado"])
        self.assertEqual(stale["activos_valorados"], 1)
        self.assertEqual(
            stale["detalle_faltantes"]["@gate:AAA_USDT"]["fx"]["edad_ask_s"], 61
        )
        tool = self.tool()

        def dated_fx(symbols):
            self.assertEqual(symbols, {"USDTCHF"})
            return {
                "USDTCHF": (
                    book(self.now, "0.80", "0.90"),
                    {"symbol": "USDT/CHF", "checksum": 31},
                )
            }

        tool.snapshot_fetch = dated_fx
        recovered = tool.collect()
        self.assertEqual(recovered["activos_valorados_sin_ws"], 1)
        self.assertEqual(
            recovered["libros"]["@gate:AAA_USDT"]["patas_websocket"], {"fx": "USDTCHF"}
        )
        self.assertEqual(len(recovered["activos_recuperados_ws"]), 2)
        self.assertEqual(recovered["resultado"], report["resultado"])

    def test_rejects_nonmatching_initial_equity_and_second_watcher(self):
        with closing(sqlite3.connect(self.primary)) as db, db:
            db.execute(
                "UPDATE revisions SET payload=?",
                (json.dumps({**self.ref, "equity": 9899}),),
            )
        with self.assertRaisesRegex(ValueError, "céntimo"):
            self.tool()
        with singleton(self.d), self.assertRaises(OSError), singleton(self.d):
            self.fail("Se abrió un segundo observador")
