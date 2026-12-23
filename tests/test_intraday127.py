"""Intraday challengers never touch the operating account."""
from decimal import Decimal as D
import json
import sqlite3

import pytest

from learning import discard_followup as follow
from learning import intraday_report as scores
from paper_trading.native_l2_depth88 import L2, Level
from strategies import intraday as algo

AT = 6000
MARKET = "gate:A_USDT"
ROW = dict(market_key=MARKET, venue="gate", base="A", quote="USDT",
           min_quantity=".001", quantity_step=".001", min_quote="3")
RISING = list(range(81, 101))


def bars(prices=RISING):
    return [(AT - 300*i, float(price), AT) for i, price in enumerate(reversed(prices))][::-1]


def depth(at=AT, bid="99.99", ask="100", capacity="10"):
    return L2("gate", MARKET, "A", "USDT", at, (Level(D(bid), D(capacity), at),),
              (Level(D(ask), D("1"), at),))


def probe(book=None):
    book = book or depth()
    return follow.entry(ROW, book, {"reason": "allocation_unchanged"}, AT+1)


@pytest.mark.parametrize("prices,arm", [
    (RISING, "momentum"),
    ([99, 101] * 9 + [95, 96], "reversion"),
    ([99, 101] * 6 + [100]*7 + [104], "breakout"),
    (list(range(83, 101)) + [97, 99], "pullback"),
])
def test_positive_patterns(prices, arm):
    info = algo.evaluate(bars(prices), AT+1)
    assert arm in info["signals"]
    assert info["bar"] == AT
    assert "pressure" not in info["tested"]


def test_reversal_requires_bounce_and_breakout_requires_expansion():
    assert "reversion" not in algo.evaluate(bars([99,101]*9 + [95,94]), AT)["signals"]
    assert "breakout" not in algo.evaluate(bars(RISING), AT)["signals"]
    assert not algo.evaluate(bars([1]*20), AT)["signals"]
    assert not algo.evaluate(bars(RISING[::-1]), AT)["signals"]


@pytest.mark.parametrize("bad", [
    (AT+300, 100, AT+300), (AT, 100, AT+2), (AT, 100, AT-1), (AT, 0, AT),
    (AT, float("nan"), AT), (AT, float("inf"), AT), (AT-300, 100, AT), (AT-1, 100, AT),
])
def test_no_lookahead_duplicates_or_bad_close(bad):
    assert algo.evaluate(bars()[:-1]+[bad], AT+1) is None


def test_gap_stale_and_session():
    assert algo.evaluate(bars()[:-2]+bars()[-1:], AT+1) is None
    assert algo.evaluate(bars(), AT+300) is None
    assert algo.capture(dict(ROW,session_end=AT+305), bars(), depth(), probe(), AT+1)["skip"]


def test_parallel_same_costs_and_no_order_authority():
    data = probe()
    before = dict(data)
    trial = algo.capture(ROW, bars(), depth(), data, AT+1)
    assert data == before
    assert {"momentum","pressure"} <= set(trial["signals"])
    assert trial["hurdle_bps"] > 100
    assert not trial.get("execute")
    assert "pressure" not in algo.capture(ROW, bars(), depth(bid="99"), data, AT+1)["signals"]


def test_no_price_fabrication():
    assert algo.capture(ROW, bars(), depth(capacity=".001"), probe(), AT+1)["skip"]
    assert algo.capture(ROW, bars(), depth(AT+2), probe(), AT+1)["skip"]
    assert algo.capture(ROW, bars(), depth(), {"error":"bad"}, AT+1)["skip"]
    assert algo.capture(dict(ROW,market_key="gate:B_USDT"), bars(), depth(), probe(), AT+1)["skip"]


def sample(market=MARKET, state="measured", profit=".03", at=AT+1):
    data = probe()
    data["intraday"] = algo.capture(ROW, bars(), depth(), data, AT+1)
    data.update(cost="10", at=at)
    return (market,at,data,state,at+302,at+301,data["quantity"],profit)


def find(result, arm, venue="gate"):
    return next(r for r in result["rows"] if r["arm"] == arm and r["venue"] == venue)


def test_scoring_first_seal_missing_data_and_controls():
    first = sample(state="expired")
    late = sample(at=AT+2)
    other = sample("gate:B_USDT", profit="-.05")
    result = scores.summarize([late,first,other], AT+400)
    row = find(result,"momentum")
    assert result["duplicates"] == 1
    assert (row["signals"],row["measured"],row["missing"]) == (2,1,1)
    assert row["mean_bps"] == -50 and row["wins"] == 0
    assert find(result,"reversion")["mean_bps"] is None
    assert find(result,"all")["measured"] == 1
    assert result["execution"] is False


def test_temporal_cut_and_currencies():
    before = scores.summarize([sample()], AT+302)
    assert find(before,"momentum")["pending"] == 1
    bad = list(sample("gate:B_USDT"))
    bad[5] = AT+298
    eur = sample("kraken:AEUR")
    eur[2]["currency"] = "EUR"
    report = scores.summarize([sample(), bad, eur], AT+400)
    assert find(report,"pressure","kraken")["currency"] == "EUR"
    assert find(report,"momentum")["measured"] == 1
    assert find(report,"momentum")["missing"] == 1
    assert find(report,"momentum")["mean_bps"] == 30


def test_end_to_end_probes_recover_without_writing_wallet(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    from paper_trading.universe_strategy import UniverseStrategy
    import paper_trading.native_l2_depth88 as l2
    from paper_trading import native_signal_pipeline as pipeline
    db = sqlite3.connect(":memory:")
    db.executescript(follow.SCHEMA)
    db.executescript("create table native_runtime_cycles(id integer,finished real,body text,epoch_sha text);"
                     "create table native_positions(venue,market,units);"
                     "create table native_cash(venue,currency,amount);"
                     "insert into native_cash values ('gate','USDT','400');")
    actor = SimpleNamespace(operational=True, clock=lambda: AT+1,
                            executor=SimpleNamespace(transaction=lambda *,write:nullcontext(db) if not write else None))
    scanner = object.__new__(UniverseStrategy)
    scanner.engine = SimpleNamespace(registry=None)
    scanner.bars = lambda row,include_activity: (bars(),[1]*5)
    monkeypatch.setattr(l2, "fetch_l2", lambda row,clock: depth())
    monkeypatch.setattr(pipeline,"run_native_signal",lambda *a, **k: dict(
        status="native_no_feasible_order",reason="allocation_unchanged",forecast={"target_fraction":0}))
    event = scanner.native_rehearsal_step(actor,ROW,signal_cycle="1",news_fresh=True,marks={},execute=True)
    data = event["discard_probe"]
    assert "momentum" in data["intraday"]["signals"]
    assert event["forecast"]["target_fraction"] == 0
    event["market"] = MARKET
    db.execute("insert into native_runtime_cycles values(1,6002,?,'one')",(json.dumps({"results":[event]}),))
    for _ in range(2):
        follow.ingest(db,db,"one")
    assert db.execute("select count(*) from probes").fetchone()[0] == 1
    monkeypatch.setattr(follow,"fetch_l2",lambda row:depth(6302,"103","104"))
    monkeypatch.setattr(follow.time,"time",lambda:6303)
    state,outcome = follow.measure(ROW,data,AT+301)
    db.execute("update probes set state=?,measured=6303,outcome=?",(state,json.dumps(outcome)))
    scores.refresh(tmp_path,db,"one",6304)
    result = scores.public(tmp_path,6305)
    assert find(result,"momentum")["wins"] == 1
    assert find(result,"all")["mean_bps"] == find(result,"momentum")["mean_bps"]
    assert scores.public(tmp_path,6500) is None
    scores.refresh(tmp_path,db,"two",6306)
    assert scores.public(tmp_path,6307)["rows"] == []
    assert db.execute("select amount from native_cash").fetchall() == [("400",)]
    assert db.execute("select count(*) from native_positions").fetchone()[0] == 0


def test_quarantine_unobserved_exit_block_overlap_and_capital():
    from scripts.replay_intraday127 import single_slot
    unaffordable = sample("gate:Z_USDT")
    unaffordable[2]["cost"] = "101"
    second = sample("gate:B_USDT",at=AT+2)
    third = sample("gate:C_USDT",at=AT+3)
    empty = single_slot([unaffordable,second,third],AT+400)
    assert all(r["completed"] == r["busy"] == r["insufficient"] == 1 for r in empty)
    assert all(r["settled_net"] == "0.03" for r in empty)
    missing = single_slot([sample(state="expired"),second,third],AT+400)
    assert all(r["frozen"] and r["settled_net"] is None and r["busy"] == 2 for r in missing)


def test_archive_known_times_and_purged_cut():
    from scripts.replay_intraday127 import period
    db = sqlite3.connect(":memory:")
    db.executescript(follow.SCHEMA)
    db.execute("create table bars(market,close_at,close_price,known)")
    db.executemany("insert into bars values(?,?,?,?)",[(MARKET,*b) for b in bars()])
    outcome = json.dumps(dict(received=6302,quantity=".1",net_profit=".02"))
    db.execute("insert into probes values(?,?,?,?,?,?,?,?,?)",(
        "e",1,MARKET,6001,6301,json.dumps(probe()),"measured",6303,outcome))
    assert period(db,db,"e",5400,6310)["samples"] == 0
    z = period(db,db,"e",5400,6600)
    assert z["samples"] == 1 and find(z,"momentum")["wins"] == 1
    assert "pressure" not in {r["arm"] for r in z["rows"]}
    db.execute("update bars set known=6002 where close_at=6000")
    assert period(db,db,"e",5400,6600)["skipped"] == {"bars":1}


def test_cost_attribution_matches_levels_and_deduplicates():
    from scripts.replay_intraday127 import attribution
    tick = sample(profit="-.05")
    tick[2].update(levels=[{"price":"100","quantity":".1"}],exit_vwap="101")
    stats = attribution([tick,tick],AT+400)
    assert stats["all"] == stats["momentum"] == dict(
        n=1,gross_positive=1,net_positive=0,gross_bps=100,net_bps=-50,cost_bps=150)


def test_refuse_sell_depth_with_expired_level_and_no_queue_proxy():
    aged = depth(at=AT-20)
    assert algo.capture(ROW,bars(),aged,probe(aged),AT+1)["skip"] == "bars"
    quote = depth(at=AT)
    old = L2("gate",MARKET,"A","USDT",AT,(Level(D("99"),D(20),AT-50),),quote.asks)
    trial = algo.capture(ROW,bars(),old,probe(old),AT+1)
    assert "pressure" not in trial["tested"]
