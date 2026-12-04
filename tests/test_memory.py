from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from backend.ledger import Ledger
from compliance.radar import radar
from memory.consolidate import consolidate
from memory.core import Memory, KINDS
from scripts.observe_ecb import parse


class Records(unittest.TestCase):
    def test_retrospective_edit_blocked_and_paper_report(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            memory = Memory(directory / "memory.sqlite3")
            ledger = Ledger(directory / "ledger.sqlite3")
            ledger.demo("in")
            ledger.demo("out")
            self.assertEqual(consolidate(memory, ledger), consolidate(memory, ledger))
            day = "2026-12-03T00:00:00+00:00"
            for kind in KINDS:
                memory.remember(kind, kind, day, "test", {"x": 3})
            with self.assertRaises(ValueError):
                memory.remember("neural", "neural", day, "test", {"x": 4})
            self.assertEqual(memory.recall("neural", "2025-01-01T00:00:00Z"), [])
            self.assertEqual(memory.recall("neural", day)[0]["facts"], {"x": 3})
            report = radar(ledger.orders())
            self.assertIsNone(report["classification"])
            row = next(iter(report["years"].values()))
            self.assertEqual(row["fills"], 2)
            self.assertEqual(row["turnover_cents"], 1990)

    def test_ecb_input(self):
        raw = b"CURRENCY,CURRENCY_DENOM,FREQ,TIME_PERIOD,OBS_VALUE\nCHF,EUR,D,2025-01-03,0.93"
        now = datetime(2025, 1, 7, tzinfo=timezone.utc)
        self.assertFalse(parse(raw, now)["executable"])
        for bad in (
            raw.replace(b"CHF", b"USD"),
            raw.replace(b"2025", b"2030"),
            raw.replace(b"0.93", b"NaN"),
        ):
            with self.assertRaises(ValueError):
                parse(bad, now)
