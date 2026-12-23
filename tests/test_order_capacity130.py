"""Owner paper entry. Use real lot settlement, authority, books and isolated wallets."""
from decimal import Decimal as D
import pytest
import test_native_signal_scan88 as fixture
import test_eur125 as owner
from paper_trading.v2_opportunities import scan
from paper_trading.native_l2_depth88 import Level, L2

NOW=fixture.NOW
HISTORY=[4.965+.001*i for i in range(32)]


@pytest.fixture
def market():
    m=fixture.NativeScan()
    m.setUp()
    try:
        yield m
    finally:
        m.doCleanups()


def quotes(m,second="4.60",first="4"):
    m.d=L2("kraken","kraken:XUSD","X","USD",NOW,
        (Level(D("4.99"),D(first),NOW-1),Level(D(second),D(100),NOW-1)),m.d.asks)
    m.q=fixture.NativeQuote(m.d.venue,m.d.market,m.d.base,m.d.currency,m.d.top(NOW))


def screen(m,mean=.03,target=.80,history=HISTORY,**kw):
    t=m.terms(protect_entry=True)
    return scan(m.q.market,history,m.q.book,now=NOW,signal="buy",cash_chf=None,equity_chf=None,
                held_units=0,can_buy=True,autonomous=True,allocation_fraction=target,
                native_terms=t,cost_guard=True,confirm_signal_cost=True,
                native_forecast_mean=mean,**kw)


@pytest.mark.parametrize("second,reason",[("4.60","initial_liquidation_loss"),("4.86","cost_or_edge")])
def test_full_lot_rejected_but_smaller_full_exit_fits(market,second,reason):
    quotes(market,second)
    m=market
    original=m.terms(protect_entry=True).plan(".80")
    if reason=="initial_liquidation_loss":
        assert original[0].reason==reason
    else:
        assert not original[0].reason and original[2]*1.25>=.03
    z=screen(m)
    order=z["selected"]
    assert order,z
    assert 0<D(order["quantity"])<15
    assert order["roundtrip_cost_pct"]*1.25<3
    assert order["entry_resize"]["reason"]==reason
    assert order["entry_resize"]["original_quantity"]=="15"
    assert m.db.execute("SELECT COUNT(*) FROM native_depth_usage").fetchone()[0]==0


def test_no_resizing_when_initial_lot_passes(market):
    z=screen(market)
    assert z["selected"]["quantity"]=="15" and "entry_resize" not in z["selected"]


def test_resizing_never_invents_a_signal_or_weakens_checks(market):
    quotes(market)
    assert not screen(market,mean=0)["selected"]
    assert not screen(market,mean=.001)["selected"]
    assert not screen(market,history=HISTORY[::-1])["selected"]
    assert not screen(market,committee_veto=True)["selected"]
    assert not screen(market,history=[x+.4 for x in HISTORY])["selected"]
    market.rules["min_quantity"]="10"
    assert not screen(market)["selected"]


def test_already_spent_depth_excluded(market):
    quotes(market)
    market.db.execute("INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?)",
        ("kraken","kraken:XUSD","sell","4.99","4",NOW-1))
    assert not screen(market)["selected"]


def test_paper_buy_restart_exit_ledger(tmp_path,monkeypatch):
    make=owner.depth
    execute=owner.trade
    receipts=[]
    def limited(symbol,base,quote,bid,ask,now):
        d=make(symbol,base,quote,bid,ask,now)
        if symbol!="TESTEUR" or bid!="4.99":
            return d
        return L2("kraken","kraken:TESTEUR",base,quote,now,
                  (Level(D(bid),D(12),now-1),Level(D("4.35"),D(100),now-1)),d.asks)
    def record(*args):
        r=execute(*args)
        if r.get("receipt"):
            f=r["receipt"]["fill"]
            receipts.append((f["side"],f["quantity"],f["gross"],f["fee"]))
        return r
    monkeypatch.setattr(owner,"depth",limited)
    monkeypatch.setattr(owner,"trade",record)
    owner.test_owner_eur_paper_restart(tmp_path,monkeypatch)
    buy,sell=receipts
    assert buy[0]=="buy" and sell[0]=="sell"
    assert 0<D(buy[1])==D(sell[1])<=12
    print("PAPER_ROUNDTRIP",receipts)
