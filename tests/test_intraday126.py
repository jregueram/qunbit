"""Owner paper entry capacity and rotation. No service access."""
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
import test_native_signal_scan88 as scan
from paper_trading import universe_strategy as strategy


@pytest.mark.parametrize("held,spent,expected",[(0,0,4),(1,1,2),(2,2,0)])
def test_reserve_exit_depth_for_inventory(held,spent,expected):
    a=scan.NativeScan()
    a.setUp()
    try:
        # Only four bid units, even if the asks can fill the full USD budget.
        a.d=scan.L2("kraken","kraken:XUSD","X","USD",scan.NOW,
            (scan.Level(D("4.99"),D(4),scan.NOW-1),),a.d.asks)
        a.q=scan.NativeQuote(a.d.venue,a.d.market,a.d.base,a.d.currency,a.d.top(scan.NOW))
        if spent:
            a.db.execute("INSERT INTO native_depth_usage VALUES(?,?,?,?,?,?)",
                ("kraken","kraken:XUSD","sell","4.99",str(spent),scan.NOW-1))
        terms=a.terms(protect_entry=True,held=held*100000000)
        order=terms.plan(".70")[0]
        assert order.qty==expected*100000000
        assert order.reason==("exit_depth" if not expected else None)
        assert a.db.execute("SELECT COUNT(*) FROM native_depth_usage").fetchone()[0]==int(bool(spent))
    finally:
        a.doCleanups()


def test_priority_quote_counts_in_sector_budget():
    markets={s:{"market_key":s} for s in ("a","b","c","d")}
    first={"hold":{}, "a":markets["a"]}
    strategy.add_rotation(first,markets,["b","c","d"],2)
    assert list(first)==["hold","a","b"]
    strategy.add_rotation(first,markets,["c","d"],2)
    assert list(first)==["hold","a","b"]


@pytest.mark.parametrize("at,mean,weight,expected",[
    (901, -.01, 0, 900), (1200, -.01, 0, None),
    (901, .001, 0, None), (901, -.01, .1, None)])
def test_skip_only_nonpositive_fx_bar(at,mean,weight,expected):
    f=dict(source_at=900,forecast_used=mean,target_fraction=weight)
    assert strategy.negative_fx_bar(dict(reason="allocation_unchanged",forecast=f),at)==expected
    assert strategy.negative_fx_bar(dict(reason="entry_exit_depth",forecast=f),at) is None


def test_health_distinguishes_delayed_from_offline(monkeypatch):
    from backend import desktop_app as desktop
    ticks=iter([10.,14.,20.,31.,40.,40.1])
    monkeypatch.setattr(desktop,"time",SimpleNamespace(monotonic=lambda:next(ticks)))
    replies=iter([True,False,True])
    def probe(origin,remote,timeout):
        assert remote is False and timeout==10
        return next(replies)
    monkeypatch.setattr(desktop,"available",probe)
    origin="http://127.0.0.1:8765"
    assert desktop.local_status(origin)==(True,"HP en paper (respuesta lenta)")
    assert desktop.local_status(origin)==(False,"HP sin respuesta")
    assert desktop.local_status(origin)==(True,"HP en paper")


def test_limited_depth_buy_exit_with_owner_account(tmp_path,monkeypatch):
    # The independent owner fixture asks for 36 units. Only 12 can be sold.
    import test_eur125 as owner
    depth, trade=owner.depth,owner.trade
    def shallow(symbol,base,quote,bid,ask,now):
        original=depth(symbol,base,quote,bid,ask,now)
        if symbol!="TESTEUR":
            return original
        return scan.L2("kraken","kraken:TESTEUR",base,quote,now,
                       (scan.Level(D(bid),D(12),now-1),),original.asks)
    def checked(*args):
        result=trade(*args)
        assert D(result["receipt"]["fill"]["quantity"])==12
        return result
    monkeypatch.setattr(owner,"depth",shallow)
    monkeypatch.setattr(owner,"trade",checked)
    owner.test_owner_eur_paper_restart(tmp_path,monkeypatch)


def test_forex_received_during_wallet_read(monkeypatch):
    from contextlib import contextmanager, closing
    import sqlite3
    from paper_trading import native_fx124 as fx
    from paper_trading.native_market_context import market_context
    from paper_trading.native_currency import NativeInputError
    monkeypatch.setattr(fx,"_books",{})
    times=[1000.]
    @contextmanager
    def wallet(*,write):
        assert not write
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("create table native_positions(venue,market,base,currency,units);"
                             "create table native_cash(currency,amount);")
            yield db
            times[0]+=1.
    a=SimpleNamespace(operational=True,scope="owner",epoch_sha="e",clock=lambda:times[0],
        executor=SimpleNamespace(transaction=wallet,epoch=lambda db:("e",{"risk":{},"fee_minima":{"USD":"0.05"}})))
    assert fx.publish("dukascopy","EURUSD",1000.4,"1.074","1.075",100,100,1000.5)
    row=fx.eligible(a,1001.)["dukascopy:EURUSD"]
    def fetch(row,*,clock):
        return fx.top(row,clock)
    with pytest.raises(NativeInputError):
        fx.top(row,a.clock)
    _,book,*_=market_context(a,None,row,fetch=fetch)
    assert book.received==1000.5
    times[0]+=20
    with pytest.raises(NativeInputError):
        market_context(a,None,row,fetch=fetch)
