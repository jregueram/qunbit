from types import SimpleNamespace
import pytest
from paper_trading.early42 import watch, trajectory
from test_entry_search40 import context, choose, NOW, BAR, venue

def market(base="UP", place="mexc", currency="USDT", **kw):
    args=dict(batch_model=dict(unit="bps_per_second",changes=[.5,.6,.7,.4,.5,.4]))
    args.update(kw)
    return venue(base,place,currency,**args)

def setup(*peers):
    s,c,_,_,rows=context(status="native_hold")
    c.by_key={r["market_key"]:r for r in peers}
    c.lookup=lambda k,t:c.by_key.get(k)
    return s,c,rows

def test_cost_weighted_across_venues_and_preserve_budget():
    usd=market("COIN","kraken","USD",ask=1.0012,spread_bps=12)
    mex=market(catalog_fee_bps=20)
    s,c,rows=setup(usd,mex)
    new=choose(s,c,rows)
    assert len(new)==9 and list(new)[:-1]==list(rows)
    last=new[mex["market_key"]]
    info=last["search40"]
    assert info["kind"]=="persistent_move42" and not info["execution_authority"]
    assert last["research_only_screen"] and not mex.get("search40")
    assert info["small_cost_bps"]>info["large_cost_bps"] and "forecast" not in last
    assert choose(s,c,rows,extra=False)==rows

def test_route_after_veto_remains_first():
    s,c,_,peer,rows=context()
    c.by_key={"mexc:UPUSDT":market()}
    assert choose(s,c,rows)[peer["market_key"]]["search40"]["kind"]=="lower_cost_venue"

@pytest.mark.parametrize("changes",[
    [],[2]*5,[0,0,0,0,0,9],[.5,.4,.1,.1,.2,20],[1,1,1,1,1,-1],
    [1,1,-9,8,1,1],[1,1,1,1,0,0],[1]*25,[.2]*5+[float("nan")],
    [.3]*5+[True],["wrong"]*6,[-.4]*6])
def test_no_isolated_spike_negative_or_invalid(changes):
    assert trajectory(market(batch_model=dict(unit="bps_per_second",changes=changes))) is None

@pytest.mark.parametrize("bad",[
    dict(source_at=NOW-60),dict(source_at=NOW+1),dict(received_at=NOW+1),
    dict(expires_at=NOW),dict(bid=5),dict(bid=0),dict(spread_bps=0),
    dict(quote_volume_24h=1),dict(status="closed"),dict(comparison_s=91),
    dict(manual_available=False),dict(ask=float("inf")),dict(currency="EUR"),
    dict(batch_model={}),dict(batch_model=dict(changes=[1]*6,unit="per_minute"))])
def test_invalid_never_consumes_supplement(bad):
    m=market(**bad)
    s,c,rows=setup(m)
    assert choose(s,c,rows)==rows

def test_deadline_retry_cash_and_held_same_base():
    m=market()
    key=m["market_key"]
    s,c,rows=setup(m)
    assert choose(s,c,rows,skip=[key])==rows
    assert choose(s,c,rows,cash=True)==rows
    assert choose(s,c,rows,funded=set())==rows
    s.native_cooldown[key]=NOW+50
    assert choose(s,c,rows)==rows
    s.native_cooldown.clear()
    s.native_last_evaluated[key]=BAR
    assert choose(s,c,rows)==rows
    s.native_last_evaluated.clear()
    rows["kraken:X0USD"]["base"]="UP"
    assert choose(s,c,rows)==rows

def missed():
    return dict(reason="entry_forecast_below_net_cost",side="buy",status="native_no_feasible_order",
        forecast=dict(source_at=BAR-300),screen=dict(
        allocation_trace=dict(entry_cost40=dict(status="priced",currency="USDT",roundtrip_usd=".24",debit_usd="18")),
        entry_reference=dict(remaining_return="-.002")))

def test_one_revisit_needs_new_snapshot_and_does_not_copy_signal():
    old=market(batch_model=None)
    s,c,rows=setup(old)
    watch(s,old,missed(),BAR-60)
    assert choose(s,c,rows)==rows
    m=market(batch_model=None,source_at=BAR+5,received_at=BAR+6,ask=1.001)
    c.by_key[m["market_key"]]=m
    selected=choose(s,c,rows)[m["market_key"]]
    assert selected["search40"]["kind"]=="new_bar42"
    assert selected["search40"]["bar"]==BAR and "forecast" not in selected
    assert selected["source_at"]==BAR+5 and not selected["search40"]["execution_authority"]
    assert choose(s,c,rows)==rows

@pytest.mark.parametrize("bad",[dict(side="sell"),dict(reason="entry_initial_liquidation_loss"),
    dict(status="native_committee_veto"),dict(forecast=dict(source_at=BAR)),dict(screen={})])
def test_no_revisit_for_other_blocks(bad):
    r=missed()
    r.update(bad)
    s=SimpleNamespace()
    watch(s,market(),r,BAR-60)
    assert not s.early_watch42

def test_expiry_capacity_and_cost():
    s,c,rows=setup()
    r=missed()
    r["screen"]["allocation_trace"]["entry_cost40"]["roundtrip_usd"]=".36"
    watch(s,market(),r,BAR-60)
    assert not s.early_watch42
    for i in range(30):
        watch(s,market(str(i)),missed(),BAR-60)
    assert len(s.early_watch42)==16 and choose(s,c,rows,now=BAR+60)==rows
    assert not s.early_watch42


def test_unknown_fee_uses_stress_and_can_favor_direct_usd():
    usd=market("COIN","kraken","USD",ask=1.0012,spread_bps=12)
    s,c,rows=setup(usd,market())
    new=choose(s,c,rows)
    assert list(new)[-1]==usd["market_key"]
    assert new[usd["market_key"]]["search40"]["kind"]=="persistent_move42"
