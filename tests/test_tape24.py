"""Synthetic prints and known labels only. No server or market connections."""
from copy import deepcopy
import json
import math

import pytest

from learning import tape24 as model


T = 1_700_000_000


def trades(t=T):
    return [[t+1., "100", "3", "b", 123], [t+30., "102", "1", "s", 128]]


def example(t=T):
    return model.features(trades(t), t, t+30)


def test_print_contract_weighted_price_and_base_imbalance():
    rows = trades()
    original = deepcopy(rows)
    x = model.features(rows, T, T+30)
    assert rows == original
    assert x["n"] == 2 and x["first_id"] == 123 and x["last_id"] == 128
    assert x["volume"] == 4 and x["notional"] == 402 and x["vwap"] == 100.5
    assert x["buy_fraction"] == .75 and x["imbalance"] == .5
    assert x["return_bps"] == pytest.approx(200) and x["range_bps"] == pytest.approx(200)
    assert x["last_vs_vwap_bps"] == pytest.approx(10_000 * 1.5 / 100.5)
    assert json.loads(json.dumps(x, allow_nan=False)) == x


def test_equal_time_distinct_ids_and_zero_range():
    x = model.features([[T+1, "3", "1", "s", 5], [T+1, "3", "2", "s", 7]], T, T+1)
    assert x["range_bps"] == x["return_bps"] == x["last_vs_vwap_bps"] == 0
    assert x["imbalance"] == -1 and x["n"] == 2


@pytest.mark.parametrize("rows", [None, [], trades()[:1], [trades()[0], trades()[0]], trades()[::-1],
                                  [trades()[0], [1]], [trades()[0], None]])
def test_incomplete_or_out_of_order(rows):
    with pytest.raises(ValueError):
        model.features(rows, T, T+30)


@pytest.mark.parametrize("i,bad", [
    (0,T), (0,T+.5), (0,T+30.1), (0,float("nan")), (0,True),
    (1,"0"), (1,"Infinity"), (1,".5"), (1,3), (1,"1e50"), (1,"-1"),
    (2,0), (2,"0"), (2,"-1"), (2,"NaN"), (2,"2"*49), (3,"buy"), (3,None),
    (4,123), (4,122), (4,True), (4,2**63), (4,128.)])
def test_any_bad_trade_invalidates_whole_window(i, bad):
    rows = trades()
    rows[1][i] = bad
    with pytest.raises(ValueError):
        model.features(rows, T, T+30)


@pytest.mark.parametrize("start,end", [(T+1,T+30), (T,T), (T,T+301),
                                        (True,T+30), (T,float("inf"))])
def test_strict_left_and_closed_right_window(start, end):
    with pytest.raises(ValueError):
        model.features(trades(), start, end)


def test_pure_forecast_and_hand_checked_sequential_scores():
    s = model.state()
    x = example()
    saved = deepcopy((s,x))
    p = model.forecast(s,x)
    assert p == model.baseline(s) == .5
    assert model.forecast(s,dict(x,positive=True,future_net=999)) == p
    assert (s,x) == saved and s["brier"] is None and s["baseline_brier"] is None
    model.update(s,x,p,True)
    assert s["n"] == s["positives"] == 1
    assert s["brier"] == s["baseline_brier"] == .25
    assert s["ece"] == .5
    assert s["calibration"][5] == dict(n=1, positives=1, prob_sum=.5)
    assert s["weights"][:2] == pytest.approx([.04,.02])
    y = example(T+100)
    p2 = model.forecast(s,y)
    assert .5 < p2 < 1 and model.baseline(s) == pytest.approx(2/3)
    model.update(s,y,p2,False)
    assert s["n"] == 2 and s["positives"] == 1 and s["last_end"] == T+130
    assert s["brier"] == pytest.approx((.25+p2**2)/2)
    assert s["baseline_brier"] == pytest.approx((.25+(2/3)**2)/2)
    assert s["ece"] == pytest.approx(abs(1-.5-p2)/2)
    assert sum(b["n"] for b in s["calibration"]) == 2
    assert sum(b["positives"] for b in s["calibration"]) == 1
    assert saved[1] == x


def test_pending_prediction_scores_frozen_control_and_not_later_frequency():
    s = model.state()
    x,y = example(),example(T+30)
    p,base = model.forecast(s,y),model.baseline(s)
    model.update(s,x,model.forecast(s,x),True)
    before = deepcopy(s)
    with pytest.raises(ValueError,match="missing_control"):
        model.update(s,y,p,False)
    assert before == s
    model.update(s,y,p,False,base)
    assert s["brier"] == s["baseline_brier"] == .25 and s["ece"] == 0
    assert s["n"] == 2 and s["positives"] == 1


@pytest.mark.parametrize("p,positive,base", [
    (float("nan"),True,.5), (float("inf"),False,.5), (.5,1,.5), (.5,None,.5),
    (.5,"false",.5), (-.01,True,.5), (1.01,True,.5), (.5,False,float("nan")),
    (.5,True,-.1), (.5,False,True), (True,True,.5)])
def test_invalid_label_or_prediction_is_atomic(p, positive, base):
    s = model.state()
    with pytest.raises(ValueError):
        model.update(s,example(),p,positive,base)
    assert s == model.state()


def test_duplicate_and_backwards_window_rejected_even_after_reload():
    s = model.state()
    model.update(s,example(),.5,True)
    restored = json.loads(json.dumps(s))
    for t in (T,T-30):
        with pytest.raises(ValueError,match="out_of_order"):
            model.update(restored,example(t),.5,True,.5)
        assert restored == s


def test_decile_boundaries_and_corruption():
    s = model.state()
    model.update(s,example(),1.,True,.5)
    model.update(s,example(T+30),0.,False,.5)
    assert s["calibration"][0]["n"] == s["calibration"][9]["n"] == 1
    assert s["brier"] == 0 and s["ece"] == 0
    with pytest.raises(ValueError):
        model.forecast(dict(s,version="wrong"),example())
    with pytest.raises(ValueError):
        model.forecast(s,dict(example(),last_vs_vwap_bps=float("nan")))


def test_training_with_restarts_does_not_cross_markets():
    original, restored, other = model.state(),model.state(),model.state()
    for i in range(200):
        x = example(T+30*i)
        for s in (original,restored):
            p = model.forecast(s,x)
            assert 0 < p < 1
            model.update(s,x,p,i%4 == 0)
        restored = json.loads(json.dumps(restored,allow_nan=False))
    assert original == restored
    assert original["n"] == 200 and original["positives"] == 50
    assert all(math.isfinite(w) for w in restored["weights"])
    assert model.forecast(restored,x) < .5 and other == model.state()
