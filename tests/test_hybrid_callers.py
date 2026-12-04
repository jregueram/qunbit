"""Exercise the hybrid allocator at both public paper-engine entry points."""
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_engine import Engine
from tests.test_v2_engine import Advisor, Frames
from tests.test_universe_strategy import FixtureUniverse


class History(Frames):
    def warmup(self):
        return {
            asset: [(self.now - (79-i)*300, str(mid * Decimal(20+i)/100))
                    for i in range(80)]
            for asset, mid in self.mid.items()
        }


class HybridCallersTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.feed = History()
        self.engine = Engine(Path(directory.name), Advisor(), autonomous_paper=True,
                             feed=self.feed, clock=lambda:self.feed.now)

    def test_core_records_proposal_and_fills_from_dated_input(self):
        self.engine.step()
        self.feed.now += 1
        with patch("paper_trading.hybrid_allocation.propose", return_value={
            "target_fraction": .72, "method": "test_only", "reason": "controlled allocation"
        }) as predict:
            result = self.engine.step()
        self.assertGreater(result["fill_count"], 0)
        first = predict.call_args_list[0].kwargs
        self.assertEqual(len(first["closes"]),80)
        self.assertTrue(all(t <= first["as_of"] for t, _ in first["closes"]))
        with self.engine._conn() as db:
            report = json.loads(db.execute("SELECT report FROM scans ORDER BY cycle DESC LIMIT 1").fetchone()[0])
            self.assertEqual(report["BTC"]["hybrid_allocation"]["target_fraction"], .72)
            self.assertGreater(db.execute("SELECT gross FROM fills ORDER BY id LIMIT 1").fetchone()[0],400000)

    def test_core_respects_final_wait_before_posting_a_fill(self):
        self.engine.step()
        self.feed.now += 1
        with patch("paper_trading.hybrid_allocation.propose", return_value={"target_fraction": .72}), \
                patch("learning.qwen_rules.final_decision", return_value={"action":"wait","at":self.feed.now}) as final:
            result = self.engine.step()
        self.assertTrue(final.called)
        self.assertEqual(result["fill_count"], 0)

    def test_extended_market_uses_native_closes_and_keeps_causal_evidence(self):
        engine=self.engine
        row=FixtureUniverse().row
        key=row["market_key"]
        worker=UniverseStrategy(engine, clock=lambda:self.feed.now)
        raw=self.feed.warmup()["BTC"]
        history=[(t,float(p),self.feed.now) for t,p in raw]
        book=self.feed.snapshot()["BTC"]
        sample=dict(row=row, book=book, native=book.mid, bars=history[-32:], allocation_bars=history,
                    source="synthetic",trade_activity=[1]*5)
        state=dict(cash_chf=10_000,equity_chf=10_000,signal_cycle=1,news_gate={"fresh":True})
        with patch("paper_trading.hybrid_allocation.propose",return_value={
                "target_fraction": .86, "method": "test_only"}) as predict:
            candidate, report=worker._candidate(key,sample,state,self.feed.now,None,None,"buy",False,None,{},
                                               {"factor":1,"veto":False},held=0)
        self.assertIsNotNone(candidate,report)
        self.assertEqual(candidate["args"]["allocation_fraction"],.86)
        self.assertEqual(report["hybrid_allocation"]["quote_currency"], "USDT")
        self.assertEqual(predict.call_args.kwargs["closes"][-1],history[-1][:2])
        self.assertEqual(len(predict.call_args.kwargs["closes"]),80)
