"""Owner-only, independent of forecast and paper capital. Real temporary ledgers."""
from decimal import Decimal as D
from unittest.mock import patch
import pytest
from test_position_loss115 import case, tick
from paper_trading.native_position_protection import target_reached
from paper_trading.native_currency import NativeInputError


def test_exact_net_boundary():
    assert not target_reached(D(600), D("9.9999"))
    assert target_reached(D(600), D("10"))
    assert not target_reached(D(0), D("21"))


def test_target_accepts_first_mark_and_reconciles(case):
    out=tick(case,price="20.00")
    assert out["status"]=="native_rehearsal_fill",out
    proof=out["decision"]["evidence"]["position_protection"]
    assert proof["previous_at"] is None
    assert proof["trigger"]=="intraday_net_target"
    f=out["receipt"]["fill"]
    assert D(f["gross"])-D(f["fee"])-D(proof["basis_usd"])==D(proof["net_pnl_usd"])>=10
    assert case.e.verify()["positions"]==0 and case.e.verify()["fills"]==2


def test_target_still_needs_committee_depth_and_fresh_pnl(case):
    tick(case,depth=1,price="20")
    assert tick(case,price="20",veto=True)["status"]=="native_committee_veto"
    assert case.e.verify()["fills"]==1
    assert tick(case,price="4.95")["status"]=="native_forecast_wait"
    assert case.e.verify()["positions"]==1


def test_forged_target_refused(case,monkeypatch):
    original=case.a.authorize
    def modify(request,ticket,signal,**kw):
        signal["position_protection"]["net_pnl_usd"]="20.00"
        return original(request,ticket,signal,**kw)
    monkeypatch.setattr(case.a,"authorize",modify)
    with pytest.raises(NativeInputError,match="native_loss_exit_evidence"):
        tick(case,price="20")
    assert case.e.verify()["fills"]==1

def test_paired_estimate_is_strict_and_read_only(case):
    from paper_trading.native_currency import NativeQuote
    row,_,book=case.inputs()
    q=NativeQuote(book.venue,book.market,book.base,book.currency,book.top(case.now))
    key=(book.venue,book.market)
    def value(depth):
        return case.a.portfolio_view(account_scope="owner",marks={key:q},depth_marks=depth)
    assert value({})["exit_value_usd"] is None
    depth={key:(book,case.p,case.rules)}
    v=value(depth)
    assert v["exit_status"]=="l2_estimate"
    assert D(v["exit_value_usd"])<D(v["equity_usd"])
    assert D(v["intraday_target_usd"])==10
    assert value(depth)==v
    assert value({key:(book,case.p,dict(case.rules,min_quantity="300"))})["exit_value_usd"] is None
    assert case.e.verify()["fills"]==1


def test_cycle_time_and_missing_historical_net():
    from test_native_owner_runtime88 import OwnerRuntime
    from paper_trading.v2_market import stamp
    from test_native_epoch_rehearsal88 import NOW
    obj=OwnerRuntime()
    obj.setUp()
    try:
        engine=obj.engine
        runtime=engine.native_runtime
        with patch("paper_trading.native_owner_runtime.portfolio_context",return_value=({},None,{})):
            engine.step()
        with runtime.authority.executor.transaction() as db:
            db.execute("UPDATE native_runtime_cycles SET finished=finished+12")
        p=engine.stats()["equity"][0]
        assert p["at"]==stamp(NOW) and p["time_source"]=="valuation"
        assert p["exit_value_usd"]==p["value_usd"]
        with runtime.authority.executor.transaction() as db:
            db.execute("UPDATE native_runtime_cycles SET body='{}'")
        p=engine.stats()["equity"][0]
        assert p["at"]==stamp(NOW+12) and p["time_source"]=="cycle_end"
        assert p["exit_value_usd"] is None
    finally:
        obj.doCleanups()
