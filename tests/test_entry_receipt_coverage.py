import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engines.quantum.physical import ASYNC_PAPER
from market_replay.entry_receipt_coverage import coverage, epoch
from paper_trading.universe_strategy import UniverseStrategy
from tests.test_episode_entry_rules import buy_decision
from tests.test_universe_strategy import FixtureUniverse
from tests.test_v2_engine import Frames


class RecentReceipts(unittest.TestCase):
    def test_normal_worker_rejects_missing_depth_before_deciding(self):
        feed = Frames()
        book = feed.snapshot()["BTC"]
        row = FixtureUniverse()
        physical = SimpleNamespace(profile=ASYNC_PAPER, recent_markets=lambda at: {})
        orders = SimpleNamespace(
            held_keys=list, quote_book=Mock(), execute=Mock()
        )
        with tempfile.TemporaryDirectory() as tmp:
            worker = UniverseStrategy(
                SimpleNamespace(
                    directory=Path(tmp),
                    registry=SimpleNamespace(
                        physical=physical, quantum_profile=ASYNC_PAPER
                    ),
                    market_orders=orders,
                    universe=row,
                ),
                clock=lambda: feed.now,
            )
            with (
                patch.object(worker, "bars", return_value=([[900, 11, 901]], [])),
                patch.object(worker, "evaluate") as evaluate,
                patch.object(worker, "audit_measurements", return_value=[]),
            ):
                for missing in (
                    {},
                    {"native_depth": {}},
                    {"native_depth": {"ask": "11"}},
                ):
                    orders.quote_book.return_value = missing, book
                    worker.step()
                    self.assertEqual(
                        worker.snapshot["markets"][row.key]["status"], "sin_datos"
                    )
                evaluate.assert_not_called()
                orders.execute.assert_not_called()
                orders.quote_book.return_value = {"native_depth": book.record()}, book
                worker.step()
                sample = evaluate.call_args.args[0][row.key]
                self.assertEqual(sample["audit_depth"]["native_depth"], book.record())

    def test_audit_dates_require_exact_timezone(self):
        self.assertEqual(
            epoch("2026-12-03T19:00:00+01:00"), epoch("2026-12-03T18:00:00Z")
        )
        with self.assertRaises(ValueError):
            epoch("2026-12-03T19:00:00")

    def test_aggregate_routes_bounds_independent_of_realized_profit(self):
        fill, r, a, p = buy_decision()
        with (
            closing(sqlite3.connect(":memory:")) as wallet,
            closing(sqlite3.connect(":memory:")) as journal,
            closing(sqlite3.connect(":memory:")) as archive,
        ):
            wallet.row_factory = journal.row_factory = archive.row_factory = sqlite3.Row
            wallet.executescript(
                "CREATE TABLE fills(at REAL); CREATE TABLE market_fills(market_key,request_id,origin,side,at,receipt);"
            )
            journal.execute(
                "CREATE TABLE attempts(id,market,side,status,at,receipt,job)"
            )
            archive.execute("CREATE TABLE inputs(payload)")
            archive.execute("INSERT INTO inputs VALUES (?)", (json.dumps(p),))
            journal.execute(
                "INSERT INTO attempts VALUES (:id,:market,:side,:status,:at,:receipt,:job)",
                a,
            )
            for side, at, origin, receipt in (
                ("buy", 910, "automatic", r),
                ("buy", 911, "automatic", r),
                ("sell", 911, "automatic", r),
                ("buy", 911, "manual", {}),
                ("buy", 911.1, "automatic", {}),
            ):
                wallet.execute(
                    "INSERT INTO market_fills VALUES (?,?,?,?,?,?)",
                    (
                        fill["market_key"],
                        fill["request_id"],
                        origin,
                        side,
                        at,
                        json.dumps(receipt),
                    ),
                )
            wallet.execute("INSERT INTO fills VALUES (911)")
            expected = {
                "fills_nucleo": 1,
                "ampliados_automaticos": {"buy": 1, "sell": 1},
                "regla_y_ventana_escritas": {"buy": 1, "sell": 1},
                "verificacion_compras": {"regla_reproducida": 1},
            }
            self.assertEqual(coverage(wallet, journal, archive, 910, 911), expected)
            self.assertEqual(
                coverage(wallet, journal, archive, 911, 912)["verificacion_compras"],
                {"evidencia_malformada": 1},
            )
            with self.assertRaises(ValueError):
                coverage(wallet, journal, archive, 911, 910)
