from types import SimpleNamespace
from threading import Lock
import pytest
from paper_trading.entry_search40 import remember, extend, headroom, floor
from test_universe40 import product,NOW,BAR

def venue(base,venue,quote,**params):
    return product(base,venue=venue,quote=quote,market_key=venue+":"+base+quote,**params)

def context(**kwargs):
    parent=venue("TOK","gate","USDT",spread_bps=70)
    peer=venue("TOK","mexc","USDT",catalog_fee_bps=20)
    args=dict(reason="entry_initial_liquidation_loss",side="buy",status="native_no_feasible_order",
              forecast=dict(source_at=BAR))
    args.update(kwargs)
    queue={}
    remember(queue,parent,args,NOW)
    rows={r["market_key"]:r for r in [product("X"+str(n)) for n in range(8)]}
    s=SimpleNamespace(native_last_evaluated={},native_cooldown={},native_below_fee={},route_queue40=queue)
    c=SimpleNamespace(lock=Lock(),by_key={},lookup=lambda key,t:parent,alternate_native_routes=lambda *a:[peer])
    return s,c,parent,peer,rows

def choose(s,c,rows,extra=True,now=NOW,skip=(),funded=None,cash=False):
    return extend(s,c,now,rows,{("mexc","USDT"),("kraken","USD")} if funded is None else funded,
                  set(skip),lambda r:cash,extra)

def test_fresh_lower_cost_route():
    s,c,parent,peer,rows=context()
    before=list(rows)
    out=choose(s,c,rows)
    assert len(out)==9 and list(out)[:8]==before and list(rows)==before
    assert out[peer["market_key"]]["search40"]["execution_authority"] is False
    assert out[peer["market_key"]]["search40"]["kind"]=="lower_cost_venue"
    assert "forecast" not in out[peer["market_key"]] and "search40" not in peer
    assert choose(s,c,rows)==rows

@pytest.mark.parametrize("kwargs",[{"side":"sell"},{"status":"native_hold"},{"reason":"entry_direction_not_confirmed"},
                                 {"forecast":{}},{"forecast":{"source_at":BAR-300}},{"status":"native_committee_veto"}])
def test_never_route_veto_or_old_signal(kwargs):
    s,c,_,_,rows=context(**kwargs)
    assert not s.route_queue40 and choose(s,c,rows)==rows

@pytest.mark.parametrize("bad",[{"spread_bps":71},{"source_at":NOW-91},{"expires_at":NOW},
    {"quote":"EUR"},{"base":"UNRELATED"},{"bid":3},{"status":"closed"},{"manual_available":False},
    {"bid":float('nan')},{"quote_volume_24h":1},{"source_at":NOW+1}])
def test_ineligible(bad):
    s,c,_,peer,rows=context()
    peer.update(bad)
    assert choose(s,c,rows)==rows

def test_protected_late_and_cold():
    s,c,_,peer,rows=context()
    assert choose(s,c,rows,extra=False)==rows
    assert choose(s,c,rows,skip=[peer["market_key"]])==rows
    assert choose(s,c,rows,cash=True)==rows
    assert choose(s,c,rows,funded=set())==rows
    s.native_cooldown[peer["market_key"]]=NOW+1
    assert choose(s,c,rows)==rows
    assert choose(s,c,rows,now=NOW+61)==rows
    assert not s.route_queue40

def test_replace_only_weak_repeat():
    s,c,_,_,rows=context(status='native_hold')
    c.by_key={"kraken:NEWUSD":product("NEW")}
    k=list(rows)[2]
    s.native_last_evaluated[k]=NOW-2
    assert choose(s,c,rows,extra=False)==rows
    s.native_below_fee[k]=BAR
    assert choose(s,c,rows,extra=False,skip=[k])==rows
    new=choose(s,c,rows,extra=False)
    assert len(new)==8 and k not in new
    assert new["kraken:NEWUSD"]["search40"]["replaced"]==k

def test_bounded_capacity():
    assert headroom(6000,2,[],100)
    for x in ([6001,2,[],100],[3000,4,[],100],[4000,1,[1],100],[3000,1,[],None],[None,2,[],100],[-1,1,[],100]):
        assert not headroom(*x)
    assert floor(venue("ALT","gate","USDT"))>floor(venue("ALT","gate","USD"))
