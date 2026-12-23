from learning.hybrid_tournament_v93 import Tournament,report,proposals,MODES
from engines.quantum import tuna_research93 as qi
from decimal import Decimal
from contextlib import closing
import sqlite3

def snapshot(at=3000,market="kraken:XUSD"):
    return {"at":at,"bar":int(at//300)*300,"market":market,"base":"X","currency":"USD",
      "bars":[float(100+i*2) for i in range(32)],
      "quote":{"bid":"161","ask":"162","bid_size":"100","ask_size":"100",
               "bid_at":str(at),"ask_at":str(at),"received_at":str(at)},
      "committee":{"factor":1.0,"veto":False,"source_cycle":"1"},
      "step":".0001","min_quantity":".0001","min_notional":"1",
      "fee_fraction":.001,"minimum_fee":".05","slippage":.0005}

def test_paired_research_initializes_and_settles_without_main_ledger(tmp_path):
    t=Tournament(tmp_path)
    assert all(x["cash_usd"]==100 for x in report(tmp_path)["models"])
    s=snapshot()
    assert t.ingest(s)=="opened"
    assert t.ingest(snapshot(3001))=="open"
    assert t.ingest(snapshot(3300)|{"exit_only":True})=="exit_only"
    r=report(tmp_path)
    assert r["episodes"]=={"settled":1}
    assert len(r["models"])==4
    assert all(x["observations"]==1 for x in r["models"])
    assert not (tmp_path/"paper_v2.sqlite3").exists()
    assert r["execution_authority"] is False
    assert t.ingest(s)=="duplicate"
def test_unpriced_or_wrong_currency_never_enters(tmp_path):
    t=Tournament(tmp_path)
    assert t.ingest(snapshot()|{"currency":"CHF"})=="ineligible"
    assert t.ingest(snapshot()|{"base":"ZCHF"})=="ineligible"
    s=snapshot();s["quote"]["bid_at"]="0"
    assert t.ingest(s)=="ineligible"
    assert t.ingest(snapshot()|{"committee":None})=="waiting_committee"
def test_missing_exit_does_not_invent_fill(tmp_path):
    t=Tournament(tmp_path);assert t.ingest(snapshot())=="opened"
    assert t.next_exit(3500) is None
    r=report(tmp_path);assert r["episodes"]=={"unobservable":1}
    assert all(x["cash_usd"]==100 and x["observations"]==0 for x in r["models"])
def test_qpu_isolation():
    assert "H q[0]" in qi.CIRCUIT
    class Api:
        def _login_required(self,host):return True
        def get_setting(self,k):return "test"
    assert not qi.authenticated(Api())
def test_no_future_calibration():
    p,meta=proposals(snapshot(),{})
    assert set(p)==set(MODES)
    assert meta["classical_weight"]==.5
    p,meta=proposals(snapshot(),{"B":(30,.01),"C":(30,-.01)})
    assert meta["classical_weight"]==.75
    p,meta=proposals(snapshot()|{"committee":{"factor":0,"veto":True}}, {})
    assert p["B"]==p["E"]==0

def test_operational_journal_preserves_currency_and_empty_bar_decisions(tmp_path):
    from learning.hybrid_tournament_v93 import observe_result
    journal = Tournament(tmp_path)
    class Sink:
        offer = staticmethod(journal.observe_operational)
    for currency in ("USD", "USDT"):
        observe_result(Sink(), {"market_key": "test:" + currency, "quote": currency},
                       [], "cycle", {"status": "native_hold"}, 123)
    summary = report(tmp_path)
    assert summary["operational_observations"] == {"native_hold": 1}
    assert summary["usdt_research"]["operational_observations"] == {"native_hold": 1}

def test_counterfactual_uses_post_deadline_bid_and_exit_cost(tmp_path):
    from learning.timed_probes import observe
    t = Tournament(tmp_path)
    s = snapshot() | {"signal_cycle":"1","step":"0.001","min_quantity":"0.001"}
    with closing(t.connect()) as db, db:
        observe(db,s)
    t.observe_operational({"cycle":"1","market":s["market"],"at":3000,"bar":3000,
                           "status":"native_hold","reason":"allocation_unchanged"})
    with closing(t.connect()) as db, db:
        observe(db,snapshot(3900) | {"signal_cycle":"2"})
        rows=db.execute("select horizon,reason,spent,proceeds from timed_probes where cycle='1' order by horizon").fetchall()
        assert len(rows)==3 and rows[0][1]=="allocation_unchanged"
        assert 0 < float(rows[0][3]) < float(rows[0][2]) <= 10
        assert rows[1][3] is None and rows[2][3] is None

def test_denied_authorization_is_measured_separately_from_direction(tmp_path):
    from learning.timed_probes import observe, filter_outcomes
    from learning.hybrid_tournament_v93 import observe_result
    journal=Tournament(tmp_path)
    class Sink:
        offer=staticmethod(journal.observe_operational)
    s=snapshot() | {"signal_cycle":"1","step":"0.001","min_quantity":"0.001"}
    with closing(journal.connect()) as db,db:
        observe(db,s)
    observe_result(Sink(), {"market_key":s["market"],"quote":"USD"}, [(3000,100,3000)],1,
                   {"status":"native_authority_wait","decision":{"reason":"wide_spread"}},3000)
    with closing(journal.connect()) as db,db:
        observe(db,snapshot(3900) | {"signal_cycle":"2"})
    stats=filter_outcomes(tmp_path)
    assert len(stats)==3 and stats[0]["reason"]=="wide_spread"
    assert stats[0]["mean_net_return_pct"]<0 and stats[0]["priced_exits"]==1
    assert stats[1]["mean_net_return_pct"] is None
