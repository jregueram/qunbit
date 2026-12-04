import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from paper_trading.v2_engine import Engine
from scripts.morning_paper import Monitor, NAME, comparisons, ro
from tests.test_v2_engine import Advisor, Frames
from scripts.frozen_portfolio import NAME as FROZEN_REVISION


class MorningMonitorTests(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.directory = Path(context.name)
        self.feed = Frames()
        self.engine = Engine(self.directory, Advisor(), feed=self.feed, clock=lambda: self.feed.now)
        self.engine.step()
        self.monitor = Monitor(self.directory, self.directory, clock=lambda: self.feed.now)

    def test_persistent_start_funding_after_cut_and_signed_mid(self):
        with self.assertRaises(ValueError):
            self.monitor.capture()
        with self.engine._conn(True) as db:
            db.execute("UPDATE wallet SET units=units-5000 WHERE asset='CHF'")
        initial = self.monitor.capture(start=True)
        with closing(ro(self.engine.db)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE wallet SET units=0")
        # A fill committed after the cutoff with the same timestamp must be included exactly once.
        with self.engine._conn(True) as db:
            db.execute("INSERT INTO funding VALUES('add','CHF',10000,10000,'fixture')")
            db.execute("UPDATE wallet SET units=units+10000-10200 WHERE asset='CHF'")
            db.execute("INSERT INTO wallet VALUES('@gate:T',100000000)")
            db.execute("INSERT INTO market_instruments VALUES('@gate:T','gate:T','T','crypto','100',?)", (initial,))
            book = {"bid": "99", "ask": "101", "received_at": initial, "ask_at": initial, "bid_at": initial}
            receipt = json.dumps({"book": book, "quantum_status": "sin_dictamen_qpu"})
            db.execute("""INSERT INTO market_fills VALUES('m','q','gate:T','@gate:T','buy',100000000,10100,100,?,'automatic',?)""",
                       (initial, receipt))
        self.feed.now += 60
        fresh = Monitor(self.directory, self.directory, clock=lambda: self.feed.now)
        self.assertEqual(fresh.capture(start=True), initial)
        self.assertEqual(fresh.capture(), initial)
        self.assertEqual(fresh.capture(), initial)
        text = fresh.render()
        self.assertIn("-50,00 CHF", text)
        self.assertIn("-2,00 CHF", text)
        self.assertIn("aportado fue 100,00 CHF", text)
        self.assertIn("comisiones suman 1,00 CHF", text)
        self.assertIn("contemporáneo fue 1,00 CHF", text)
        self.assertIn("1 compras y 0 ventas", text)
        self.assertEqual((self.directory / NAME).read_bytes(), (fresh.private / NAME).read_bytes())
        with closing(sqlite3.connect(fresh.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM fills").fetchone()[0], 1)
            for sql in ("UPDATE anchor SET ledger='otro'", "DELETE FROM anchor"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
        self.feed.now -= 90
        with self.assertRaises(ValueError):
            fresh.capture()

    def test_complete_fixed_hour_and_restart_gap(self):
        anchor = self.monitor.capture(start=True)
        for minute in range(1, 61):
            self.feed.now = anchor + minute * 60
            with self.engine._conn(True) as db:
                db.execute("UPDATE cycles SET at=?", (self.feed.now,))
            self.monitor.capture()
        text = self.monitor.render()
        self.assertIn("| Completa | 61/61 | 0,00 CHF |", text)
        self.feed.now += 3600
        self.monitor.capture()
        text = self.monitor.render()
        self.assertEqual(text.count("| Completa |"), 1)
        self.assertIn("| Insuficiente | 2/61 |", text)
        self.assertIn("62 de 121 muestras", text)

    def test_comparison_only_uses_forward_marks_known_within_this_cut(self):
        start = self.feed.now
        path = self.directory / "weekly-forward.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("CREATE TABLE daily_equity(end,balances,observed_pnl); CREATE TABLE observations(end,known);")
            for offset, known, net, observed in ((-1, 0, 900, 0), (1, 1, 9950, -50),
                                                  (2, 3, 9930, -70), (3, 100, 1, -9999)):
                db.execute("INSERT INTO observations VALUES(?,?)", (start+offset, start+known))
                db.execute("INSERT INTO daily_equity VALUES(?,?,?)",
                           (start+offset, json.dumps({"trend": net}), json.dumps({"trend": observed})))
        actual = comparisons(self.directory, start, start+5)
        self.assertIn("-20,00 CHF", actual)
        self.assertNotIn("-9999", actual)

    def test_partial_paired_sample_is_separate_from_last_complete_and_future(self):
        self.monitor.capture(start=True)
        ref = self.monitor.revision(FROZEN_REVISION)
        start = self.feed.now
        folder = self.directory / "comparacion-inventario"
        folder.mkdir()
        compare = folder / "observacion.sqlite3"
        result = {
            "pl_real_paper_centimos": 372,
            "pl_inventario_fijo_centimos": 566,
            "pl_efectivo_centimos": 0,
            "diferencia_real_menos_conservar_centimos": -194,
        }
        with closing(sqlite3.connect(compare)) as db, db:
            db.executescript(
                "CREATE TABLE baseline(id,body); CREATE TABLE samples(at,complete,body); CREATE TABLE archive(at,complete,body);"
            )
            db.execute(
                "INSERT INTO baseline VALUES(1,?)", (json.dumps({"revision": ref}),)
            )
            db.execute(
                "INSERT INTO archive VALUES(?,1,?)",
                (
                    start + 10,
                    json.dumps(
                        {
                            "resultado": result,
                            "activos_valorados": 18,
                            "activos_necesarios": 18,
                        }
                    ),
                ),
            )
            db.execute(
                "INSERT INTO samples VALUES(?,0,?)",
                (
                    start + 50,
                    json.dumps(
                        {
                            "resultado": None,
                            "activos_valorados": 17,
                            "activos_necesarios": 18,
                        }
                    ),
                ),
            )
            db.execute(
                "INSERT INTO samples VALUES(?,1,?)",
                (
                    start + 200,
                    json.dumps(
                        {
                            "resultado": {**result, "pl_real_paper_centimos": 888800},
                            "activos_valorados": 18,
                            "activos_necesarios": 18,
                        }
                    ),
                ),
            )
        self.feed.now += 60
        self.monitor.capture()
        doc = self.monitor.render()
        self.assertIn(
            "17/18 activos valorados. El P/L de esa lectura queda sin calcular.", doc
        )
        self.assertIn("18/18 activos valorados", doc)
        self.assertIn("| Cartera paper observada | 3,72 CHF |", doc)
        self.assertNotIn("8 888,00 CHF", doc)
        before = (self.directory / NAME).read_bytes()
        compare.write_bytes(b"formato ilegible")
        # A broken optional source must not break publication or change prior reports on disk.
        self.feed.now += 60
        self.monitor.capture()
        after = self.monitor.render()
        self.assertIn("libro emparejado no pudo verificarse", after)
        self.assertIn("## Rutas de ejecución observadas", after)
        with closing(sqlite3.connect(self.monitor.path)) as db:
            import zlib

            previous = db.execute(
                "SELECT markdown_zlib FROM reports WHERE slot=1"
            ).fetchone()[0]
            self.assertEqual(zlib.decompress(previous), before.replace(b"\r\n", b"\n"))
