import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from paper_trading.universe_strategy import UniverseStrategy, QPU_BATCH
from paper_trading.v2_market import stamp
from engines.quantum.physical import ASYNC_PAPER
from learning.qwen_rules import final_decision

class PhysicalPriority(unittest.TestCase):
    def test_existing_provider_receipt_gets_rechecked_before_batch_fills(self):
        time=1800000000
        with tempfile.TemporaryDirectory() as temp:
            strategy=UniverseStrategy.__new__(UniverseStrategy)
            profile=Mock(quantum_profile=ASYNC_PAPER)
            profile.physical.enabled=False
            strategy.engine=SimpleNamespace(registry=profile,directory=Path(temp))
            strategy.pinned=[]
            markets={str(i):{} for i in range(QPU_BATCH+1)}
            strategy.screen=lambda k,*args,**kwargs: ({"side":"buy","net":int(k)},{})
            strategy.admit_entries=Mock(return_value={})
            strategy.opinion=Mock(return_value={})
            strategy.consider=Mock(return_value={})
            state=dict(signal_cycle=1,signal_asof=stamp(time),asof=stamp(time),halted=False)
            with patch("paper_trading.universe_strategy.paper_limits.active_markets",return_value=["0"]):
                strategy._evaluate(markets,{}, {},state,time)
            selected=strategy.opinion.call_args.args[0]
            self.assertEqual(selected[0],"0")
            self.assertEqual(len(selected),QPU_BATCH)
            self.assertEqual(selected[1:],sorted(set(markets)-{"0"},key=int,reverse=True)[:QPU_BATCH-1])

    def test_final_explanation_preserves_binding_and_fallback(self):
        receipt=dict(provider="Quandela Cloud",backend="qpu:belenos",job_id="test-id",target_pct=5,
                     received=102,expires=120,instrument="test",side="buy",input_hash="abc")
        decision=final_decision("test","buy",110,"10",[receipt],eligible_scope=False)
        self.assertEqual(decision["physical"],[receipt])
        self.assertIn("procesadores",decision["reason"])
        fallback=final_decision("test","buy",110,"10",[],eligible_scope=False)
        self.assertEqual((fallback["action"],fallback["physical"]),("pass",[]))
