"""Exportación completa y continua en un directorio de ensayo aislado."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal as D
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from paper_trading.export_orders import TradeExporter, write_export
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from tests.test_v2_engine import Advisor, Frames


class TradeExport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.output = self.directory / "operaciones.json"
        self.frames = Frames()
        self.advisor = Advisor()
        self.engine = self.reopen()
        self.market = "gate:DOGE_USDT"

        def book(key):
            self.assertEqual(key, self.market)
            now = self.frames.now
            observed = Book(D("1"), D("1.0001"), D(10000), D(10000), now, now, now)
            row = dict(
                base="DOGE",
                quote="USDT",
                venue="gate",
                market_key=key,
                market_id="DOGE_USDT",
                native_depth=observed.record(),
                source="Libros controlados Gate y Kraken de la prueba",
            )
            return row, observed

        self.book_patch = patch.object(self.engine.market_orders, "quote_book", book)
        self.book_patch.start()
        self.addCleanup(self.book_patch.stop)

    def reopen(self):
        return Engine(
            self.directory,
            self.advisor,
            feed=self.frames,
            clock=lambda: self.frames.now,
        )

    def manual(self, side, request_id):
        self.frames.now += 1
        order = self.engine.market_orders
        quote = order.preview(self.market, side, "10")
        return order.execute(self.market, side, "10", request_id, quote["quote_id"])

    def read(self):
        result = json.loads(self.output.read_text(encoding="utf-8-sig"))
        operations = result["operations"]
        counts = Counter(r["side"] for r in operations)
        self.assertEqual(result["mode"], "paper")
        self.assertEqual(result["schema_version"], 1)
        self.assertIsNotNone(datetime.fromisoformat(result["generated_at"]).tzinfo)
        for key, expected in (
            ("operations", len(operations)),
            ("buys", counts["buy"]),
            ("sells", counts["sell"]),
        ):
            self.assertEqual(result["totals"][key], expected)
        return result

    def wait_count(self, count):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            if self.output.is_file():
                snapshot = self.read()
                if snapshot["totals"]["operations"] == count:
                    return snapshot
            time.sleep(0.025)
        self.fail(f"El exportador no publicó {count} operaciones en el plazo de prueba")

    def test_native_legacy_without_advice_and_market_receipts_survive_restart(self):
        # Record both extended receipts before the native test portfolio occupies
        # its aggregate risk budget. All orders still use the normal risk checks.
        self.manual("buy", "export-choice-1")
        self.manual("sell", "export-choice-2")
        for _ in range(2):
            self.frames.now += 1
            self.engine.step()
        # Native rows from before provenance extensions lack committee and advice.
        with self.engine._conn(True) as db:
            db.execute("DELETE FROM advice_used")
            db.execute("DELETE FROM committee_reports")
            native = db.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
        self.assertGreater(native, 0)
        expected = self.engine.orders()
        self.assertEqual(write_export(self.engine, self.output), native + 2)
        snapshot = self.read()
        self.assertEqual(snapshot["totals"]["operations_with_execution_mid"], native + 2)
        midpoint_costs = []
        for r in snapshot["operations"]:
            mid = (r["bid"] + r["ask"]) / 2
            sign = 1 if r["side"] == "buy" else -1
            expected_cost = sign * (r["gross_chf"] - mid * float(r["quantity"]))
            self.assertAlmostEqual(r["execution_vs_mid_chf"], expected_cost)
            midpoint_costs.append(expected_cost)
        self.assertAlmostEqual(snapshot["totals"]["execution_vs_mid_chf"], sum(midpoint_costs))

        def fingerprint(row):
            return (
                row["asset"],
                row["side"],
                D(str(row["quantity"])),
                D(str(row["price_chf"])),
                D(str(row["gross_chf"])),
                D(str(row["fee_chf"])),
                row["source"],
                row["at"],
            )

        self.assertCountEqual(
            [fingerprint(r) for r in snapshot["operations"]],
            [fingerprint(r) for r in expected],
        )
        self.assertEqual(
            {r["market_key"] for r in snapshot["operations"] if r["asset"] == "DOGE"},
            {self.market},
        )
        self.assertEqual(write_export(self.reopen(), self.output), len(expected))
        self.assertEqual(snapshot["operations"], self.read()["operations"])

    def test_export_exceeds_the_maximum_number_of_rows_available_in_the_ui(self):
        first = self.manual("buy", "stress-buy-original")
        last = self.manual("sell", "stress-sell-original")
        # Generate 2,500 balanced pairs from these real test receipts in one
        # transaction. All receipts, cash movements and inventory reconcile.
        pairs = 2500
        with self.engine._conn(True) as db:
            templates = {r["side"]: r for r in db.execute("SELECT * FROM market_fills")}

            def rows():
                for i in range(2 * pairs):
                    template = first if i % 2 == 0 else last
                    prior = templates[template["side"]]
                    req = f"stress-{i:08d}"
                    quote = f"{i:048x}"
                    receipt = {
                        **template,
                        "id": "M-" + req,
                        "order_id": "M-" + req,
                        "quote_id": quote,
                    }
                    yield (
                        req,
                        quote,
                        self.market,
                        prior["wallet_asset"],
                        prior["side"],
                        prior["units"],
                        prior["gross"],
                        prior["fee"],
                        prior["at"],
                        prior["origin"],
                        json.dumps(receipt),
                    )

            db.executemany(
                "INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows()
            )
            buy, sell = templates["buy"], templates["sell"]
            delta = pairs * (sell["gross"] - buy["gross"] - buy["fee"] - sell["fee"])
            db.execute("UPDATE wallet SET units=units+? WHERE asset='CHF'", (delta,))
        self.engine._verify()
        self.assertEqual(write_export(self.engine, self.output), 5002)
        ops = self.read()["operations"]
        self.assertEqual(len({r["id"] for r in ops}), 5002)
        self.assertEqual(sum(r["side"] == "buy" for r in ops), 2501)

    def test_poll_updates_retries_failure_and_rebuilds_after_restart(self):
        self.frames.now = time.time() - 60  # The reference observer uses the HP wall clock.
        self.output.mkdir()  # A directory temporarily obstructs the file path.
        worker = TradeExporter(self.engine, self.output, interval=0.05)
        worker.start()
        try:
            time.sleep(0.2)
            self.manual("buy", "export-retry-1")
            self.output.rmdir()
            self.wait_count(1)
            self.manual("sell", "export-retry-2")
            received = self.wait_count(2)
            self.assertEqual(received.get("btc_reference_capture_version"), 1)
        finally:
            worker.close()
        self.output.unlink()
        self.manual("buy", "export-while-off")
        restarted = TradeExporter(self.reopen(), self.output, interval=0.05)
        restarted.start()
        try:
            new = self.wait_count(3)
            self.assertLess(
                {r["id"] for r in received["operations"]},
                {r["id"] for r in new["operations"]},
            )
        finally:
            restarted.close()

    def test_snapshot_is_atomic_and_does_not_hold_the_engine_during_publish(self):
        self.manual("buy", "export-initial")
        write_export(self.engine, self.output)
        self.assertNotIn("btc_reference_capture_version", self.read())
        initial = self.output.read_bytes()
        self.manual("sell", "export-second")
        release = threading.Event()
        replacing = threading.Event()
        original = os.replace

        def delayed_replace(src, dst, *args, **kwargs):
            if Path(dst) == self.output:
                # The destination must still be a complete old snapshot.
                self.assertEqual(self.output.read_bytes(), initial)
                staged = json.loads(Path(src).read_text(encoding="utf-8-sig"))
                self.assertEqual(staged["totals"]["operations"], 2)
                replacing.set()
                self.assertTrue(release.wait(5))
            return original(src, dst, *args, **kwargs)

        with (
            patch("os.replace", side_effect=delayed_replace),
            ThreadPoolExecutor(2) as pool,
        ):
            publication = pool.submit(write_export, self.engine, self.output)
            try:
                self.assertTrue(replacing.wait(4), "No se observó el reemplazo atómico")
                concurrent = pool.submit(self.manual, "buy", "export-next-snapshot")
                self.assertEqual(concurrent.result(timeout=3)["side"], "buy")
                self.assertEqual(self.read()["totals"]["operations"], 1)
            finally:
                release.set()
            self.assertEqual(publication.result(timeout=3), 2)
        self.assertEqual(self.read()["totals"]["operations"], 2)
        self.assertEqual(write_export(self.engine, self.output), 3)

    def test_slow_stream_keeps_its_snapshot_without_blocking_a_committed_fill(self):
        first = self.manual("buy", "stream-first")
        decoding = threading.Event()
        release = threading.Event()
        reader = self.engine._iter_orders

        def delayed_stream(*args, **kwargs):
            for record in reader(*args, **kwargs):
                decoding.set()
                self.assertTrue(release.wait(5))
                yield record

        with (
            patch.object(self.engine, "_iter_orders", side_effect=delayed_stream),
            ThreadPoolExecutor(2) as pool,
        ):
            writing = pool.submit(write_export, self.engine, self.output)
            try:
                self.assertTrue(decoding.wait(4))
                concurrent = pool.submit(self.manual, "sell", "stream-second")
                self.assertEqual(concurrent.result(timeout=3)["side"], "sell")
            finally:
                release.set()
            self.assertEqual(writing.result(timeout=3), 1)
        row = self.read()["operations"][0]
        self.assertEqual(row["id"], first["id"])
        self.assertEqual(
            D(str(row["cash_flow_chf"])),
            -D(str(first["gross_chf"])) - D(str(first["fee_chf"])),
        )
        self.assertEqual(write_export(self.engine, self.output), 2)
