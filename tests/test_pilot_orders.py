from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal as D
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from backend.identity import Denied
from paper_trading.entry_calibration import COST_EVIDENCE
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from tests.test_v2_engine import Advisor, Frames


class AutomaticPilot(unittest.TestCase):
    def test_concurrent_aliases_share_cap_and_journal_protection_controls_only_automatic_buys(self):
        with tempfile.TemporaryDirectory() as folder:
            tape=Frames()
            clock=lambda:tape.now
            advisor=Advisor()
            engine=Engine(Path(folder),advisor,feed=tape,clock=clock)
            engine.step()
            advisor.quantum_profile="committee_async_qpu"
            worker=UniverseStrategy(engine,clock=clock)
            orders=engine.market_orders

            def quote(key):
                venue,symbol=key.split(":")
                b=Book(D("99.999"),D("100.001"),D(100),D(100),clock(),clock(),clock())
                return {"market_key":key,"market_id":symbol,"base":"X","quote":"CHF",
                        "venue":venue,"source":"test","native_depth":b.record()},b

            def committee(key,side):
                return dict(asset=key,side=side,veto=False,factor=1,decision_at=clock(),expires_at=clock()+60,
                            signal_cycle="1",applied=1,profile=advisor.quantum_profile,quantum_status="sin_dictamen_qpu")

            keys=("gate:XCHF","mexc:XCHF")
            with patch.object(orders,"quote_book",side_effect=quote):
                previews=[orders.preview(k,"buy","0.7")["quote_id"] for k in keys]
                def fill(i):
                    try:
                        return orders.execute(keys[i],"buy","0.7",f"pilot-order-{i}",previews[i],
                                              committee_receipt=committee(keys[i],"buy"))
                    except Denied as exc:
                        return exc.reason
                with ThreadPoolExecutor(2) as pool:
                    reports=list(pool.map(fill,range(2)))
                completed=[r for r in reports if isinstance(r,dict)]
                self.assertEqual(len(completed),1)
                self.assertTrue(any("límite piloto" in r for r in reports if isinstance(r,str)))
                live=completed[0]
                sizing=live["committee"]["calibration_sizing"]
                self.assertEqual(sizing["commit_max_asset_pct"],1)
                self.assertEqual(sizing["commit_exposure_chf"],70)
                self.assertGreaterEqual(.01*sizing["commit_projected_equity_chf"],sizing["commit_exposure_chf"])
                key=live["market_key"]
                token=orders.preview(key,"buy","0.1")["quote_id"]
                with closing(sqlite3.connect(worker.path)) as db,db:
                    db.execute("INSERT INTO entry_blocks VALUES(?,?,?)",(1,clock(),json.dumps(
                        {"buys_allowed":False,"graduated":False,"cost_evidence":COST_EVIDENCE})))
                with self.assertRaisesRegex(Denied,"protección"):
                    orders.execute(key,"buy","0.1","pilot-late-policy",token,committee_receipt=committee(key,"buy"))
                sell=orders.preview(key,"sell","0.7")["quote_id"]
                self.assertEqual(orders.execute(key,"sell","0.7","pilot-sell-allow",sell,
                                                committee_receipt=committee(key,"sell"))["side"],"sell")
                manual=orders.preview(key,"buy","1.1")["quote_id"]
                self.assertEqual(orders.execute(key,"buy","1.1","pilot-user-choice",manual)["origin"],"manual")
            engine._verify()
