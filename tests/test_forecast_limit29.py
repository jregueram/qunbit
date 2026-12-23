from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import patch
import math

import pytest
import test_usd139 as wallet
from learning.quote_forecast138 import entry_budget, observe
from paper_trading.forecast_limit29 import correct
from paper_trading import hybrid_allocation as alloc

T = 60000
POINTS = [(T-300*(141-i), p) for i,p in enumerate([100.]*140+[104., 180.])]
BOOK = dict(bid=179.99, ask=180.01, bid_at=T+1, ask_at=T+1, observed_at=T+2,
            bid_size=5, ask_size=5)


def test_spike_cannot_raise_its_own_support():
    c = correct(POINTS, BOOK, 2.77, T+3)
    assert c["prior_count"] == 119 and c["prior_end"] == T-300
    assert c["used"] == pytest.approx(.04)
    assert c["anchor"] == pytest.approx(2.77/8)
    short = correct(POINTS[-52:], BOOK, 2.77, T+3)
    assert short["prior_count"] == 29 and short["used"] == c["used"]
    assert correct(POINTS[:-2]+[(T-300,100.),(T,180.)],BOOK,2.77,T+3)["used"] == 0
    # The 120th return before the signal is outside this fit.
    assert correct([(POINTS[0][0],.01)]+POINTS[1:],BOOK,2.77,T+3)==c


@pytest.mark.parametrize("change", [dict(ask_at=T+5),dict(observed_at=T-1),
                                      dict(bid_at=T-1),dict(bid=190),dict(ask=math.nan)])
def test_unverified_book(change):
    with pytest.raises(ValueError):
        correct(POINTS, dict(BOOK,**change), .1, T+3)


@pytest.mark.parametrize("raw", [0.,-1.,float("inf"),float("nan")])
def test_reject_invalid_positive_input(raw):
    with pytest.raises(ValueError):
        correct(POINTS, BOOK, raw, T+3)


def test_never_expand_mean_or_target():
    for mid in (90.,165.,180.,190.,360.):
        for value in (.0001,.01,.1,.8,3.):
            c=correct(POINTS,dict(BOOK,bid=mid,ask=mid),value,T+3)
            assert 0 <= c["used"] <= min(value,c["prior_max"])
            for var in (0.,.001,.1):
                assert alloc._live_weight(c["used"],var,3,0,.005) <= alloc._live_weight(value,var,3,0,.005)


def job(raw):
    future=Future()
    future.set_result(dict(variance=.01,risk_aversion=5,
                      forecast=dict(combined_return_prediction=raw,classical_prediction=.12)))
    return future


def propose(raw=.08, held=0, enabled=True, book=BOOK, review=None):
    capture=dict(owner_open29=enabled,book=book,equity=100,source="synthetic",reference="USDT",native_cost={})
    with patch.object(alloc,"_job",return_value=job(raw)), patch("paper_trading.forward_capture.schedule"), \
            patch("paper_trading.forward_capture.cached_decision",return_value=review or {}):
        return alloc.propose(symbol="gate:X_USDT",closes=POINTS,as_of=T+3,
                position_fraction=held,cash_fraction=1-held,spread_fraction=0.,fee_fraction=.002,
                committee={},side="buy",capture_quote=capture,arbiter_path="offline")


def test_correct_before_target_without_altering_archived_prediction():
    f=propose()
    assert f["forecast_used"]==pytest.approx(.01)
    assert f["forecast"]["combined_return_prediction"]==.08
    assert f["target_fraction"]==pytest.approx(.08)
    assert propose(book=dict(BOOK,bid_at=T-1))["target_fraction"] is None
    assert propose(.005)["target_fraction"]==0
    assert propose(enabled=False)["forecast_used"]==.08
    assert propose(held=.1)["forecast_used"]==.08
    assert propose(-.1)["forecast_used"]==-.1
    assert propose(review=dict(winner="ridge",period_seconds=300))["forecast_used"]==.12
    assert propose(review=dict(winner="hybrid",period_seconds=300))["forecast_used"]==.08
    assert propose(review=dict(withhold=True,reason="stop"))["target_fraction"] is None


def test_benchmark_and_size_haircut_use_raw_once():
    f=propose()
    b=SimpleNamespace(**BOOK,received_at=T+2)
    budget=entry_budget(f,T,180,b,T+3,.002)
    assert budget["remaining"]["anchor"]==pytest.approx(.01)
    depth=SimpleNamespace(bids=[SimpleNamespace(price=b.bid,at=b.bid_at,quantity=5)],
                          asks=[SimpleNamespace(price=b.ask,at=b.ask_at,quantity=5)],received=T+2)
    bars=[(t,p,t) for t,p in POINTS]
    for result in (dict(forecast=f),dict(decision=dict(evidence=dict(native_forecast=dict(
            model_method=f["method"],model_input_digest=f["input_digest"],mean=.01,
            entry_reference=dict(closed_at=T),allocation_trace=dict(entry_calibration29=f["entry_calibration29"])))))):
        prices=observe(bars,depth,result,T+3)["returns"]
        assert prices["base"]==.08 and prices["anchor"]==pytest.approx(.01)


def test_owner_path_no_ticket_on_extrapolation_and_exits_intact(tmp_path,monkeypatch):
    original=wallet.run_native_signal
    calls=[]
    def run(a,row,bars,book,**kw):
        if not calls:
            with patch.object(alloc,"_job",return_value=job(.02)), \
                    patch("paper_trading.forward_capture.schedule"), \
                    patch("paper_trading.forward_capture.cached_decision",return_value={}), \
                    patch.object(a.executor,"quote",side_effect=AssertionError("unexpected ticket")):
                r=original(a,row,bars,book,**dict(kw,forecast=None))
            assert r["forecast"]["entry_calibration29"]["raw"]==.02
            assert r["forecast"]["forecast_used"]<.004
            assert not r.get("receipt")
        result=original(a,row,bars,book,**kw)
        calls.append(result["receipt"]["fill"]["side"])
        return result
    monkeypatch.setattr(wallet,"run_native_signal",run)
    wallet.test_sweep(tmp_path,monkeypatch,"USDT",False)
    assert calls==["buy","sell"]
