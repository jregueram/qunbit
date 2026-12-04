import json
import tempfile
import unittest
import zlib
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.identity import Denied
from market_replay.qpu_contribution import first_snapshot
from paper_trading.market_orders import record_mark
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book, stamp
from paper_trading.valuation_kraken import confirmed
from paper_trading.valuation_marks import StaleValuationInput, recover
from scripts.frozen_portfolio import market_data
from tests.test_v2_engine import Advisor, Frames


class ValuationOnlyTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.feed = Frames()
        self.t = self.feed.now
        self.engine = Engine(
            Path(area.name), Advisor(), feed=self.feed, clock=lambda: self.feed.now
        )
        self.orders = self.engine.market_orders
        self.rows = {}
        for venue, base, ccy, code in (
            ("kraken", "CLOUD", "USD", "CLOUDUSD"),
            ("gate", "FOO", "USDT", "FOO_USDT"),
            ("mexc", "BAR", "USDT", "BARUSDT"),
            ("kraken", "OK", "CHF", "OKCHF"),
        ):
            k = venue + ":" + code
            row = {
                "market_key": k,
                "venue": venue,
                "market_id": code,
                "base": base,
                "quote": ccy,
                "asset_class": "crypto",
                "manual_available": True,
            }
            self.rows[k] = row
            with self.engine._conn(True) as db:
                db.execute(
                    "INSERT INTO market_instruments VALUES(?,?,?,?,?,?)",
                    ("@" + k, k, base, "crypto", "0.5", self.t - 100),
                )
                db.execute("INSERT INTO wallet VALUES(?,100000000)", ("@" + k,))
        self.engine.universe = SimpleNamespace(
            lookup=lambda key, now: self.rows.get(key)
        )
        self.stale = {"CLOUDUSD", "USDTCHF"}

        def rest(venue, symbol):
            now = self.feed.now
            st = now - 80 if symbol in self.stale else now - 2
            return Book(D(1), D("1.02"), D(100), D(100), st, now - 1, now)

        self.rest = rest
        active = patch("paper_trading.market_orders.market_book", rest)
        active.start()
        self.addCleanup(active.stop)
        self.batch = []
        self.orders.valuation_snapshots = self.capture

    def capture(self, names):
        self.batch.append(set(names))
        items = {}
        for symbol in names:
            bids = [{"price": f"0.{i:02}", "qty": "2.0000"} for i in range(99, 89, -1)]
            asks = [
                {"price": f"1.{i:02}", "qty": f"0.{i + 100:04}"} for i in range(10, 20)
            ]
            name = {"CLOUDUSD": "CLOUD/USD", "USDTCHF": "USDT/CHF"}.get(symbol, symbol)
            data = {
                "symbol": name,
                "timestamp": stamp(self.feed.now - 0.2).replace("+00:00", "Z"),
                "checksum": 4161353117,
                "bids": bids,
                "asks": asks,
            }
            book, proof = confirmed(data, {name}, self.feed.now)
            items[symbol] = book, {**proof, "rest_pair": symbol}
        return items

    def test_batch_marks_actual_holdings_but_not_depth_ticks_fills_or_qpu_samples(self):
        with self.assertRaises(StaleValuationInput):
            self.orders.quote_book("kraken:CLOUDUSD")
        with self.assertRaises(Denied):
            self.orders.preview("kraken:CLOUDUSD", "buy", "1")
        self.assertEqual(self.batch, [])
        self.orders.refresh_marks()
        self.assertEqual(self.batch, [{"CLOUDUSD", "USDTCHF"}])
        state = self.engine.state()
        holdings = {r["market_key"]: r for r in state["market_positions"]}
        self.assertEqual(set(holdings), set(self.rows))
        for k, r in holdings.items():
            v = r["valuation"]
            if k == "kraken:OKCHF":
                self.assertEqual(v["snapshots"], {})
                continue
            which = "nativo" if k == "kraken:CLOUDUSD" else "fx"
            self.assertEqual(v["snapshots"][which]["checksum"], 4161353117)
            self.assertEqual(v["usage"], "solo_valoracion")
            self.assertEqual(v["legs"][which]["source"], "Kraken WebSocket v2 · L2")
            self.assertEqual(r["marked_at"], stamp(self.t - 2))
            self.assertEqual(
                r["price_chf"], float((D(".99") + D("1.1") * D("1.02")) / 2)
            )
        with self.engine._conn() as db:
            for name in (
                "fills",
                "market_fills",
                "market_quotes",
                "spent_levels",
                "market_used_levels",
            ):
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {name}").fetchone()[0], 0
                )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM market_valuation_receipts").fetchone()[
                    0
                ],
                3,
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM market_mark_history WHERE wallet_asset='@kraken:CLOUDUSD'"
                ).fetchone()[0],
                0,
            )
            self.assertIsNone(
                first_snapshot(db, "kraken:CLOUDUSD", self.t - 4, self.t + 1, "buy")
            )
            proof = json.loads(
                zlib.decompress(
                    db.execute(
                        "SELECT proof FROM market_valuation_receipts WHERE market_key='gate:FOO_USDT'"
                    ).fetchone()[0]
                )
            )
            self.assertEqual(
                proof["fx"]["snapshot"]["levels"]["bids"][0], ["0.99", "2.0000"]
            )
            mark, _ = market_data(db, "@gate:FOO_USDT", {"books": {}}, self.t)
            self.assertIn("WebSocket", mark["origin"])
        self.orders.refresh_marks()
        self.assertEqual(len(self.batch), 1)
        self.assertEqual(state["fill_count"], 0)

    def test_return_to_rest_supersedes_proof_but_preserves_archive(self):
        self.orders.refresh_marks()
        with self.engine._conn(True) as db:
            old = self.rest("kraken", "CLOUDUSD")
            raw = Book(
                old.bid,
                old.ask,
                old.bid_size,
                old.ask_size,
                self.t - 10,
                self.t - 10,
                self.t - 1,
            )
            row = {
                **self.rows["kraken:CLOUDUSD"],
                "source": "old",
                "native_depth": raw.record(),
            }
            record_mark(db, row, raw, self.t + 1)
            kept = db.execute(
                "SELECT price FROM market_instruments WHERE market_key='kraken:CLOUDUSD'"
            ).fetchone()[0]
            self.assertNotEqual(D(kept), raw.mid)
        self.feed.now += 20
        self.stale.clear()
        self.orders.refresh_marks()
        with self.engine._conn() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM market_valuation_receipts").fetchone()[
                    0
                ],
                3,
            )
        pos = {x["market_key"]: x for x in self.engine.state()["market_positions"]}
        self.assertEqual(pos["kraken:CLOUDUSD"]["valuation"]["snapshots"], {})
        self.assertEqual(
            pos["kraken:CLOUDUSD"]["valuation"]["source"], "Libro público REST"
        )

    def test_sold_between_reads_wrong_alias_or_outdated_other_leg_is_never_marked(self):
        key = "kraken:CLOUDUSD"

        def raced(names):
            with self.engine._conn(True) as db:
                db.execute("UPDATE wallet SET units=0 WHERE asset=?", ("@" + key,))
            return self.capture(names)

        self.orders.valuation_snapshots = raced
        self.orders.refresh_marks()
        with self.engine._conn() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM market_valuation_receipts WHERE market_key=?", (key,)
                ).fetchone()
            )
        native = self.rest("kraken", "CLOUDUSD")
        fx = self.rest("kraken", "USDCHF")
        failed = StaleValuationInput(self.rows[key], native, fx)

        def swapped(names):
            entries = self.capture(names)
            b, p = entries["CLOUDUSD"]
            return {"CLOUDUSD": (b, {**p, "rest_pair": "OTHERUSD"})}

        self.assertEqual(recover({key: failed}, swapped, lambda: self.feed.now), [])
        gate = "gate:FOO_USDT"
        self.assertEqual(
            recover(
                {gate: StaleValuationInput(self.rows[gate], native, fx)},
                lambda _: self.fail("plaza no admisible"),
                lambda: self.feed.now,
            ),
            [],
        )
