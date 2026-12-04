import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from paper_trading.v2_engine import Engine
from paper_trading.v2_market import PAIRS, Book
from paper_trading.v2_watch import observe, public_address


class Frames:
    source = "Libros sintéticos de prueba (no mercado)"

    def __init__(self):
        self.now = 1_800_000_000
        self.age = 0
        self.depth = D(100000)
        self.mid = {
            a: D(p) for a, p in zip(PAIRS, ("50000", "2000", "0.9", "0.8"), strict=True)
        }

    def snapshot(self):
        mult = D("0.0001")
        return {
            a: Book(
                p * (1 - mult),
                p * (1 + mult),
                self.depth,
                self.depth,
                self.now - self.age,
                self.now - self.age,
            )
            for a, p in self.mid.items()
        }

    def warmup(self):
        return {
            a: [
                (int(self.now // 300) * 300 - (7 - i) * 300, str(p * D(90 + i) / 100))
                for i in range(8)
            ]
            for a, p in self.mid.items()
        }


class Advisor:
    def __init__(self):
        self.states = {}
        self.intent = "buy"

    def cycle(self, state, cycle_id):
        self.states.setdefault(cycle_id, (self.intent, state))

    def signals(self, cycle_id):
        return {a: self.states[cycle_id][0] for a in PAIRS}

    def quantum(self, cycle_id):
        from agents.quantum_allocation import allocation
        state = self.states[cycle_id][1]
        _, metrics = allocation(dict(bars=state["closed_bars"], asof=state["asof"], source=state["history_source"]))
        return metrics["allocation"]

    def news(self, now=None):
        return {"fresh": True}


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.quotes = Frames()
        self.advisor = Advisor()
        self.engine = self.new()

    def new(self):
        return Engine(
            self.path,
            self.advisor,
            feed=self.quotes,
            clock=lambda: self.quotes.now,
            interval=1,
        )

    def tick(self):
        self.quotes.now += 1
        return self.engine.step()

    def test_next_quote_provenance_portfolio_and_recovery(self):
        self.assertEqual(self.tick()["fill_count"], 0)
        self.advisor.intent = (
            "sell"  # sampled after this cycle, consumed on the next book
        )
        buy = self.tick()
        self.assertEqual({o["side"] for o in buy["orders"]}, {"buy"})
        self.assertEqual(len([b for b in buy["balances"] if D(b["quantity"]) > 0]), 5)
        self.assertAlmostEqual(
            sum(b["value_chf"] for b in buy["balances"]), buy["equity_chf"]
        )
        self.quotes.now += 15
        sell = self.tick()
        self.assertEqual(sell["fill_count"], 8)
        self.assertLess(sell["equity_chf"], 10000)
        self.assertGreater(sell["fees_chf"], 0)
        self.assertEqual(sell["cash_chf"], sell["equity_chf"])
        reopened = self.new()
        self.assertEqual(sell["orders"], reopened.orders())
        stats = reopened.stats()
        self.assertEqual(len(stats["equity"]), 3)
        self.assertTrue(all(b["buys"] == b["sells"] == 1 for b in stats["activity"]))
        self.assertEqual(
            self.advisor.states["1"][1]["history"]["BTC"][-1],
            float(self.quotes.mid["BTC"]),
        )

    def test_suspension_risk_and_disconnection(self):
        self.tick()
        self.engine.halt()
        self.assertEqual(set(self.tick()["decisions"].values()), {"emergency_stop"})
        self.assertTrue(self.new().state()["halted"])
        self.engine.resume()
        self.quotes.age = 100
        self.assertEqual(self.tick()["fill_count"], 0)
        self.quotes.age = -10
        self.assertEqual(self.tick()["fill_count"], 0)
        with (
            patch.object(self.quotes, "snapshot", side_effect=TimeoutError()),
            self.assertRaises(TimeoutError),
        ):
            self.tick()
        self.quotes.age = 0
        self.quotes.now += 86400
        self.assertEqual(
            self.tick()["fill_count"], 0
        )  # previous recommendation expired

    def test_partial_depth_same_book_and_limit(self):
        self.quotes.depth = D("0.001")
        self.tick()
        a = self.tick()
        self.assertTrue(a["orders"])
        for fill in a["orders"]:
            self.assertLessEqual(D(fill["quantity"]), self.quotes.depth)
        b = self.engine.step()  # identical source timestamp and displayed quantity
        self.assertEqual(a["fill_count"], b["fill_count"])
        self.assertIn("depth_already_used", b["decisions"].values())

    def test_contributions_atomic_and_cold_capital_separate(self):
        self.tick()
        before = self.engine.state()
        key = "deposit-0001"

        def fund():
            return self.engine.fund("BTC", "0.01", key)

        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(4) as pool:
            [f.result() for f in [pool.submit(fund) for _ in range(4)]]
        a = fund()
        self.assertEqual(a["capital_chf"] - before["capital_chf"], 500)
        self.assertEqual(a["pnl_chf"], before["pnl_chf"])
        with self.assertRaises(ValueError):
            self.engine.fund("BTC", "0.02", key)
        for q in ["-3", "1.000000001", "nan", "inf", "0", ".5", "10e3"]:
            with self.assertRaises(ValueError):
                self.engine.fund("CHF", q, "input-0001")
        address = "0x" + "ab" * 20
        self.assertIsNone(self.engine.watch("ETH", address)[0]["observation"])
        self.assertEqual(self.engine.state()["capital_chf"], a["capital_chf"])
        with (
            patch.dict("os.environ", {"QUNBIT_WATCH_NODE": "0"}),
            self.assertRaises(ValueError),
        ):
            self.engine.refresh_watch("ETH", address)
        with patch(
            "paper_trading.v2_watch.observe",
            return_value={
                "quantity": "99",
                "height": 110,
                "source": "fixture",
                "block_hash": "0" * 64,
            },
        ):
            self.engine.refresh_watch("ETH", address)
        self.assertEqual(self.engine.watched()[0]["observation"]["quantity"], "99")
        self.assertEqual(self.engine.state()["capital_chf"], a["capital_chf"])

    def test_automatic_scheduler_and_exclusive_writer(self):
        other = self.new()
        self.engine.start()
        self.addCleanup(self.engine.close)
        deadline = time.monotonic() + 5
        while self.engine.state()["cycle"] < 2 and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertGreater(self.engine.state()["fill_count"], 0)
        with self.assertRaises(RuntimeError):
            other.start()
        self.engine.close()
        other.start()
        try:
            self.assertTrue(other.state()["running"])
        finally:
            other.close()

    def test_corrupt_portfolio_blocks_restart(self):
        self.tick()
        with closing(sqlite3.connect(self.engine.db)) as db, db:
            db.execute("UPDATE wallet SET units=units+12 WHERE asset='CHF'")
        with self.assertRaises(RuntimeError):
            self.engine.start()

    def test_independent_mark_to_market_veto(self):
        self.tick()
        self.tick()
        self.quotes.mid = {a: p / D(10) for a, p in self.quotes.mid.items()}
        state = self.tick()
        self.assertEqual(state["fill_count"], 4)
        self.assertTrue(all(v == "drawdown_limit" for v in state["decisions"].values()))

    def test_news_gate_stale_books_and_turnover(self):
        self.tick()
        with patch.object(self.advisor, "news", return_value={"fresh": False}):
            self.assertEqual(
                set(self.tick()["decisions"].values()), {"news_feed_unavailable"}
            )
        self.advisor.intent = "sell"
        bought = self.tick()
        self.assertEqual(bought["fill_count"], 4)
        with patch.object(self.advisor, "news", return_value={"fresh": False}):
            self.assertEqual(set(self.tick()["decisions"].values()), {"rotation_limit"})
            self.quotes.now += 15
            self.assertEqual(
                self.tick()["fill_count"], 8
            )  # closing risk remains available
        fill = self.engine.orders(1)[0]
        self.assertTrue(
            fill["ask_at"] and fill["spread_chf"] > 0 and fill["slippage_chf"] > 0
        )
        self.assertEqual(fill["source"], self.quotes.source)

    def test_transaction_rolls_back_if_quotes_age_inside_lock(self):
        self.tick()
        now = self.quotes.now
        with (
            patch.object(self.engine, "_evaluate"),
            patch.object(self.engine, "_refresh_bars"),
            patch.object(self.engine, "clock", side_effect=[now, now + 61]),
            self.assertRaises(ValueError),
        ):
            self.engine.step()
        self.assertEqual(self.engine.state()["fill_count"], 0)
        self.assertEqual(self.engine.state()["cycle"], 1)

    def test_real_registry_sends_next_tick_signals(self):
        from agents.registry import Registry

        registry = Registry(self.path / "integration.sqlite3")
        engine = Engine(
            self.path, registry, feed=self.quotes, clock=lambda: self.quotes.now
        )
        patcher = patch.object(
            registry, "news", return_value={"fresh": True}, create=True
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        engine.step()
        self.quotes.now += 1
        state = engine.step()
        self.assertTrue(all(r["runs"] == 2 for r in registry.list()))
        self.assertGreater(state["fill_count"], 0)
        registry.suspend(1, True)
        self.quotes.now += 1
        self.assertEqual(set(engine.step()["decisions"].values()), {"hold"})


class WatchTest(unittest.TestCase):
    def test_public_only_and_observation_semantics(self):
        self.assertEqual(
            public_address("BTC", "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"),
            "1BoatSLRHtKNngkdXEeobR76b53LETtpyT",
        )
        for a, s in [
            ("BTC", "1BoatSLRHtKNngkdXEeobR76b53LETtpyU"),
            ("ETH", "0x" + "ab" * 32),
            ("BTC", "xprv123"),
            ("USD", "seed phrase"),
        ]:
            with self.assertRaises(ValueError):
                public_address(a, s)
        address = "0x" + "12" * 20
        h = "0x" + "34" * 32

        def read(_, method, params):
            if method == "eth_chainId":
                return "0x1"
            if method == "eth_getBlockByNumber":
                return {"number": "0xc", "hash": h}
            self.assertEqual(method, "eth_getBalance")
            self.assertEqual(
                params, [address, {"blockHash": h, "requireCanonical": True}]
            )
            return hex(1234567800000000000)

        self.assertEqual(observe("ETH", address, read)["quantity"], "1.2345678")
        with self.assertRaises(ValueError):
            observe("ETH", address, lambda *_: "0x2")

    def test_bitcoin_node_must_be_watch_only_confirmed_and_current(self):
        address = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
        h = "3" * 64
        replies = {
            "getblockchaininfo": {
                "chain": "main",
                "initialblockdownload": False,
                "bestblockhash": h,
                "blocks": 3,
            },
            "getwalletinfo": {
                "private_keys_enabled": False,
                "scanning": False,
                "lastprocessedblock": {"hash": h},
            },
            "getaddressinfo": {"ismine": True},
            "listunspent": [
                {"address": address, "confirmations": 1, "amount": "0.001"}
            ],
            "getbestblockhash": h,
        }

        def fetch(_, method, params):
            return replies[method]

        self.assertEqual(observe("BTC", address, fetch)["quantity"], "0.001")
        replies["getbestblockhash"] = "4" * 64
        with self.assertRaises(ValueError):
            observe("BTC", address, fetch)
        replies["getwalletinfo"]["private_keys_enabled"] = True
        with self.assertRaises(ValueError):
            observe("BTC", address, fetch)
