from test_iex123 import case, pipeline, policy_for, run_native_signal
from paper_trading import native_fx124 as fx
from paper_trading.native_currency import NativeInputError
from backend.equity_routes124 import matched
import pytest


@pytest.mark.parametrize("venue",["ibkr_demo","dukascopy"])
def test_shared_fx_and_net_exit(case,monkeypatch,venue):
    monkeypatch.setattr(fx,"_books",{})
    monkeypatch.setattr(fx,"_bars",{})
    case.now=int(case.now//300)*300+21920
    symbol="EURUSD"
    key=venue+":"+symbol
    for t,p,_ in case.inputs()[1]:
        fx.add_bar(venue,symbol,t,p/4.87,case.now-1)
    def trade(bid,ask):
        now=case.now
        assert fx.publish(venue,symbol,now-1,bid,ask,100,100,now)
        assert not fx.publish(venue,symbol,now-2,bid,ask,50,50,now)
        row=fx.eligible(case.a,now)[key]
        book=fx.top(row,lambda:now)
        bars=fx.history(venue,symbol,now)
        assert len(bars)==60
        rules=dict(lot_step="1",min_quantity="1",min_notional="1")
        return run_native_signal(case.a,row,bars,book,registry=pipeline.Registry(),signal_cycle=str(now),
            news_fresh=True,marks={},traded=[1]*5,execute=True,
            forecast=lambda **kw:dict(target_fraction=.12,forecast_used=.14,method="ridge_cpu",input_digest="a"*64),
            depth_marks={(venue,key):(book,policy_for(case.plan,row,None,now,operational=True),rules)})
    r=trade(".999","1")
    assert r["status"]=="native_rehearsal_fill",r
    assert r["receipt"]["paper_cash_key"]==["kraken","USD"]
    assert case.e.verify()["positions"]==1
    case.now+=31
    assert key not in fx.eligible(case.a,case.now)
    r=trade("3","3.001")
    assert r["status"]=="native_rehearsal_fill",r
    assert r["decision"]["evidence"]["position_protection"]["trigger"]=="intraday_net_target"
    assert case.e.verify()["positions"]==0 and case.e.verify()["fills"]==2

def test_catalog_requires_usd_stock_and_isin():
    apple=dict(type="STOCK",ticker="AAPL_US_EQ",currencyCode="USD",isin="US0378331005")
    assert matched([apple])=={"AAPL":apple["isin"]}
    assert not matched([dict(apple,isin="X"),dict(apple,type="CFD"),dict(apple,currencyCode="EUR")])


def test_stale_and_wrong_book():
    assert not fx.publish("ibkr_demo","EURUSD",100,"1","2",30,30,110)
    assert fx.lot("saxo_sim","XAGUSD")==10
    with pytest.raises(NativeInputError):fx.identity("dukascopy","ibkr_demo:EURUSD","EUR")
    with pytest.raises(NativeInputError):fx.lot("ibkr_demo","XAUEUR")

def test_ack_skew_never_allows_future_book(monkeypatch):
    from paper_trading import kraken_snapshot97 as ws
    waits=[]
    monkeypatch.setattr(ws.time,"sleep",waits.append)
    ws.validate_ack(10.03,10,iter([10,10.031]).__next__)
    assert waits==pytest.approx([.03])
    with pytest.raises(NativeInputError,match="future_timestamp"):
        ws.validate_ack(10.03,10,lambda:10)
    with pytest.raises(NativeInputError,match="future_timestamp"):
        ws.validate_ack(11,10,lambda:11)


def test_treasury_cost_depth_replay_and_cash(case):
    from decimal import Decimal as D
    from paper_trading import native_eur124 as eur
    from paper_trading.v2_market import Book
    now=case.now+1
    book=Book(*map(D,["1.07455","1.07456","800","600"]),now-1,now-1,now)
    plan=dict(fee_minima={"USD":"0.05"},at=case.now)
    r=eur.calculate("epoch",plan,book,now,13)
    cash={eur.USD:D(800)}
    depth={}
    eur.replay(r,"epoch",plan,cash,depth)
    assert cash[eur.USD]==400 and D(r["eur"])==D("371.31523577")
    assert D(r["fee_usd"])==D(".80") and len(depth)==1
    with pytest.raises(NativeInputError):eur.replay(dict(r,eur="900"),"epoch",plan,cash,depth)
    with pytest.raises(NativeInputError):eur.calculate("epoch",plan,book,now+31,13)
    short=Book(*map(D,["1.07455","1.07456","800","20"]),now-1,now-1,now)
    with pytest.raises(NativeInputError):eur.calculate("epoch",plan,short,now,13)

def test_session_clock_and_quote_times(tmp_path,monkeypatch):
    from test_alpaca_paper99 import provider,fake_headers,NOW,stamp,a
    fake_headers(monkeypatch)
    read,_=provider()
    def skew(url,h):
        obj,t=read(url,h)
        if url.endswith("/clock"):obj["timestamp"]=stamp(t+.03)
        return obj,t
    monkeypatch.setattr(a.time,"sleep",lambda s:None)
    assert a.probe(tmp_path,read=skew,clock=lambda:NOW)["state"]=="provider_unavailable"
    assert a.probe(tmp_path,read=skew,clock=lambda:NOW+.04)["state"]=="paper_data_ready"
    early,_=provider(quote_age=-.02)
    assert not a.probe(tmp_path,read=early,clock=lambda:NOW+.04)["fresh_symbols"]


def test_only_paper_routes():
    from paper_trading.order_contract import paper_route,supported
    for v in fx.SOURCES:
        assert paper_route(v) and not paper_route(v,mode="live")
        assert not supported(v,"spot","market","IOC")


def test_saxo_needs_exact_firm_size(monkeypatch):
    from backend import broker_feeds124 as b, global_quotes114 as g
    monkeypatch.setattr(fx,"_books",{})
    monkeypatch.setattr(g,"quality",lambda row,t:"book_only")
    monkeypatch.setattr(g,"_dated",lambda t:t)
    q=dict(PriceSourceType="Indicative",Amount=1000,ErrorCode="None",Bid=1,Ask=1.001,BidSize=2000,AskSize=2000)
    row=dict(Uic=21,AssetType="FxSpot",Quote=q,LastUpdated=99)
    assert not b.saxo_publish("EURUSD",row,100)
    q.update(PriceSourceType="Firm",Amount=100)
    assert not b.saxo_publish("EURUSD",row,100)
    q["Amount"]=1000
    assert b.saxo_publish("EURUSD",row,100)
    assert fx._books["saxo_sim","EURUSD"].asks[0].quantity==1000

def test_followup_iex_lot_and_source(monkeypatch):
    from decimal import Decimal as D
    from learning import discard_followup as study
    from paper_trading import native_iex as iex
    from paper_trading.native_l2_depth88 import L2,Level
    key="alpaca_iex:AAPL"
    row=dict(venue="alpaca_iex",market_key=key,market_id="AAPL",base="AAPL",
             quote="USD",quantity_step="1",min_quantity="1",min_quote="1")
    def depth(t,p):
        return L2("alpaca_iex",key,"AAPL","USD",t,
                  (Level(D(p),D(10),t),),(Level(D(p)+D(".01"),D(10),t),),valid_until=t+10)
    start=study.entry(row,depth(1000,100),{},1000)
    assert start["quantity"]=="1" and start["size_basis"]=="minimum_lot_hypothetical"
    owner=object()
    monkeypatch.setattr(iex,"eligible",lambda a,t:{key:row} if a is owner else {})
    assert study.reference(None,owner,key,1301)==row
    assert study.reference(None,None,key,1301) is None
    monkeypatch.setattr(study,"fetch_l2",lambda r:depth(1301,102))
    monkeypatch.setattr(study.time,"time",lambda:1302)
    state,outcome=study.measure(row,start,1300)
    assert state=="measured" and 0<D(outcome["net_profit"])<2


def test_followup_fx_keeps_venue(monkeypatch):
    from learning import discard_followup as study
    k="dukascopy:EURUSD"
    monkeypatch.setattr(fx,"eligible",lambda a,t:{k:dict(market_key=k)})
    assert study.reference(None,None,k,1301)["market_key"]==k
    assert study.reference(None,None,"ibkr_demo:EURUSD",1301) is None
