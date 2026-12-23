"""Pure USDT development checks. Synthetic bars and executable quotes only."""
from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from learning import flow24 as f

T = 36000
CUT = T + 10
M = "gate:ALPHA_USDT"
KEY = "normal/stair"


def entry(tail=(9.5, 9.6, 9.7, 9.8, 9.9, 10.), base="ALPHA", **changes):
    prices = [9.4] * (40 - len(tail)) + list(tail)
    bars = [[T - (39 - i) * 300, p, T - (39 - i) * 300 + 1] for i, p in enumerate(prices)]
    return dict(dict(market="gate:" + base + "_USDT", base=base, currency="USDT",
                     version=f.paired.VERSION, bar=T, closed_bars=bars, step="0.001",
                     min_quantity="0.001", min_notional="1", fee_fraction="0.001",
                     minimum_fee="0.05", slippage="0.0005"), **changes)


def choice(**changes):
    return f.signal(entry(**changes), "a" * 64, CUT)


def books(t=CUT, **changes):
    q = dict(dict(bid="9.99", ask="10", bid_size="5", ask_size="5",
                  bid_at=t+1, ask_at=t+1, received_at=t+1), **changes)
    return {M: dict(base="ALPHA", market=M, currency="USDT", at=t+1, quote=q,
                    rules=dict(step="0.001", min_quantity="0.001", min_notional="1"))}


def opened():
    w = f.wallet()
    b = f.step(w, KEY, choice(), books(), CUT, CUT+1)
    assert b["action"] == "buy"
    return json.loads(json.dumps(w)), b


def test_signal_distinguishes_stair_shock_and_momentum_without_future_outcomes():
    e = entry()
    s = f.signal(e, "p", CUT)
    assert s["room"] == pytest.approx(dict(stair=10/9.4-1, momentum=10/9.5-1))
    assert f.signal(dict(e, outcome=dict(price=45), quote=dict(ask="99")), "p", CUT) == s
    assert choice(tail=(10., 9.8, 9.6, 9.4, 9.5))["room"] == pytest.approx(dict(shock=10/9.5-1))
    assert set(choice(tail=(10., 9.8, 9.6, 9.4, 9.71))["room"]) == {"momentum"}
    assert not choice(tail=(10., 9.8, 9.6, 9.4, 9.39))["room"]
    assert not choice(tail=())["room"]
    assert set(choice(tail=(9.5, 9.9, 9.91, 9.92, 9.93, 10.))["room"]) == {"momentum"}
    assert not choice(fee_fraction="0.03")["room"]


def test_shock_requires_prior_calm_and_accepts_exact_half_recovery():
    shock = (10., 9.8, 9.6, 9.4, 9.7)
    assert "shock" in choice(tail=shock)["room"]
    assert "shock" not in choice(tail=(9., 11.) * 17 + shock)["room"]


@pytest.mark.parametrize("bad", ["short", "gap", "future", "early", "zero", "nan", "new_bar"])
def test_signal_rejects_unavailable_histories(bad):
    e = entry()
    bars = e["closed_bars"]
    if bad == "short":
        bars.pop(0)
    elif bad == "gap":
        bars[5][0] -= 300
    elif bad == "future":
        bars[-1][2] = CUT+.01
    elif bad == "early":
        bars[0][2] = bars[0][0]-1
    elif bad == "zero":
        bars[-1][1] = 0
    elif bad == "nan":
        bars[2][1] = float("nan")
    with pytest.raises(ValueError):
        f.signal(e, "p", T+300 if bad == "new_bar" else CUT)


@pytest.mark.parametrize("base", ["USD", "USDT", "USDC", "DAI", "USD1", "EUR", "CHF",
                                  "NVDAON", "AAPLX", "TQQQG", "GLDX", "QQQX",
                                  "BTC3L", "ABC2S", "IBULL", "IBEAR", "ETHBEAR",
                                  "XYZUP", "ALTDOWN", "YYXSTOCK", "lower", "AA_BB", "X"])
def test_excluded_names(base):
    with pytest.raises(ValueError):
        choice(base=base)


@pytest.mark.parametrize("changes", [dict(market="kraken:ALPHAUSDT"), dict(market="mexc:BETAUSDT"),
                                     dict(currency="USD"), dict(version="legacy"), dict(step="0"),
                                     dict(minimum_fee="0.049"), dict(fee_fraction="0.0009"),
                                     dict(slippage="0.00049")])
def test_identity_and_floor(changes):
    with pytest.raises(ValueError):
        choice(**changes)


def test_selection_never_reranks_on_execution_price():
    first = choice(market="mexc:ALPHAUSDT")
    later = choice()
    later["room"]["stair"] = .25
    choices = f.choose([first, later], CUT)
    assert choices["stair"] == first
    assert f.choose([first], T+300) == {}
    w = f.wallet()
    result = f.step(w, KEY, choices["stair"], books(), CUT, CUT+1)
    assert result["action"] == "wait" and result["reason"] == "no_book"
    assert w["cash"] == f.INITIAL and w["position"] is None


def test_compute_costs_and_independent_inventory():
    ws = {k: f.wallet() for k in f.KEYS}
    assert len(ws) == 8
    assert all(D(w["nav"]) == D("92.35") and w["closed"] == 0 for w in ws.values())
    picks = f.choose([choice()], CUT)
    quote = books()
    original = deepcopy((picks, quote))
    events = f.compute(ws, picks, quote, CUT, CUT+1)
    assert original == (picks, quote)
    assert {k for k,v in events.items() if v["action"]=="buy"} == {
        "normal/stair", "stress/stair", "normal/momentum", "stress/momentum"}
    assert len({v["signal"] for v in events.values() if "signal" in v}) == 4
    for mode, fee, paid, nav in (("normal",".05","9.76","92.22"), ("stress",".10","9.81","92.12")):
        k = mode + "/stair"
        assert D(events[k]["qty"]) == D(".97")
        assert D(events[k]["fee"]) == D(fee)
        assert D(events[k]["paid"]) == D(paid)
        assert D(ws[k]["cash"]) + D(paid) == D(f.INITIAL)
        assert D(ws[k]["nav"]) == D(nav)
        assert ws[mode+"/cash"] == ws[mode+"/shock"] == f.wallet()


@pytest.mark.parametrize("q", [dict(bid_at=CUT),dict(ask_at=CUT-10),dict(bid_at=CUT+2),
                               dict(received_at=CUT+.9),dict(received_at=CUT+2),
                               dict(bid="10.01"),dict(ask_size="0")])
def test_reject_noncausal_or_invalid_book(q):
    w = f.wallet()
    ev = f.step(w, KEY, choice(), books(**q), CUT, CUT+1)
    assert ev["action"] == "wait" and w == dict(f.wallet(), missed=1)


@pytest.mark.parametrize("q,why", [
    (dict(bid_size="1.939"),"liquidity"), (dict(ask_size="1.939"),"liquidity"),
    (dict(bid="9.97"),"liquidity"), (dict(bid="10.54",ask="10.55"),"depleted")])
def test_depth_spread_and_consumed_edge(q, why):
    w = f.wallet()
    assert f.step(w, KEY, choice(), books(**q), CUT, CUT+1)["reason"] == why
    assert w == dict(f.wallet(), missed=1)


def test_no_artificial_margin_when_price_falls():
    w = f.wallet()
    pick = choice()
    pick["room"]["stair"] = .014
    assert f.step(w, KEY, pick, books(bid="8.99",ask="9"), CUT, CUT+1)["reason"] == "depleted"


def test_budget_and_initial_liquidation_limit():
    w = dict(f.wallet(), cash="45", peak="45", nav="45")
    buy = f.step(w, KEY, choice(), books(), CUT, CUT+1)
    assert 0 < D(buy["paid"]) <= D("6.75")
    stress = f.wallet()
    ev = f.step(stress, "stress/stair", choice(fee_fraction=".009"), books(), CUT, CUT+1)
    assert ev["reason"] == "cost_or_limit"
    assert stress == dict(f.wallet(), missed=1)


@pytest.mark.parametrize("cut,end", [(CUT,CUT), (CUT,CUT+31), (T+299,T+300), (T-2,T-1)])
def test_deadline_and_bar_expiry(cut,end):
    w = f.wallet()
    assert f.step(w, KEY, choice(), books(cut), cut, end)["action"] == "wait"
    assert w == dict(f.wallet(), missed=1)


@pytest.mark.parametrize("bad", ["lot","base","currency","market","time"])
def test_identity_or_rules_change_blocks_settlement(bad):
    w, _ = opened()
    before = deepcopy(w)
    quote = books(CUT+60)
    if bad=="lot":
        quote[M]["rules"]["step"] = "0.01"
    else:
        quote[M][{"time":"at"}.get(bad,bad)] = (CUT+60 if bad=="time" else "other")
    assert f.step(w, KEY, None, quote, CUT+60, CUT+61)["action"] == "wait"
    assert w == dict(before, nav=None, missed=1)


def test_protection_survives_missing_stale_and_thin_quotes_after_restart():
    w,b = opened()
    cut = CUT+60
    ev = f.step(w, KEY, None, books(cut,bid="9.5",ask="9.51"), cut, cut+1)
    assert (ev["action"],ev["reason"]) == ("trigger","protection")
    w = json.loads(json.dumps(w))
    pos = deepcopy(w["position"])
    for t,quote in [(cut+20,{}), (cut+40,books(cut)), (cut+60,books(cut+60,bid_size=".96"))]:
        assert f.step(w, KEY, choice(), quote, t, t+1)["action"] == "wait"
        assert w["position"] == pos and w["nav"] is None and w["closed"] == 0
    t = cut+80
    sell = f.step(w, KEY, choice(), books(t,bid="9.4",ask="9.41"), t, t+1)
    assert sell["reason"] == "protection" and sell["signal"] == b["signal"]
    assert w["closed"] == 1 and not w["wins"] and w["missed"] == 3
    assert D(sell["net"]) == D(sell["proceeds"]) - D(b["paid"]) == D(w["realized"]) < 0
    assert w["position"] is None and D(w["cash"]) == D(w["nav"]) == D(f.INITIAL)+D(w["realized"])


def test_target_is_not_filled_until_new_quote_and_no_same_tick_reentry():
    w,b = opened()
    t = CUT+40
    assert f.step(w, KEY, None, books(t,bid="10.5",ask="10.51"), t, t+1)["reason"] == "target"
    result = f.step(w, KEY, choice(), books(t+1,bid="10.4",ask="10.41"), t+1, t+2)
    assert result["action"] == "sell" and result["reason"] == "target"
    assert D(result["net"]) == D(".27") and result["signal"] == b["signal"]
    assert D(w["fees"]) == D(".10") and D(w["turnover"]) == D("19.79")
    assert w["closed"] == w["wins"] == 1 and w["position"] is None
    assert w["exposure_s"] == 41 and w["worst_gap"] == 40


def test_drawdown_pauses_entries_but_never_blocks_protection():
    w,_ = opened()
    t = CUT+40
    assert f.step(w, KEY, None, books(t,bid="7",ask="7.01"), t, t+1)["reason"] == "protection"
    assert w["paused"] and D(w["drawdown"]) >= D(".02")
    assert f.step(w, KEY, None, books(t+2), t+2, t+3)["action"] == "sell"
    assert f.step(w, KEY, choice(), books(t+4), t+4, t+5)["action"] == "wait"
    assert w["paused"] and w["position"] is None


def test_timeout_requires_fresh_quote_after_deadline_and_keeps_capital_locked():
    w,_ = opened()
    t = w["position"]["expires"]
    assert t == CUT+901
    assert f.step(w, KEY, None, books(t-2), t-2, t-1)["action"] == "hold"
    assert f.step(w, KEY, None, {}, t, t+1)["action"] == "wait"
    assert w["nav"] is None and w["position"] and w["cash"] != f.INITIAL
    sell = f.step(w, KEY, None, books(t+60), t+60, t+61)
    assert sell["reason"] == "timeout" and w["exposure_s"] == 961 and not w["position"]


def test_clock_regression_after_trigger_cannot_overwrite_newer_valuation():
    w,_ = opened()
    t = CUT+60
    first = f.step(w, KEY, None, books(t,bid="9.5",ask="9.51"), t, t+1)
    assert first["reason"] == "protection"
    frozen = deepcopy(w)
    event = f.step(w, KEY, None, books(t-20,bid="6",ask="6.01"), t-20, t-19)
    assert event["action"] == "wait" and event["reason"] == "clock"
    assert w == frozen
    assert f.step(w, KEY, None, books(t+20), t+20, t+21)["action"] == "sell"
