"""Private IEX marks. Fixtures are synthetic. Never query production."""
from contextlib import closing
from datetime import date, datetime, timedelta
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from learning import native_horizons95 as v95
from learning import news_marks34 as source


def epoch(day, hour=15, minute=55):
    return int(datetime.fromisoformat(str(day)).replace(
        hour=hour, minute=minute, tzinfo=ZoneInfo("America/New_York")).timestamp())


class TestMarks(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.folder = self.root / "alpaca-research99"
        self.path = self.folder / "native-horizons-v95.sqlite3"
        self.bar = epoch("2026-12-22")
        self.now = self.bar + 120

    def read(self, now=None, symbols=("NVDA",)):
        return source.marks(self.root, self.now if now is None else now, symbols)

    def write(self, bar, *, market="alpaca_iex:NVDA", close=12.5, delay=60,
              mutate=None, skip=()):
        self.folder.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(v95.SCHEMA)
            for h in (900, 1800, 3600):
                if h in skip:
                    continue
                r = dict(kind="mature_label_ridge_research_v95", authority=False,
                         quote_currency="USD", entry_close=close, training_through=bar,
                         observed_at=bar+delay, training_samples=40-h//300-3,
                         input_sha256="a"*64, fee_fraction=0.0)
                if mutate and h == 1800:
                    r.update(mutate)
                db.execute("INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?,?)",
                           (market, bar, h, bar+delay, bar+h, -999, json.dumps(r), 99, self.now+100000))

    def test_missing_is_read_only(self):
        self.assertEqual(self.read(), {"NVDA": []})
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.read(float("nan")), {"NVDA": []})
        self.assertEqual(self.read(symbols=["nvda","NVDAX","NVDAON","gate:NVDA","NVDA'"]), {})

    def test_same_real_writer_contract_no_outcome_columns(self):
        bars = [(self.bar-i*300, 100-i*.05, self.bar+1) for i in reversed(range(52))]
        self.folder.mkdir()
        v95.observe(self.folder, dict(market="alpaca_iex:NVDA", currency="USD",
                                      fee_fraction=0, closed_bars=bars, at=self.bar+15))
        before = self.path.read_bytes()
        original = sqlite3.connect
        def check(db_path, **kwargs):
            self.assertTrue(kwargs["uri"] and db_path.endswith("?mode=ro"))
            db = original(db_path, **kwargs)
            def authorize(action, table, column, *_):
                if action == sqlite3.SQLITE_READ and table == "forecasts":
                    if column in ("realized", "observed", "predicted"):
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)
            return db
        with patch.object(source.sqlite3, "connect", check):
            self.assertEqual(self.read()["NVDA"], [("2026-12-22", self.bar, self.bar+15, 100.)])
        self.assertEqual(before, self.path.read_bytes())

    def test_latest_known_not_later_today_or_future_day(self):
        first = self.bar-300
        self.write(first, close=8.)
        self.write(self.bar)
        self.write(self.bar+86400, close=80.)
        self.assertEqual(self.read(self.bar+59)["NVDA"], [("2026-12-22",first,first+60,8.)])
        self.assertEqual(self.read(self.bar+60)["NVDA"], [("2026-12-22",self.bar,self.bar+60,12.5)])

    def test_earlier_valid_mark_survives_inconsistent_latest(self):
        self.write(self.bar-300)
        self.write(self.bar, mutate={"entry_close":42.})
        self.assertEqual(self.read()["NVDA"][0][1], self.bar-300)

    def test_input_agreement_currency_identity_and_freshness(self):
        bad = [
            {"input_sha256":"b"*64}, {"input_sha256":"bad"}, {"quote_currency":"USDT"},
            {"entry_close":True}, {"entry_close":0}, {"entry_close":float("nan")},
            {"entry_close":"42.0"}, {"kind":"other"}, {"authority":True},
            {"training_through":self.bar+300}, {"training_samples":30},
            {"observed_at":self.now+1}
        ]
        for i, mutation in enumerate(bad):
            self.write(self.bar-300*i, mutate=mutation)
        self.write(self.bar-300*13, skip=(3600,))
        self.write(self.bar-300*14, delay=-1)
        self.write(self.bar-300*15, delay=300)
        self.write(self.bar-300*16+1)
        self.write(self.bar, market="gate:NVDAX_USDT")
        self.write(self.bar, market="alpaca_iex:NVDAON")
        self.write(self.bar, market="alpaca_iex:MSFT")
        self.assertEqual(self.read()["NVDA"], [])
        self.assertEqual(len(self.read(symbols="MSFT")["MSFT"]), 1)

    def test_dst_weekends_hours_and_sorting(self):
        for day in ("2026-07-06","2026-12-21","2026-12-20"):
            self.write(epoch(day))
        self.write(epoch("2026-12-22",8,30))
        self.write(epoch("2026-12-22",16,20))
        got = self.read(self.now+3600)["NVDA"]
        self.assertEqual([m[0] for m in got], ["2026-07-06","2026-12-21"])

    def test_bad_receipt_and_target(self):
        self.write(self.bar)
        self.write(self.bar-300)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE forecasts SET receipt='{' WHERE bar=? AND horizon=900",(self.bar,))
            db.execute("UPDATE forecasts SET target=target-300 WHERE bar=? AND horizon=3600",(self.bar-300,))
        self.assertEqual(self.read()["NVDA"], [])

    def test_110_session_cap(self):
        d = date(2026,12,22)
        days = []
        while len(days)<112:
            if d.weekday()<5:
                days.append(d.isoformat())
                self.write(epoch(d))
            d -= timedelta(days=1)
        self.assertEqual([m[0] for m in self.read()["NVDA"]], list(reversed(days[:110])))

