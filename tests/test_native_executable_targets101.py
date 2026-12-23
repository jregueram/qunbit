from decimal import Decimal as D
from contextlib import closing
import sqlite3
import pytest
from test_native_lot98 import books,db_fixture,POLICY,RULES,NOW,SCALE
from paper_trading.native_signal_scan import NativeScanTerms,full_exit_screen
from paper_trading.v2_opportunities import scan
from paper_trading.native_signal_pipeline import run_native_signal
from test_native_signal_pipeline88 import Pipeline,Registry
from paper_trading.native_l2_depth88 import L2,Level

def test_full_exit_preserves_whole_executable_lot():
    with closing(db_fixture()) as db:
        q,b=books(100)
        t=NativeScanTerms(db,q,b,cash=D(80),equity=D(100),held=3*SCALE,policy=POLICY,rules=RULES,now=NOW,side="sell",stress_fraction=D(".002"))
        assert t.plan(.14)[0].reason is not None
        r=full_exit_screen(t,-.012354599271025387)
        assert r["selected"]["quantity"]=="3"
        assert r["selected"]["execution_basis"]=="native_model_full_exit"
        assert full_exit_screen(t,-.00001)["rejected"]["exit_cost"]==1
        assert full_exit_screen(t,.01)["rejected"]["signal"]==1

def test_entry_forecast_economics_no_duplicate_historical_cost_threshold():
    with closing(db_fixture()) as db:
        q,b=books(100)
        t=NativeScanTerms(db,q,b,cash=D(80),equity=D(100),held=0,policy=POLICY,rules=RULES,now=NOW,side="buy",stress_fraction=D(".002"))
        # Rising closed bars with modest cumulative momentum, not large
        # enough to exceed the old duplicate round-trip cost threshold.
        h=[4.994+i*.00012 for i in range(32)]
        args=dict(now=NOW,signal="buy",cash_chf=None,equity_chf=None,held_units=0,can_buy=True,
            committee_factor=1.,cost_guard=True,confirm_signal_cost=True,autonomous=True,
            allocation_fraction=.15,native_terms=t)
        old=scan(q.market,h,q.book,**args)
        assert old["selected"] is None
        new=scan(q.market,h,q.book,**args,native_forecast_mean=.03)
        assert new["selected"]["economic_edge_source"]=="native_forward_mean"
        assert scan(q.market,h,q.book,**args,native_forecast_mean=.0001)["selected"] is None
        assert scan(q.market,h,q.book,**args,native_forecast_mean=-.03)["selected"] is None

class SoftCommittee(Registry):
    def committee_for_external(self,*a,**kw):
        return dict(veto=False,factor=.9,contributors=[])

class VetoCommittee(Registry):
    def committee_for_external(self,*a,**kw):
        return dict(veto=True,factor=0,contributors=[])

class FullExitPipeline(Pipeline):
    def test_explicit_flat_target_closes_with_soft_vote_without_dust(self):
        opened=self.run_pipeline(lambda **k:dict(target_fraction=.12,forecast_used=.12,method="fixture",input_digest="c"*64),execute=True)
        assert opened["status"]=="native_rehearsal_fill",opened
        qty=D(opened["receipt"]["fill"]["quantity"])
        assert qty>=2
        self.now+=301
        d=L2("kraken","kraken:XUSD","X","USD",self.now,
             (Level(D("5.80"),D(100),self.now-1),),(Level(D("5.81"),D(100),self.now-1),))
        row,bars,_=self.inputs()
        row["min_quantity"]=str(qty)
        end=int(self.now//300)*300
        bars=[(end-300*(59-i),7.2-.018*i,end-300*(59-i)) for i in range(60)]
        args=dict(signal_cycle=2,news_fresh=True,marks={},traded=[1]*5,
            forecast=lambda **k:dict(target_fraction=0.,forecast_used=-.12,method="fixture",input_digest="d"*64),execute=True)
        args["exit_only"]=getattr(self,"exit_only",False)
        veto=run_native_signal(self.a,row,bars,d,registry=VetoCommittee(),**args)
        assert veto["status"]=="native_committee_veto"
        assert veto["reason"]=="committee_role_veto" and veto["side"]=="sell"
        closed=run_native_signal(self.a,row,bars,d,registry=SoftCommittee(),**args)
        assert closed["status"]=="native_rehearsal_fill",closed
        assert closed["receipt"]["fill"]["side"]=="sell"
        assert D(closed["receipt"]["fill"]["quantity"])==qty
        assert closed["screen"]["allocation_trace"]["committee_factor"]==.9
        assert closed["screen"]["allocation_trace"]["explicit_full_exit"]
        assert self.e.verify()["positions"]==0 and self.e.verify()["fills"]==2


def test_profit_exit_uses_net_after_fee_not_gross():
    with closing(db_fixture()) as db:
        q,b=books(100)
        t=NativeScanTerms(db,q,b,cash=D(80),equity=D(100),held=3*SCALE,policy=POLICY,rules=RULES,now=NOW,side="sell",stress_fraction=D(".002"))
        positive=full_exit_screen(t,-.00001,profit_context=lambda net:(net-D(".01"),net))
        assert positive["selected"]["exit_trigger"]=="net_profit_on_flat_signal"
        assert full_exit_screen(t,-.00001,profit_context=lambda net:(net,net))["selected"] is None
        assert full_exit_screen(t,.01,profit_context=lambda net:(net-D(".01"),net))["selected"] is None

class ProfitProofPipeline(Pipeline):
    def test_profit_proof_recomputed_by_authority(self):
        from paper_trading.native_campaign_risk import remaining_basis_usd
        from paper_trading.native_signal_pipeline import policy_for
        from paper_trading.native_currency import NativeInputError,NativeQuote
        opened=self.run_pipeline(lambda **k:dict(target_fraction=.12,forecast_used=.12,method="fixture",input_digest="c"*64),execute=True)
        assert opened["status"]=="native_rehearsal_fill",opened
        qty=D(opened["receipt"]["fill"]["quantity"])
        self.now+=301
        d=L2("kraken","kraken:XUSD","X","USD",self.now,
             (Level(D("5.80"),D(100),self.now-1),),(Level(D("5.81"),D(100),self.now-1),))
        row,bars,_=self.inputs()
        q=NativeQuote(d.venue,d.market,d.base,d.currency,d.top(self.now))
        rules=dict(lot_step="1",min_quantity=str(qty),min_notional="1")
        with self.e.transaction(write=False) as db:
            ep,plan=self.e.epoch(db)
            policy=policy_for(plan,row,None,self.now)
            t=NativeScanTerms(db,q,d,cash=D(80),equity=D(100),held=int(qty*SCALE),policy=policy,rules=rules,
                now=self.now,side="sell",stress_fraction=policy.fraction)
            basis=remaining_basis_usd(db,plan,q.venue,q.market,int(qty*SCALE))
            result=full_exit_screen(t,-.00001,profit_context=lambda net:(basis,net))
        assert result["selected"]["exit_trigger"]=="net_profit_on_flat_signal"
        ticket=self.e.quote(q,"sell",qty,policy,depth=d,**rules)
        signal=self.mean_signal(ticket,"-0.00001")
        signal["forecast"].update(selected=result["selected"],roundtrip_cost_fraction=str(D(str(result["selected"]["roundtrip_cost_pct"]))/100),
            initial_model_target=0.,allocation_trace={"explicit_full_exit":True,"model_target":0.,"effective_target":0.,"committee_factor":.9})
        import copy
        bad=copy.deepcopy(signal);bad["forecast"]["selected"]["profit_evidence"]["basis_usd"]="0.01"
        with pytest.raises(NativeInputError,match="native_full_exit_profit_evidence"):
            self.a.authorize("profit-exit-test-01",ticket["ticket_id"],bad)
        decision=self.a.authorize("profit-exit-test-01",ticket["ticket_id"],signal)
        assert decision["grant"] is not None,decision
        fill=self.e.execute("profit-exit-test-01",ticket["ticket_id"],q,policy,depth=d,**rules)
        assert fill["fill"]["side"]=="sell" and self.e.verify()["positions"]==0


def test_rotation_preserves_held_and_due_windows_and_reaches_each_venue(tmp_path):
    from types import SimpleNamespace
    from contextlib import contextmanager
    from unittest.mock import patch
    from paper_trading.universe_strategy import UniverseStrategy
    rows=[]
    for venue,ccy in (("kraken","USD"),("gate","USDT"),("mexc","USDT")):
        for i in range(3):
            rows.append(dict(venue=venue,quote=ccy,market_key=f"{venue}:X{i}",manual_available=True))
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""CREATE TABLE native_positions(market,units);
        CREATE TABLE native_cash(venue,currency,amount);
        INSERT INTO native_positions VALUES('kraken:X0',100);
        INSERT INTO native_cash VALUES('kraken','USD','30'),('gate','USDT','30'),('mexc','USDT','30');""")
        @contextmanager
        def tx(*,write=False):
            assert not write;yield db
        a=SimpleNamespace(executor=SimpleNamespace(transaction=tx,epoch=lambda db:("epoch",{})),
                          epoch_sha="epoch",operational=True,directory=tmp_path)
        cat=SimpleNamespace(shortlist=lambda now,limit,funded:[r for r in rows if (r["venue"],r["quote"]) in funded][:limit],
            research_rotation=lambda *a,**kw:[],lookup=lambda key,now:next((r for r in rows if r["market_key"]==key),None))
        s=object.__new__(UniverseStrategy);s.engine=SimpleNamespace(universe=cat)
        s.native_focus=();s.native_focus_until=NOW+100;s.native_retry={};s.native_cooldown={};s.native_last_evaluated={"gate:X0":NOW-1}
        with patch("paper_trading.forward_capture.due_native_symbols",return_value=["kraken:X1"]):
            selected=s.native_rows(a,NOW,limit=5)
        assert list(selected)[:2]==["kraken:X0","kraken:X1"]
        assert {r["venue"] for r in selected.values()}=={"kraken","gate","mexc"}
        assert "gate:X1" in selected and "gate:X0" not in selected
        for row in rows:row["min_quote"]="3"
        db.execute("UPDATE native_cash SET amount='0.5' WHERE venue!='kraken'")
        with patch("paper_trading.forward_capture.due_native_symbols",return_value=["gate:X2"]):
            selected=s.native_rows(a,NOW,limit=4)
        assert list(selected)[:2]==["kraken:X0","gate:X2"]
        assert all(r["venue"]=="kraken" for r in list(selected.values())[2:])
        db.execute("UPDATE native_cash SET amount='0.005' WHERE venue!='kraken'")
        a.executor.epoch=lambda db:("epoch",{"fee_minima":{"USDT":"0.05"}})
        db.execute("INSERT INTO native_positions VALUES('gate:X0',100)")
        with patch("paper_trading.forward_capture.due_native_symbols",return_value=["gate:X2"]):
            selected=s.native_rows(a,NOW,limit=8)
        assert set(selected)=={"kraken:X0","kraken:X1","kraken:X2","gate:X0","gate:X2"}

class PartialValuationExit(FullExitPipeline):
    exit_only=True
