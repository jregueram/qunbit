"""Shadow sizing, temporal and liquidity guards independent of the owner wallet."""
import json
import sqlite3
from decimal import Decimal as D

import pytest

from learning import discard_followup as follow
from learning import cost_study as study
from paper_trading.native_l2_depth88 import L2, Level
from strategies import cost_edge as edge

AT = 30000
M = "gate:A_USDT"
ROW = dict(market_key=M, venue="gate", base="A", quote="USDT",
           min_quantity=".01", quantity_step=".01", min_quote="3")


def book(t=AT, size="200"):
    return L2("gate", M, "A", "USDT", t, (Level(D("1.00"), D(size), t),),
              (Level(D("1.001"), D(size), t),))


def bars():
    return [(AT-i*300, 1+0.001*(65-i), AT) for i in reversed(range(65))]


def case():
    e = follow.entry(ROW,book(),{},AT+1)
    return edge.capture(ROW,bars(),book(),e,AT+1)


def test_tickets_share_book_and_respect_all_in_cap():
    x = case()
    assert set(x["tickets"]) == {"10","50","100"}
    for size, t in x["tickets"].items():
        assert D(size)-D(".03") <= D(t["cost"]) <= D(size)
        assert D(t["qty"]) % D(".01") == 0
        assert D(t["cost"]) == edge.debit(D("1.001")*D(t["qty"]), D(".002"))
    assert x["tickets"]["10"]["drag"] > x["tickets"]["100"]["drag"]


def test_reject_capacity_rounding_and_bad_times():
    for changes in ({"min_quote":"11"},{"min_quantity":"11"},{"quantity_step":"0"}):
        assert not edge.ticket(10, D("1"),D("1"),D(50), D(".002"),dict(ROW,**changes))
    assert edge.ticket(50,D("1"),D("1"),D(40),D(".002"),ROW) is None
    assert edge.ticket(50,D("1"),D("0.95"),D(60),D(".002"),ROW) is None
    data = follow.entry(ROW,book(),{},AT+1)
    assert edge.capture(ROW,bars()[:-1],book(),data,AT+1) is None
    assert edge.capture(ROW,bars()[:-1]+[(AT,1,AT+2)],book(),data,AT+1) is None
    assert edge.capture(ROW,bars(),book(AT+2),data,AT+1) is None
    assert edge.capture(ROW,bars(),book(AT-20),data,AT+1) is None
    assert edge.capture(dict(ROW,session_end=AT+305),bars(),book(),data,AT+1) is None
    assert edge.capture(dict(ROW,market_key="gate:B_USDT"),bars(),book(),data,AT+1) is None


def test_exit_needs_entire_quantity_and_fresh_bid():
    x = case()
    t = x["tickets"]["50"]
    assert edge.pnl(t, x, ["1.02","50",AT+301], AT+301, AT+302) > 0
    assert edge.pnl(t, x, ["1.01","1",AT+301], AT+301, AT+302) is None
    assert edge.pnl(t, x, ["1","50",AT+300], AT+301, AT+302) is None
    assert edge.pnl(t, x, ["1","50",AT+303], AT+301, AT+302) is None
    assert edge.pnl(t, x, ["1","50",AT+301], AT+301, AT+302) < 0


def test_consensus_buffer():
    t = case()["tickets"]["50"]
    assert not edge.passes(t, {"wide":.02,"short":-.001}, D("1"), D(".002"))
    assert not edge.passes(t, {"wide":.002,"short":.003}, D("1"), D(".002"))
    assert edge.passes(t, {"wide":.019,"short":.02}, D("1"), D(".002"))


def test_pending_has_priority_and_new_jobs_are_bounded(tmp_path):
    path = tmp_path/"report.db"
    db = sqlite3.connect(path)
    db.executescript(follow.SCHEMA)
    db.execute("CREATE TABLE native_runtime_cycles(id INTEGER,finished REAL,body TEXT,epoch_sha TEXT)")
    for i in range(3):
        data = {"cost128":case(),"at":AT+1}
        event = dict(reason="allocation_unchanged",market=M,forecast={"target_fraction":0},discard_probe=data)
        db.execute("INSERT INTO native_runtime_cycles VALUES(?,?,?,?)",
                   (i+1,AT+2,json.dumps({"results":[event]}),"episode"))
    follow.ingest(db,db,"episode")
    db.close()
    db = sqlite3.connect(path)
    follow.ingest(db,db,"episode")
    assert db.execute("select count(*) from cost_watch").fetchone()[0] == 3
    now = AT+902
    calls = []

    def fetch(m):
        calls.append(m)
        return book(now)

    study.tick(db,"episode",now,fetch,lambda:now)
    assert not calls
    db.execute("update probes set state='measured', measured=?,outcome=?",
               (AT+303,json.dumps({"bids":[["1.02","110",AT+301]],"received":AT+302})))
    study.tick(db,"episode",now,fetch,lambda:now)
    study.tick(db,"episode",now,fetch,lambda:now)
    assert calls == [M]
    z = study.summary(db,"episode",AT,now+1)
    assert not z["execution"]
    assert z["counts"] == {"paired":2,"cases":4,"pending":2}
    assert sorted(set(r["minutes"] for r in z["rows"])) == [5,15]
    assert all(r["control_bps"]>0 for r in z["rows"] if r["minutes"]==5)
    assert all(r["control_bps"]<0 for r in z["rows"] if r["minutes"]==15)
    assert not study.summary(db,"other",AT,now+1)["rows"]
    study.tick(db,"episode",AT+3660,fetch,lambda:AT+3660)
    assert db.execute("select count(*) from cost_watch where state='expired'").fetchone()[0]==2
    assert len(calls)==1
    db.close()


def test_limit_retry_and_cross_market_quote():
    db = sqlite3.connect(":memory:")
    db.executescript(follow.SCHEMA)
    entry = dict(at=AT+1,cost128=case())
    study.schedule(db,"episode",2,"gate:B_USDT",entry)
    for _ in range(3):
        study.tick(db,"episode",AT+902,lambda m:book(AT+902),lambda:AT+902)
    assert db.execute("select tries,state from cost_watch where seconds=900").fetchone()==(2,"missing")


def test_frozen_label_partition_and_smaller_size_cannot_subsidize_larger():
    from scripts.replay_cost128 import partition
    assert partition(10,11,12,20,40) == "early"
    assert partition(10,11,20,20,40) is None
    assert partition(20,25,26,20,40) == "later"
    assert partition(20,25,40,20,40) is None
    assert partition(20,25,23,20,40) is None
    data = follow.entry(ROW,book(),{},AT+1)
    result = edge.capture(ROW,bars(),book(size="15"),data,AT+1)
    assert list(result["tickets"]) == ["10"]
    assert edge.capture(dict(ROW,session_end=AT+450),bars(),book(),data,AT+1)["forecasts"].keys()=={"300"}


def test_reverse_is_separate_and_missing_is_never_zero(tmp_path,monkeypatch):
    from learning import intraday_report as report
    monkeypatch.setattr(edge,"estimate",lambda *a:-.025)
    db = sqlite3.connect(":memory:")
    db.executescript(follow.SCHEMA)
    entry = dict(at=AT+1,cost128=case())
    assert all(not t["signals"] and "900" in t["inverse"] for t in entry["cost128"]["tickets"].values())
    study.schedule(db,"episode",1,M,entry)
    assert db.execute("SELECT DISTINCT arm FROM cost_watch").fetchall()==[("inverse",)]
    db.execute("""INSERT INTO probes(epoch,cycle,market,decided,due,entry,state,measured,outcome)
                  VALUES(?,?,?,?,?,?,?,?,?)""",
               ("episode",1,M,AT+1,AT+301,json.dumps(entry),"measured",AT+301,
                json.dumps({"received":AT+301,"bids":[["1.04","15",AT+301]]})))
    report.refresh(tmp_path,db,"episode",AT+305)
    z = report.public(tmp_path,AT+306)["cost_study"]
    assert z["counts"]=={"cases":4,"pending":3}
    small,middle,large = z["rows"]
    assert small["rebound_wins"]==small["opposite"]==1 and small["rebound_bps"]>0
    assert not small["measured"] and small["mean_bps"] is None
    assert large["thin"]==middle["thin"]==1 and large["rebound_bps"] is None
    assert all(r["control_bps"] is None for r in z["rows"])
    db.close()


def test_size_without_micro_lot_and_narrow_forecast(monkeypatch):
    monkeypatch.setattr(edge,"estimate",lambda x,h:.04 if len(x)>40 else .001)
    data = follow.entry(ROW,book(),{},AT+1)
    result = edge.capture(dict(ROW,min_quote="20"),bars(),book(),data,AT+1)
    assert list(result["tickets"]) == ["50","100"]
    assert all(not t["signals"] and not t["inverse"] for t in result["tickets"].values())
