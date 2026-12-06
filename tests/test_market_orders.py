import concurrent.futures
import json
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from tests.test_v2_engine import Advisor, Frames


class MarketOrderTests(unittest.TestCase):
    def test_fx_lots_both_sides_current_minimum_depth_rounding_and_idempotency(self):
        from paper_trading.market_orders import converted

        # Anonymous low-notional token sale, modelled entirely in this temporary wallet.
        pair = "gate:TEST_USDT"
        api_rules = {"quantity_step":".1","min_quantity":"5","min_quote":".5"}
        fx_available = [D("100")]
        def prices(_):
            now = self.feed.now
            native = Book(D("1"),D("1.0001"),D(100),D(100),now,now,now)
            fx = Book(D(".85"),D(".8501"),fx_available[0],fx_available[0],now,now,now)
            return {**self.row,"market_id":"TEST_USDT","market_key":pair,"base":"TEST",
                    "native_depth":native.record(),"fx_depth":fx.record(),"fx_rules":dict(api_rules)}, converted(native,fx)
        with patch.object(self.orders,"quote_book",side_effect=prices):
            with self.assertRaisesRegex(Denied,"mínimo oficial"):
                self.orders.preview(pair,"buy","1.93")
            # Buying ten units needs a 10.1-unit FX lot. Raw demand would fit 10.05.
            fx_available[0]=D("10.05")
            with self.assertRaisesRegex(Denied,"liquidez"):
                self.orders.preview(pair,"buy","10")
            fx_available[0]=D("100")
            buy=self.orders.preview(pair,"buy","10")
            fill=self.orders.execute(pair,"buy","10","fx-test-buy",buy["quote_id"])
            self.assertEqual(D(fill["fx_order"]["quantity"]),D("10.1"))
            self.assertEqual(fill["quote_currency"],"USDT")
            self.assertIn("cost_schedule",fill)
            with self.assertRaisesRegex(Denied,"mínimo oficial"):
                self.orders.preview(pair,"sell","5")  # After native slippage only 4.9975 USDT.
            sale=self.orders.preview(pair,"sell","5.01")
            self.assertEqual(D(sale["fx_order"]["quantity"]),5)
            api_rules["min_quantity"]="6"
            with self.assertRaisesRegex(Denied,"mínimo oficial"):
                self.orders.execute(pair,"sell","5.01","fx-test-sell",sale["quote_id"])
            api_rules["min_quantity"]="5"
            actual=self.orders.execute(pair,"sell","5.01","fx-test-sell",sale["quote_id"])
            self.assertEqual(actual["gross_chf"],4.24)
            self.assertEqual(self.orders.execute(pair,"sell","5.01","fx-test-sell",sale["quote_id"]),actual)
            with self.engine._conn() as db:
                used=db.execute("SELECT spent FROM market_used_levels WHERE market_key=? AND side='sell'",("kraken:USDTCHF",)).fetchone()
                self.assertEqual(D(used[0]),5)
                self.assertEqual(db.execute("SELECT count(*) FROM market_fills").fetchone()[0],2)
            self.engine._verify()

    def test_missing_fx_rules_allow_mark_and_block_preview_without_mutation(self):
        from paper_trading.market_orders import MarketOrders
        from types import SimpleNamespace

        native = Book(D("1"),D("1.0001"),D(100),D(100),self.feed.now,self.feed.now,self.feed.now)
        fxrow = {"base":"USDT","quote":"CHF","catalog_observed_at":self.feed.now-21601}
        self.engine.universe = SimpleNamespace(lookup=lambda key,now:fxrow if key=="kraken:USDTCHF" else {**self.row,"manual_available":True})
        with patch("paper_trading.market_orders.market_book",return_value=native):
            real = MarketOrders(self.engine)
            row,book=real.quote_book(self.key)
            self.assertTrue(book.current(self.feed.now))
            self.assertIsNone(row["fx_rules"])
            with self.assertRaisesRegex(Denied,"Faltan los mínimos oficiales"):
                real.preview(self.key,"buy","20")
            with self.engine._conn() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM market_quotes").fetchone()[0],0)

    def test_books_must_be_current_on_both_legs_after_small_clock_lead(self):
        from types import SimpleNamespace
        from paper_trading.market_orders import MarketOrders
        from paper_trading.valuation_marks import StaleValuationInput

        self.engine.universe = SimpleNamespace(lookup=lambda key, now: (
            {**self.row, "manual_available": True} if key == self.key else None
        ))
        orders = MarketOrders(self.engine)
        start = self.feed.now
        def depth(at):
            return Book(D(1), D(1), D(100), D(100), at, at, start)

        for native_offset, fx_offset, advance, expected_wait, allowed in (
            (0.5, 0, True, 0.5, True),
            (0, 0.75, True, 0.75, True),
            (0.5, 0, False, 0.5, False),
            (0.5, -59.75, True, None, False),
            (1.5, 0, True, None, False),
            (-90, 0, True, None, False),
        ):
            with self.subTest(native=native_offset, fx=fx_offset, advance=advance):
                self.feed.now = start
                def wait(seconds):
                    if advance:
                        self.feed.now += seconds

                def observed(venue, symbol):
                    return depth(start + (fx_offset if venue == "kraken" else native_offset))

                with patch.object(orders.stop_event, "wait", side_effect=wait) as sleeper, \
                     patch("paper_trading.market_orders.market_book", side_effect=observed):
                    if allowed:
                        meta, book = orders.quote_book(self.key)
                        self.assertTrue(book.current(self.feed.now))
                        self.assertEqual(meta["native_depth"]["bid_at"], start + native_offset)
                        self.assertEqual(meta["fx_depth"]["bid_at"], start + fx_offset)
                    else:
                        with self.assertRaises(StaleValuationInput):
                            orders.quote_book(self.key)
                if expected_wait is None:
                    sleeper.assert_not_called()
                else:
                    sleeper.assert_called_once_with(expected_wait)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.feed = Frames()
        self.engine = Engine(
            self.path, Advisor(), feed=self.feed, clock=lambda: self.feed.now
        )
        self.orders = self.engine.market_orders
        self.key = "gate:DOGE_USDT"
        self.row = dict(
            market_key=self.key,
            market_id="DOGE_USDT",
            venue="gate",
            base="DOGE",
            quote="USDT",
            source="Gate × Kraken",
        )
        self.price = D("1.0001")
        self.depth = D(150)

        def book(key):
            b = Book(
                D(1),
                self.price,
                self.depth,
                self.depth,
                self.feed.now,
                self.feed.now,
                self.feed.now,
            )
            return {**self.row, "native_depth": b.record()}, b

        ctx = patch.object(self.orders, "quote_book", side_effect=book)
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_roundtrip_concurrent_retry_and_restart(self):
        q = self.orders.preview(self.key, "buy", "100")

        def fill(i):
            return self.orders.execute(
                self.key, "buy", "100", "choice-001", q["quote_id"]
            )

        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            result = list(ex.map(fill, range(4)))
        self.assertEqual(len({r["id"] for r in result}), 1)
        with self.assertRaises(Denied):
            self.orders.execute(self.key, "buy", "90", "choice-001", q["quote_id"])
        with self.assertRaises(Denied):
            self.orders.preview(self.key, "buy", "51")
        sell = self.orders.preview(self.key, "sell", "100")
        self.orders.execute(self.key, "sell", "100", "choice-002", sell["quote_id"])
        self.assertEqual(self.orders.position_units(self.key), 0)
        self.engine._verify()
        state = self.engine.state()
        self.assertEqual(
            state["executions_by_market"],
            [dict(asset="DOGE", market_key=self.key, origin="manual", buys=1, sells=1)],
        )
        self.assertEqual(state["fill_count"], 2)
        restarted = Engine(
            self.path, Advisor(), feed=self.feed, clock=lambda: self.feed.now
        )
        restarted._verify()
        self.assertLess(restarted.state()["equity_chf"], 10000)

    def test_delayed_fill_keeps_fresher_mark_and_auditable_cycle_values(self):
        buy = self.orders.preview(self.key, "buy", "10")
        self.orders.execute(self.key, "buy", "10", "receipt-001", buy["quote_id"])
        self.engine.step()
        sell = self.orders.preview(self.key, "sell", "2")
        self.feed.now += 1
        earlier = self.orders.quote_book(self.key)
        self.feed.now += 2
        self.price = D("1.02")
        current = self.orders.quote_book(self.key)
        self.orders.refresh_marks()
        self.feed.now += 1
        with patch.object(self.orders, "quote_book", return_value=earlier):
            receipt = self.orders.execute(self.key, "sell", "2", "receipt-002", sell["quote_id"])
        self.assertEqual(receipt["book"], earlier[1].record())
        self.assertEqual(self.engine.state()["prices"]["@" + self.key], float(current[1].mid))
        self.engine.step()
        self.orders.refresh_marks()
        with self.engine._conn() as db:
            history = db.execute("SELECT * FROM market_mark_history ORDER BY first_cycle").fetchall()
            self.assertEqual([(h["first_cycle"], D(h["price"])) for h in history],
                             [(1, earlier[1].mid), (2, current[1].mid)])
            self.assertEqual(json.loads(history[1]["native_book"]), current[0]["native_depth"])
            self.assertIsNone(history[1]["fx_book"])
            saved = db.execute("SELECT marked_at FROM market_instruments WHERE market_key=?",
                               (self.key,)).fetchone()[0]
            self.assertEqual(saved, self.feed.now)
        from paper_trading.v2_history import compact
        with self.engine._conn(True) as db:
            compact(db, self.feed.now + 8*86400, 2)
            self.assertEqual([r[0] for r in db.execute("SELECT first_cycle FROM market_mark_history")], [2])

    def test_expiry_slippage_quantum_and_halt(self):
        q = self.orders.preview(self.key, "buy", "10")
        self.price = D("1.001")
        with self.assertRaises(Denied):
            self.orders.execute(self.key, "buy", "10", "choice-003", q["quote_id"])
        self.price = D("1.0001")
        with self.assertRaises(Denied):
            self.orders.execute(
                self.key, "buy", "10", "choice-004", q["quote_id"], quantum_receipt={}
            )
        self.feed.now += 26
        with self.assertRaises(Denied):
            self.orders.execute(self.key, "buy", "10", "choice-005", q["quote_id"])
        with self.engine._conn(True) as db:
            db.execute("UPDATE portfolio SET halted=1")
        with self.assertRaises(Denied):
            self.orders.preview(self.key, "buy", "10")
        self.assertEqual(self.engine.state()["fill_count"], 0)

    def test_extended_ledger_requires_matching_pretrade_and_rechecks_fees(self):
        from learning.qwen_rules import record_decision
        self.engine.registry.quantum_profile="committee_async_qpu"
        self.engine.autonomous_paper=True
        (self.engine.directory/"qwen-pretrade.json").write_text("{}")
        tag="committee-fixture-1"
        now=self.feed.now
        review=dict(asset=self.key,side="buy",veto=False,factor=1,applied=9,
                    profile="committee_async_qpu",signal_cycle=11,decision_at=now,
                    expires_at=now+60,quantum_status="sin_dictamen_qpu")
        quote=self.orders.preview(self.key,"buy","10",automatic=True)
        def execute():
            return self.orders.execute(self.key,"buy","10",tag,quote["quote_id"],committee_receipt=review)
        with self.assertRaises(Denied):
            execute()
        from backend.qwen_peer import await_pretrade
        proposal=dict(market=self.key,side="buy",quantity="10",action="pass",at=now,
                      evidence=dict(route="extended",expires=now+50,gross_chf=str(quote["gross_chf"]),fee_chf="0"))
        # A native grant at zero fee still cannot cover the higher fee at commit time.
        low_fee=await_pretrade(self.engine.directory,tag,proposal,lambda:self.feed.now)
        review["qwen_final"]=low_fee
        with self.assertRaises(Denied):execute()
        proposal["evidence"]=dict(proposal["evidence"],fee_chf=str(quote["fee_chf"]))
        altered=dict(low_fee,evidence=proposal["evidence"])
        review["qwen_final"]=altered
        record_decision(self.engine.directory,tag,altered)
        with self.assertRaises(Denied):execute()
        decision=await_pretrade(self.engine.directory,tag,proposal,lambda:self.feed.now)
        review["qwen_final"]=decision
        self.feed.now+=26
        with self.assertRaises(Denied):execute()
        quote=self.orders.preview(self.key,"buy","10",automatic=True)
        result=execute()
        self.assertEqual(result["origin"],"automatic")
        self.assertEqual(result["committee"]["qwen_final"],decision)

    def test_async_committee_profile_and_physical_zero(self):
        self.engine.registry.quantum_profile = "committee_async_qpu"
        q = self.orders.preview(self.key, "buy", "10")
        key = q["quote_id"]
        now = self.feed.now
        review = dict(
            asset=self.key,
            side="buy",
            veto=False,
            factor=0.9,
            applied=9,
            profile="committee_async_qpu",
            signal_cycle=11,
            decision_at=now,
            expires_at=now + 15,
            quantum_status="sin_dictamen_qpu",
        )
        with self.assertRaises(Denied):
            self.orders.execute(
                self.key,
                "buy",
                "10",
                "algo-00000001",
                key,
                committee_receipt={**review, "expires_at": now},
            )
        physical = dict(
            asset=self.key,
            job_id="fixture",
            backend="fixture",
            physical=True,
            input_hash="a" * 64,
            decision_at=now,
            expires_at=now + 15,
            target_pct=0,
        )
        with self.assertRaises(Denied):
            self.orders.execute(
                self.key,
                "buy",
                "10",
                "algo-00000001",
                key,
                quantum_receipt=physical,
                committee_receipt={**review, "quantum_status": "dictamen_fisico"},
            )
        self.engine.registry.quantum_profile = "hardware_required"
        with self.assertRaises(Denied):
            self.orders.execute(
                self.key, "buy", "10", "algo-00000001", key, committee_receipt=review
            )
        self.engine.registry.quantum_profile = "committee_async_qpu"
        auto = self.orders.execute(
            self.key, "buy", "10", "algo-00000001", key, committee_receipt=review
        )
        self.assertEqual(
            (auto["origin"], auto["quantum_status"], auto["quantum"]),
            ("automatic", "sin_dictamen_qpu", None),
        )
        self.assertEqual(auto["committee"]["applied"], 9)
        self.engine._verify()
