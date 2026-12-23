import tempfile,unittest,sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock,patch
from contextlib import closing
from paper_trading.v2_engine import Engine
from paper_trading.native_epoch_rehearsal import install_rehearsal,cash_conversion
from paper_trading.native_cutover_preflight import read_snapshot
from paper_trading.native_cutover_plan import plan_cutover
from paper_trading.native_currency import NativeInputError
from test_native_epoch_rehearsal88 import fixture,Cross,row,NOW
class OwnerRuntime(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"cutover-rehearsal88"/"paper_v2.sqlite3"
        fixture(self.path)
        self.src=read_snapshot(self.path)
        cross=Cross()
        plan=plan_cutover(self.src,now=NOW,usd_chf=cross,cash_receipt=cash_conversion(self.src,row(),cross,NOW),quotes={})
        install_rehearsal(self.path,self.src,plan)
        self.registry=SimpleNamespace(news=lambda now:{"fresh":True},cycle=Mock())
        self.engine=Engine(self.path.parent,self.registry,feed=SimpleNamespace(),clock=lambda:NOW)
        self.engine.universe=object()
        self.engine.universe_strategy=SimpleNamespace(native_rehearsal_cycle=Mock(return_value={"results":[]}))
    def test_ordinary_engine_cycle_and_state(self):
        with patch("paper_trading.native_owner_runtime.portfolio_context",return_value=({},None,{})):
            r=self.engine.step()
        self.assertEqual(r["status"],"observed")
        self.registry.cycle.assert_called_once()
        s=self.engine.state()
        self.assertEqual(s["reference"],"USD");self.assertNotIn("cash_chf",s)
        self.assertEqual(s["native_portfolio"]["mode"],"rehearsal")
        self.assertEqual(len(self.engine.stats()["equity"]),1)
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.src["source_sha256"])
    def test_persistent_emergency_control(self):
        self.engine.halt()
        self.assertTrue(self.engine.state()["halted"])
        with patch("paper_trading.native_owner_runtime.portfolio_context",return_value=({},None,{})):
            self.assertEqual(self.engine.step()["status"],"paused")
        self.engine.universe_strategy.native_rehearsal_cycle.assert_not_called()
        restarted=Engine(self.path.parent,self.registry,feed=SimpleNamespace(),clock=lambda:NOW)
        self.assertTrue(restarted.state()["halted"])
        restarted.resume()
        self.assertFalse(restarted.state()["halted"])
    def test_manual_legacy_path_cannot_write(self):
        from backend.identity import Denied
        with self.assertRaises(Denied):self.engine.market_orders.preview("kraken:XUSD","buy","1")
        self.assertEqual(read_snapshot(self.path)["source_sha256"],self.src["source_sha256"])
    def test_production_path_rejected(self):
        p=self.path.parent.parent/"qunbit-v02"/"paper_v2.sqlite3"
        p.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db,closing(sqlite3.connect(p)) as dest:db.backup(dest)
        with self.assertRaisesRegex(NativeInputError,"rehearsal_path_required"):
            Engine(p.parent,self.registry,feed=SimpleNamespace(),clock=lambda:NOW)

    def test_partial_valuation_prioritizes_held_exits_and_records_unpriced_assets(self):
        runtime=self.engine.native_runtime
        runtime.next_repair_check=runtime.next_allocation_check=NOW+300
        held={"market_key":"gate:HELD","venue":"gate","quote":"USDT"}
        other={"market_key":"gate:OTHER","venue":"gate","quote":"USDT"}
        strategy=self.engine.universe_strategy
        strategy.native_rows=Mock(return_value={r["market_key"]:r for r in (other,held)})
        strategy.bars=Mock(return_value=[])
        strategy.bars.side_effect=lambda row,include_activity=False: ([],[]) if include_activity else []
        report={"positions":[{"market":"gate:HELD"},{"market":"gate:MISSING"}],"unpriced_markets":["gate:MISSING"]}
        level=SimpleNamespace(at=NOW)
        book=SimpleNamespace(proof=None,received=NOW,bids=[level],asks=[level])
        depth={("gate","gate:HELD"):(book,None,None)}
        self.engine.hybrid_research=object()
        order=[]
        with patch.object(runtime.authority,"operational",True),patch.object(runtime,"state",return_value={
                "equity_usd":None,"halted":False,"native_portfolio":report}),patch(
                "paper_trading.native_owner_runtime.portfolio_context",return_value=({},None,depth)),patch(
                "paper_trading.native_signal_pipeline.run_native_signal",
                side_effect=lambda *a,**kw:order.append(("exit",kw["exit_only"])) or {"status":"native_hold"}),patch(
                "paper_trading.native_l2_depth88.fetch_l2",side_effect=lambda *a,**kw:order.append(("research",True))),patch(
                "learning.hybrid_tournament_v93.capture"):
            result=runtime.tick()["report"]
        self.assertEqual(order[0],("exit",True))
        self.assertEqual(order.count(("research",True)),2)
        self.assertFalse(result["execute"])
        self.assertEqual(result["results"][1]["reason"],"native_catalog_unavailable")
        self.assertEqual(strategy.bars.call_args_list[0].args[0],held)
