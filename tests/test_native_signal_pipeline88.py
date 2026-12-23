import unittest
from decimal import Decimal as D
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_signal_pipeline import run_native_signal
from test_native_epoch_authorization88 import Producer

class Registry:
    def committee_for_external(self,*args,**kwargs):return dict(veto=False,factor=1,contributors=[])

class Pipeline(Producer):
    def inputs(self):
        depth=L2("kraken","kraken:XUSD","X","USD",self.now,
            (Level(D("4.99"),D(1),self.now-1),Level(D("4.98"),D(100),self.now-1)),
            (Level(D("5"),D(1),self.now-1),Level(D("5.005"),D(100),self.now-1)))
        row=dict(venue="kraken",market_key="kraken:XUSD",base="X",quote="USD",manual_available=True,
                 catalog_observed_at=self.now-1,quantity_step="1",min_quantity="1",min_quote="1")
        end=int(self.now//300)*300
        bars=[(end-300*(59-i),3.8+.018*i,end-300*(59-i)) for i in range(60)]
        return row,bars,depth
    def run_pipeline(self,forecast,**overrides):
        row,bars,d=self.inputs()
        args=dict(registry=Registry(),signal_cycle=1,news_fresh=True,marks={},traded=[1]*5,forecast=forecast)
        args.update(overrides)
        return run_native_signal(self.a,row,bars,d,**args)
    def test_no_forecast_abstains(self):
        self.assertEqual(self.run_pipeline(lambda **k:dict(target_fraction=None))["status"],"native_forecast_wait")
    def test_news_veto_before_quote(self):
        r=self.run_pipeline(lambda **k:dict(target_fraction=.10,forecast_used=.1),news_fresh=False,execute=True)
        self.assertEqual(r["status"],"native_news_veto")
    def mean_signal(self,t,mean):
        s=self.signal(t)
        f=t["intent"]["fill"]
        s.update(economic_basis="forecast_mean_v1",forecast=dict(market=f["market"],currency=f["currency"],side=f["side"],
             mean=mean,roundtrip_cost_fraction="0.03",selected=dict(currency=f["currency"],side=f["side"],
             quantity=f["quantity"],fee=f["fee"],gross=f["gross"],roundtrip_cost_pct=3),bar_sha256="b"*64,
             model_method="fixture",model_input_digest="c"*64,source_roles=[],signal_cycle="1"))
        return s
    def test_guard_does_not_invent_probabilities(self):
        t=self.quote();s=self.mean_signal(t,"0.10")
        for key in ("probability","gain","loss","entry_cost","exit_cost"):s.pop(key)
        r=self.a.authorize("request01",t["ticket_id"],s)
        self.assertIsNotNone(r["grant"])
        self.assertNotIn("probability",r["decision"]["evidence"]["native_forecast"])
        self.assertGreater(D(r["grant"]["expected_net"]),0)
    def test_negative_forecast_refused(self):
        t=self.quote()
        r=self.a.authorize("request01",t["ticket_id"],self.mean_signal(t,"-0.05"))
        self.assertIsNone(r["grant"])
    def test_pipeline_real_scan_and_authority(self):
        r=self.run_pipeline(lambda **k:dict(target_fraction=.12,forecast_used=.12,method="fixture",
                            input_digest="c"*64),execute=True)
        self.assertEqual(r["status"],"native_rehearsal_fill",r)
        self.assertEqual(r["receipt"]["fill"]["currency"],"USD")
        self.assertEqual(self.e.verify()["fills"],1)
