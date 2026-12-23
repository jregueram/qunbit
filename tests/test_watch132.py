"""Fast paper checks on isolated native ledgers, with no mobile or AI present."""
from decimal import Decimal as D
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch
import pytest
from test_position_loss115 import case,tick,pipeline
from paper_trading.native_exit_watch132 import ExitWatch,histories
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_currency import NativeQuote

def advance(case,price="4.52",**kw):
    case.now-=29
    return tick(case,price=price,**kw)

def test_fast_checks_survive_restart_and_keep_ten_second_floor(case):
    for i in range(5):
        assert advance(case)["status"]=="native_forecast_wait"
    done=advance(case)
    assert done["status"]=="native_rehearsal_fill",done
    proof=done["decision"]["evidence"]["position_protection"]
    assert proof["checked"]-proof["previous_at"]==10
    assert case.e.verify()["positions"]==0 and case.e.verify()["fills"]==2

def test_recovery_breaks_streak(case):
    for i in range(4):advance(case)
    advance(case,price="5.10")
    for i in range(5):assert advance(case)["status"]=="native_forecast_wait"
    assert advance(case,veto=True)["status"]=="native_committee_veto"
    assert case.e.verify()["fills"]==1
    assert advance(case)["status"]=="native_rehearsal_fill"

def fixture_watch(case,price="20",veto=False,age=1,depth=100):
    engine=NS(_stop=Event(),registry=pipeline.Registry(),universe=None)
    engine.registry.committee_for_external=lambda *a,**k:dict(veto=veto,factor=.5,contributors=[])
    w=ExitWatch(NS(engine=engine,authority=case.a),lambda:case.now)
    w.track("123")
    def context(authority,cat,unused,*,partial,watch_rows):
        assert authority is case.a and partial and unused is None
        row=case.inputs()[0]
        watch_rows[row["market_key"]]=row
        book=L2("kraken","kraken:XUSD","X","USD",case.now,
            (Level(D(price),D(depth),case.now-age),),(Level(D(price)+D(".01"),D(100),case.now-age),))
        q=NativeQuote(book.venue,book.market,book.base,book.currency,book.top(case.now))
        key=(book.venue,book.market)
        return None,None,{key:q},None,{key:(book,case.p,case.rules)}
    return w,patch("paper_trading.native_exit_watch132.market_context",context)

def test_pulse_full_authority_and_stop(case):
    case.now+=3
    w,ctx=fixture_watch(case)
    with ctx:
        event=w.pulse()
        assert event and event["status"]=="native_rehearsal_fill",w.last
        assert event["screen"]["exit_trigger"]=="intraday_net_target"
        assert not w.active
        case.now+=3
        assert w.pulse() is None
    assert case.e.verify()["fills"]==2

@pytest.mark.parametrize("kw",[dict(veto=True),dict(age=6),dict(depth=1),dict(price="5.01")])
def test_watch_no_bypass(case,kw):
    case.now+=3
    w,ctx=fixture_watch(case,**kw)
    with ctx:
        assert w.pulse() is None
        assert w.pulse() is None
        assert w.checks<=1
    assert case.e.verify()["fills"]==1

def test_idle_preserves_confirmation_across_watch_restart(case):
    class Stop:
        def is_set(self):return False
        def wait(self,s):
            assert 0<s<=2
            case.now+=s
            return False
    case.now+=4
    for _ in range(2):
        w,ctx=fixture_watch(case,price="4.52")
        w.engine._stop=Stop()
        with ctx:w.idle(6)
    assert case.e.verify()["fills"]==2,w.last

def test_cached_bid_cannot_confirm_itself(case):
    case.now+=5
    w,ctx=fixture_watch(case,price="4.52",age=1)
    with ctx:w.pulse()
    case.now+=2
    w,ctx=fixture_watch(case,price="4.52",age=3)
    with ctx:w.pulse()
    with case.e.transaction(write=False) as db:
        assert db.execute("SELECT COUNT(*) FROM native_exit_marks").fetchone()[0]==1
    assert case.e.verify()["positions"]==1

def test_history_reads_are_isolated():
    class Reader:
        def bars(self,row,**kw):
            if row["venue"]=="mexc":raise ValueError()
            return ([(300,5,300)],[])
    watch=NS(engine=NS(_stop=Event()),pulse=lambda:None)
    r,event=histories(Reader(),[dict(market_key=x,venue=x) for x in ("gate","mexc")],watch)
    assert not event and r["mexc"] is None and r["gate"][0][0][1]==5
