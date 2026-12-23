from decimal import Decimal as D
from unittest.mock import patch
from paper_trading.native_signal_scan import bearish_profit_bars
from paper_trading.native_signal_pipeline import run_native_signal
from paper_trading.native_l2_depth88 import L2,Level
from test_native_signal_pipeline88 import Pipeline,Registry
from test_native_executable_targets101 import SoftCommittee,VetoCommittee

def test_bearish_profit_confirmation_never_uses_future_or_stale_bars():
    t=30000
    bars=[(t-300*(5-i),10.-i*.1,t-300*(5-i)) for i in range(6)]
    assert bearish_profit_bars(bars,t+5)
    assert not bearish_profit_bars(bars,t+330)
    assert not bearish_profit_bars(bars,t-1)
    assert not bearish_profit_bars(bars[:-1]+[(t,11.,t)],t+5)
    assert not bearish_profit_bars(bars[:-1]+[(t,9.,t+20)],t+5)

class ProfitProtectionPipeline(Pipeline):
    def test_profit_protection_requires_current_downtrend_profit_and_committee(self):
        opened=self.run_pipeline(lambda **k:dict(target_fraction=.12,forecast_used=.12,method="fixture",input_digest="c"*64),execute=True)
        assert opened["status"]=="native_rehearsal_fill",opened
        qty=D(opened["receipt"]["fill"]["quantity"])
        self.now+=301
        row,bars,_=self.inputs()
        row["min_quantity"]=str(qty)
        end=int(self.now//300)*300
        falling=[(end-300*(59-i),7.2-.018*i,end-300*(59-i)) for i in range(60)]
        rising=[(end-300*(59-i),3.8+.018*i,end-300*(59-i)) for i in range(60)]
        def depth(p):
            return L2("kraken","kraken:XUSD","X","USD",self.now,
                (Level(D(p),D(100),self.now-1),),(Level(D(p)+D(".01"),D(100),self.now-1),))
        def forecast(**k):
            return dict(target_fraction=k["position_fraction"],forecast_used=-.0001,method="fixture",input_digest="d"*64)
        def run(series,book,reg=Registry(),predict=forecast,execute=True):
            return run_native_signal(self.a,row,series,book,registry=reg,signal_cycle=2,news_fresh=True,
                marks={},traded=[1]*5,forecast=predict,execute=execute)
        # Activate only the feature flag on this already isolated fixture;
        # the executor, grant reader and DB remain rehearsal-only.
        with patch.object(self.a,"operational",True):
            assert run(rising,depth("5.80"))["status"]=="native_hold"
            assert run(falling,depth("4.50"))["reason"]=="profit_protection_no_verified_net_profit_or_depth"
            assert run(falling,depth("5.80"),VetoCommittee())["status"]=="native_committee_veto"
            assert run(falling,depth("5.80"),predict=lambda **k:dict(target_fraction=k["position_fraction"],forecast_used=.0001))["status"]=="native_hold"
            preview=run(falling,depth("5.80"),SoftCommittee(),execute=False)
            assert preview["status"]=="native_screened_rehearsal",preview
            assert preview["screen"]["exit_trigger"]=="net_profit_on_bearish_hold"
            closed=run(falling,depth("5.80"),SoftCommittee())
        assert closed["status"]=="native_rehearsal_fill",closed
        assert closed["receipt"]["fill"]["side"]=="sell"
        assert D(closed["receipt"]["fill"]["quantity"])==qty
        assert self.e.verify()["positions"]==0 and self.e.verify()["fills"]==2
