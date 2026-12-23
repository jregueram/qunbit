import threading
from types import SimpleNamespace
from unittest.mock import Mock
from paper_trading.universe_strategy import UniverseStrategy
from paper_trading.native_currency import NativeInputError
from test_native_epoch_authorization88 import Producer
class Cycle(Producer):
    def test_native_cycle(self):
        s=object.__new__(UniverseStrategy);s.stop=threading.Event()
        r=dict(venue="kraken",market_key="kraken:XUSD",quote="USD",manual_available=True)
        other=dict(venue="mexc",market_key="mexc:XUSDT",quote="USDT",manual_available=True)
        cat=SimpleNamespace(shortlist=lambda *a,**kw:[r,r,other],lookup=lambda *a:None)
        s.engine=SimpleNamespace(directory=self.a.directory,universe=cat)
        s.native_rehearsal_step=Mock(return_value={"status":"native_hold"})
        def run():return s.native_rehearsal_cycle(self.a,signal_cycle=1,news_fresh=True)
        self.assertEqual([x["market"] for x in run()["results"]],["kraken:XUSD"])
        s.native_rehearsal_step.assert_called_once()
        def invalid_snapshot(*args, **kwargs):
            raise ValueError("private provider details")
        s.native_rehearsal_step.side_effect = invalid_snapshot
        failure = run()["results"][0]
        self.assertEqual(failure["error_function"], "invalid_snapshot")
        self.assertGreater(failure["error_line"], 0)
        self.assertNotIn("private provider details", str(failure))
        s.native_rehearsal_step.side_effect=NativeInputError("native_catalog_stale")
        self.assertEqual(run()["results"][0]["reason"],"native_catalog_stale")
        s.native_rehearsal_step.side_effect=NativeInputError("native_receipt_mismatch")
        with self.assertRaisesRegex(NativeInputError,"native_receipt_mismatch"):run()
        s.engine.directory=self.a.directory.parent
        with self.assertRaisesRegex(NativeInputError,"native_isolated_engine_required"):run()
