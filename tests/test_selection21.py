"""Frozen P21 scenarios. Closed bars are synthetic and no databases are opened."""
from decimal import Decimal as D, ROUND_DOWN
from copy import deepcopy

import pytest

from learning import paired15, selection21 as s


BAR=1797890400
CUT=BAR+150
STEP="0.001"


def quote(now, bid="10", ask="10.01", size="100"):
    return dict(bid=bid, ask=ask, bid_size=size, ask_size=size,
                bid_at=now-1, ask_at=now-1, received_at=now-.5)


def entry(kind="continuation", base="ALGO", cur="USD"):
    prices=[10/1.007**(39-i) for i in range(40)]
    if kind=="rebound":
        prices=[10.75+.05*(i%2) for i in range(38)]+[9.8,10.]
    if kind=="flat":
        prices=[10.]*40
    e=dict(market="kraken:"+base+cur, base=base, currency=cur, version=paired15.VERSION,
           at=CUT-4, frozen_at=CUT-2, bar=BAR, quote=quote(CUT-5),
           closed_bars=[[BAR-300*(39-i),p,BAR-300*(39-i)+1] for i,p in enumerate(prices)],
           step=STEP, min_quantity="0.01", min_notional="2", minimum_fee="0.05",
           fee_fraction="0.002", slippage="0.0005", signal_cycle="2100",physical=[])
    ask=D("10.01")*D("1.0005")
    qty=((D("9.95")/D("1.002")/ask/D(STEP)).to_integral_value(rounding=ROUND_DOWN))*D(STEP)
    spent=ask*qty+D(".05")
    e.update(quantity=str(qty),spent=str(spent),**paired15.decisions(e,qty,spent,[]))
    return e


def choice(arm="continuation", cur="USD"):
    e=entry(arm,cur=cur)
    parent=paired15.pack(e)[1]
    return s.select([(e,parent)],CUT)["picks"][arm]


def books(pick,t,bid="10",ask="10.01",size="100"):
    e=pick["entry"]
    record=dict(base=e["base"],currency=e["currency"],quote=quote(t,bid,ask,size),
                rules={k:e[k] for k in ("step","min_quantity","min_notional")})
    return {e["market"]:record,s.FX:dict(base="USDT",currency="USD",quote=quote(t,"0.999","1.000","1000"))}


def test_continuation_rebound_and_flat():
    assert set(s.candidates(entry(),CUT))=={"classic","continuation"}
    assert set(s.candidates(entry("rebound"),CUT))=={"rebound"}
    assert s.candidates(entry("flat"),CUT)=={}
    a,b=entry(base="ALGO"),entry(base="BCH")
    items=[(b,paired15.pack(b)[1]),(a,paired15.pack(a)[1])]
    for rows in (items,items[::-1]):
        selection=s.select(rows,CUT)
        assert selection["valid"]==2
        assert selection["picks"]["continuation"]["entry"]["base"]=="ALGO"
        assert selection["picks"]["classic"]["entry"]["base"]=="ALGO"


@pytest.mark.parametrize("fault",["future","missing","gap","nonfinite","guard","version","asset","currency","quote","venue"])
def test_ineligible_series_fail_closed(fault):
    e=entry()
    if fault=="future":e["closed_bars"][-1][2]=e["at"]+1
    if fault=="missing":e["closed_bars"].pop()
    if fault=="gap":e["closed_bars"][2][0]-=1
    if fault=="nonfinite":e["closed_bars"][1][1]=float("nan")
    if fault=="guard":e["initial_guard"]=False
    if fault=="version":e["version"]="other"
    if fault=="asset":e["base"]="USD"
    if fault=="currency":e["currency"]="EUR"
    if fault=="quote":e["quote"]["ask_at"]=CUT-61
    if fault=="venue":e["market"]="other:ALGOUSD"
    assert s.select([(e,"x")],CUT)==dict(valid=0,excluded=1,picks={})


def test_spread_and_three_lots_only_affect_new_rules():
    e=entry()
    e["quote"].update(ask="10.021")
    assert set(s.candidates(e,CUT))=={"classic"}
    e["quote"].update(ask="10.020",bid_size=str(3*D(e["quantity"])))
    assert "continuation" in s.candidates(e,CUT)
    e["quote"]["bid_size"]=str(3*D(e["quantity"])-D(STEP))
    assert set(s.candidates(e,CUT))=={"classic"}


@pytest.mark.parametrize("arm",["continuation","rebound"])
@pytest.mark.parametrize("cur",["USD","USDT"])
def test_single_budget_post_trigger_and_conservation(arm,cur):
    w=s.wallet()
    key="normal/"+arm
    p=choice(arm,cur)
    t=CUT+3
    b=books(p,t)
    buy=s.evaluate(w,key,p,b,CUT,t)
    assert buy["action"]=="buy"
    assert D(buy["value"])<=min(D("15"),D(".15")*D(s.INITIAL))
    assert D(buy["value"])+D(w["cash"])==D(s.INITIAL)
    assert buy["signal"]==paired15.pack([s.VERSION,key,CUT,p["parent"]])[1]
    assert s.evaluate(w,key,p,books(p,t+60),t,t+60)["action"]=="hold"
    t+=120
    high=books(p,t,"10.7","10.8")
    trigger=s.evaluate(w,key,None,high,t-50,t)
    assert (trigger["action"],trigger["reason"])==("trigger","target")
    locked=deepcopy(w["position"])
    assert s.evaluate(w,key,p,high,t,t+2)["action"]=="wait"
    assert w["position"]==locked and w["nav"] is None
    later=books(p,t+5,"10.5","10.8")
    result=s.evaluate(w,key,p,later,t,t+5)
    assert result["action"]=="sell" and result["parent"]==buy["signal"]
    assert D(result["value"])<D(trigger["mark"])
    assert D(w["cash"])==D(w["nav"])==D(s.INITIAL)+D(result["net"])
    assert D(w["realized"])==D(result["net"])>0
    assert w["closed"]==w["wins"]==1 and w["position"] is None


@pytest.mark.parametrize("fault",["expired","future","stale","old","depth","liquidity","spread","depleted",
                                  "identity","step","missing_fx","fx_depth","fx_spread","fx_time"])
def test_invalid_entry_never_allocates(fault):
    w=s.wallet()
    p=choice(cur="USDT")
    t=CUT+(60 if fault=="expired" else 4)
    b=books(p,t)
    r=b[p["entry"]["market"]]
    q=r["quote"]
    fx=b[s.FX]["quote"]
    if fault=="future":q["received_at"]=t+1
    if fault=="stale":q["bid_at"]=t-31
    if fault=="old":q["ask_at"]=CUT
    if fault=="depth":q["bid_size"]="0.01"
    if fault=="liquidity":q["ask_size"]="2"
    if fault=="spread":q["ask"]="10.021"
    if fault=="depleted":q.update(ask="10.51",bid="10.50")
    if fault=="identity":r["base"]="LTC"
    if fault=="step":r["rules"]["step"]="1"
    if fault=="missing_fx":del b[s.FX]
    if fault=="fx_depth":fx["ask_size"]="0.1"
    if fault=="fx_spread":fx["ask"]="1.01"
    if fault=="fx_time":fx["bid_at"]=CUT
    result=s.evaluate(w,"normal/continuation",p,b,CUT,t)
    assert result["action"]=="wait" and w["cash"]==s.INITIAL and w["position"] is None
    assert w["missed"]==1


def test_trigger_time_inventory_and_pause_do_not_block_sell():
    p=choice()
    key="normal/continuation"
    t=CUT+5
    for reason,delay,bid,ask in [("protection",60,"8","8.1"),("time",900,"10","10.01")]:
        w=s.wallet()
        assert s.evaluate(w,key,p,books(p,t),CUT,t)["action"]=="buy"
        at=t+delay
        result=s.evaluate(w,key,None,books(p,at,bid,ask),t,at)
        assert (result["action"],result["reason"])==("trigger",reason)
        assert w["paused"]==(reason=="protection")
        assert s.evaluate(w,key,None,{},at,at+3)["action"]=="wait"
        assert w["nav"] is None and w["position"]["exit"]==reason
        assert s.evaluate(w,key,None,books(p,at+7,bid,ask,"0.01"),at,at+7)["action"]=="wait"
        assert s.evaluate(w,key,None,books(p,at+9,bid,ask),at,at+9)["action"]=="sell"
        assert not w["position"] and w["closed"]==1 and D(w["realized"])<0
        if reason=="protection":
            assert w["paused"] and D(w["drawdown"])>=D(".02")
            assert s.evaluate(w,key,p,books(p,at+11),at+9,at+11)["reason"]=="flat"


def test_currency_rounding_stress_and_limit():
    p=choice(cur="USDT")
    t=CUT+5
    b=books(p,t)
    w=s.wallet()
    result=s.evaluate(w,"normal/continuation",p,b,CUT,t)
    assert result["action"]=="buy"
    a=s.evaluate(s.wallet(),"stress/continuation",p,b,CUT,t)
    assert a["action"]=="wait" and a["reason"]=="cost_or_limit"
    assert s.currency("buy",D("10"),b[s.FX]["quote"],1)==D("10.06")
    assert s.currency("sell",D("10"),b[s.FX]["quote"],1)==D("9.93")
    original=s.wallet()
    assert s.evaluate(original,"normal/cash",p,b,CUT,t)["action"]=="wait"
    assert original==s.wallet()
    large=s.wallet()
    large.update(cash="300",nav="300",peak="300")
    higher=s.evaluate(large,"normal/continuation",p,b,CUT,t)
    assert higher["action"]=="buy" and D(higher["value"])<=15


def test_corrupt_base_and_swap_of_fx_denied():
    malformed=entry()
    malformed["base"]=None
    assert s.select([(malformed,"bad")],CUT)["excluded"]==1
    p=choice(cur="USDT")
    t=CUT+5
    for field,symbol in [("base","USD"),("currency","EUR")]:
        b=books(p,t)
        b[s.FX][field]=symbol
        result=s.evaluate(s.wallet(),"normal/continuation",p,b,CUT,t)
        assert (result["action"],result["reason"])==("wait","fx_identity")


@pytest.mark.parametrize("offset,lag,ok",[(149,4,False),(150,4,True),(269,30,True),
                                         (269,31,False),(270,3,False),(150,60,False)])
def test_cut_and_bar_boundaries(offset,lag,ok):
    p=choice()
    t=BAR+offset+lag
    w=s.wallet()
    result=s.evaluate(w,"normal/continuation",p,books(p,t),BAR+offset,t)
    assert result["action"]==("buy" if ok else "wait")
    if not ok:
        assert result["reason"]=="expired" and w["position"] is None


def test_rebound_must_have_room_when_quote_is_read():
    p=choice("rebound")
    t=CUT+5
    b=books(p,t,"10.77","10.78")
    result=s.evaluate(s.wallet(),"normal/rebound",p,b,CUT,t)
    assert (result["action"],result["reason"])==("wait","depleted")


def test_entry_guard_survives_stress_in_usd_and_costs_increase():
    p=choice()
    t=CUT+5
    b=books(p,t)
    normal=s.evaluate(s.wallet(),"normal/continuation",p,b,CUT,t)
    stress=s.evaluate(s.wallet(),"stress/continuation",p,b,CUT,t)
    assert normal["action"]==stress["action"]=="buy"
    assert normal["qty"]==stress["qty"]
    assert D(normal["fee_quote"])*2==D(stress["fee_quote"])
    assert D(normal["value"])<D(stress["value"])
    assert normal["signal"]!=stress["signal"]


@pytest.mark.parametrize("last,qualifies",[(10.1,True),(10.10001,False),(9.9,True),(9.89999,False)])
def test_exact_one_percent_price_boundary(last,qualifies):
    e=entry()
    e["closed_bars"][-2][1]=10.
    e["closed_bars"][-1][1]=last
    e.update(paired15.decisions(e,D(e["quantity"]),D(e["spent"]),[]))
    assert e["votes"][0]
    assert ("continuation" in s.candidates(e,CUT)) is qualifies


