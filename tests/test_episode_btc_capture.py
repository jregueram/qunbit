import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from market_replay import episode_btc_capture as c
from market_replay.episode_btc_reference import btc_at
from paper_trading.v2_market import SCALE, stamp
from paper_trading.v2_stream import PUBLIC_SOURCES
from scripts.morning_paper import ro


class BtcArchive(unittest.TestCase):
    def setUp(self):
        context = tempfile.TemporaryDirectory()
        self.addCleanup(context.cleanup)
        self.data = Path(context.name)
        self.wallet = sqlite3.connect(self.data / "paper_v2.sqlite3")
        self.addCleanup(self.wallet.close)
        self.wallet.row_factory = sqlite3.Row
        self.wallet.executescript("""
            CREATE TABLE funding(id,asset,units,value_cents,at);
            INSERT INTO funding VALUES('origin','CHF',1000000,1000000,'2026-01-01');
            CREATE TABLE cycles(id INTEGER PRIMARY KEY,at REAL,source,books);
            CREATE TABLE market_fills(request_id,quote_id,market_key,wallet_asset,side,units,gross,fee,
              at REAL,origin,receipt);
        """)

    def fill(self, n, at, side="buy", origin="automatic", bad=False):
        request, quote, market = f"req{n}", f"quo{n}", "gate:ASSET_USDT"
        receipt = {
            "id": "M-" + request,
            "quote_id": quote,
            "at": stamp(at),
            "quantity": "1",
            "gross_chf": 2.5,
            "fee_chf": 0.05,
            "side": side,
            "origin": origin,
            "market_key": market,
        }
        if bad:
            receipt["side"] = "otro"
        self.wallet.execute(
            "INSERT INTO market_fills VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                request,
                quote,
                market,
                "@" + market,
                side,
                SCALE,
                250,
                5,
                at,
                origin,
                json.dumps(receipt),
            ),
        )
        self.wallet.commit()

    def book(self, n, at, *, recv=None, event=None, bid="100", source=None, size="7"):
        instant = at if event is None else event
        book = {
            "bid": bid,
            "ask": "101",
            "bid_size": size,
            "ask_size": "3",
            "bid_at": instant,
            "ask_at": instant,
        }
        if recv is not None:
            book["received_at"] = recv
        self.wallet.execute(
            "INSERT INTO cycles VALUES(?,?,?,?)",
            (n, at, source or PUBLIC_SOURCES[0], json.dumps({"BTC": book})),
        )
        self.wallet.commit()

    def row(self, n):
        return self.wallet.execute(c.SELECT_FILL + " WHERE rowid=?", (n,)).fetchone()

    def proof(self, n):
        with closing(ro(self.data / c.FILE)) as db:
            return c.read_fill(db, self.row(n))

    def sync(self, at):
        return c.sync(self.data, clock=lambda: at)

    def test_all_new_fills_keep_same_prior_btc_tape_after_purge_and_restart(self):
        self.fill(1, 90)
        self.assertEqual(self.sync(95), 1)
        self.fill(2, 100)
        self.fill(3, 103)
        self.fill(4, 104, "sell", "manual")
        self.book(1, 99, recv=98, event=97)
        self.book(2, 102, recv=105, event=101, bid="98")
        self.book(3, 103, bid="99")
        self.book(4, 104, source="simulado", bid="97")
        self.assertEqual(self.sync(107), 4)
        self.assertIsNone(self.proof(1))
        proof = self.proof(2)
        ref, recorded, book, is_cycle, source = proof["books"][0]
        self.assertEqual(
            (ref, recorded, is_cycle, source),
            ("hp/cycles/1", 99, True, PUBLIC_SOURCES[0]),
        )
        self.assertEqual(
            (book["received_at"], book["bid_size"], book["ask_size"]), (98, "7", "3")
        )
        self.assertEqual(
            (proof["captured_at"], proof["depth_state"]), (107, "primera_punta")
        )
        self.assertEqual(btc_at(100, proof["books"])["mid"], "201/2")
        self.assertEqual(self.proof(4)["books"][0][0], "hp/cycles/3")
        self.wallet.execute("DELETE FROM cycles")
        self.wallet.commit()
        self.assertEqual(self.sync(140), 4)
        self.assertEqual(proof, self.proof(2))
        self.assertEqual(c.coverage(self.data)["por_lado"], {"buy": 2, "sell": 1})
        self.assertEqual(c.coverage(self.data)["por_estado"], {"admitido": 3})

    def test_future_received_books_conflicts_stale_and_wrong_identity(self):
        self.sync(10)
        self.book(1, 19, recv=25, event=18)
        self.fill(1, 20)
        self.fill(2, 40, "sell")
        self.book(2, 30, recv=33, event=29)
        self.book(3, 32, recv=33, event=31, bid="99")
        self.fill(3, 100)
        self.book(4, 99, event=38)
        self.fill(4, 200, bad=True)
        self.fill(5, 205)
        self.book(5, 204, recv=204, event=205)
        self.sync(205)
        states = [self.proof(i)["state"] for i in range(1, 6)]
        self.assertEqual(
            states,
            [
                "libro_antiguo_o_sin_procedencia",
                "conflicto_en_ultimo_registro",
                "libro_antiguo_o_sin_procedencia",
                "recibo_no_conciliado",
                "libro_antiguo_o_sin_procedencia",
            ],
        )
        self.assertEqual(len(self.proof(2)["books"]), 2)
        self.assertEqual(c.coverage(self.data)["ejecuciones"], 5)

    def test_idempotent_concurrent_writers_and_unambiguous_fill_identity(self):
        self.sync(40)
        self.fill(1, 100)
        self.book(1, 40)
        with ThreadPoolExecutor(2) as p:
            self.assertEqual(list(p.map(self.sync, [110, 110])), [1, 1])
        self.assertEqual(self.proof(1)["state"], "admitido")
        with closing(ro(self.data / c.FILE)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM fill_books").fetchone()[0], 1
            )
            wrong = dict(self.row(1), quote_id="de-otra-orden")
            with self.assertRaisesRegex(ValueError, "huella"):
                c.read_fill(db, wrong)
        self.wallet.execute(
            "UPDATE market_fills SET receipt=replace(receipt,'req1','req2')"
        )
        self.wallet.commit()
        with self.assertRaisesRegex(ValueError, "identidad"):
            self.sync(120)
        with self.assertRaisesRegex(ValueError, "huella"):
            c.coverage(self.data)

    def test_future_fill_is_retried_and_depth_conflicts_are_visible(self):
        self.sync(30)
        self.fill(1, 50)
        self.book(1, 49, size="5")
        self.book(2, 49, size="2")
        self.assertEqual(self.sync(48), 0)
        self.assertEqual(
            c.coverage(self.data)["por_estado"], {"pendiente_de_captura": 1}
        )
        self.assertEqual(self.sync(50), 1)
        proof = self.proof(1)
        self.assertEqual(
            (proof["state"], proof["depth_state"]), ("admitido", "tamanos_en_conflicto")
        )
        with closing(sqlite3.connect(self.data / c.FILE)) as db, db:
            db.execute(
                "UPDATE fill_books SET evidence=replace(evidence,'primera','otra') || ' '"
            )
            db.execute("UPDATE fill_books SET sha256='otro'")
        with self.assertRaisesRegex(ValueError, "huella"):
            self.proof(1)
