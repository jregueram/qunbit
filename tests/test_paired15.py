from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from learning import paired15
from learning.hybrid_tournament_v93 import Tournament, report
from learning.timed_probes import observe


def snapshot(at=12000, market="kraken:XUSD", currency="USD", cycle="1"):
    bar = int(at//300)*300
    stamps = [bar-300*(39-i) for i in range(40)]
    q = dict(bid="10",ask="10.001",bid_size="100",ask_size="100",
             bid_at=str(at),ask_at=str(at),received_at=str(at))
    return dict(at=at,bar=bar,market=market,base="X",currency=currency,
                signal_cycle=cycle,quote=q,step=".001",min_quantity=".001",min_notional="1",
                fee_fraction=.001,minimum_fee=".05",slippage=.0005,
                closed_bars=[[t,6.1+i*.1,t] for i,t in enumerate(stamps)],
                committee=dict(factor=1.,veto=False,source_cycle=cycle,source_roles=[
                    dict(applied=True,data_at=datetime.fromtimestamp(at,timezone.utc).isoformat())]))


def mark(db, at=12900, **edits):
    s = snapshot(at)
    s["quote"].update(bid="10.5",ask="10.6")
    s["quote"].update(edits)
    rules = {k:s[k] for k in ("step","min_quantity","min_notional")}
    paired15.mark(db,s["market"],s["currency"],s["base"],s["quote"],rules,at,"scheduled_l2")


def test_deadline_continuity_and_no_portfolio(tmp_path):
    t = Tournament(tmp_path)
    with closing(t.connect()) as db,db:
        observe(db,snapshot())
    with closing(t.connect()) as db,db:
        mark(db,12899)
        mark(db,12903,bid_at="12899")
        mark(db,12904,bid_size=".1")
        assert db.execute("select count(measured) from paired15").fetchone()==(0,)
        mark(db,12905)
        mark(db,12906,bid="10.6")
        times = db.execute("select measured,pnl from paired15").fetchone()
        assert times[0]==12905
        pnl=json.loads(times[1])
        assert pnl[0]>0 and pnl[0]==pnl[1]==pnl[2]==pnl[4]
        assert pnl[3] is None and pnl[5]==0
        assert db.execute("select horizon,exited from timed_probes order by horizon").fetchall()==[
            (15,12905),(30,None),(60,None)]
        assert db.execute("select count(*) from timed_probes").fetchone()==(3,)
    assert paired15.report(tmp_path,12906)["lanes"]["USD"]["early_priced"]==1
    summary=paired15.report(tmp_path,13020)
    assert summary["lanes"]["USD"]["coverage_pct"]==100
    assert summary["lanes"]["USD"]["models"]["classic_qpu"]["pairs"]==0
    assert summary["lanes"]["USD"]["models"]["cash"]["pnl"]==0
    assert "paired_15m" in report(tmp_path)
    assert not (tmp_path/"paper_v2.sqlite3").exists()


def test_late_or_invalid_inputs_are_not_paid_out(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        mark(db,13021)
        mark(db,12909,bid_at="12908",received_at="12907")
        stale = snapshot(12920)
        stale["quote"]["bid_at"]="12899"
        observe(db,stale)
        assert db.execute("select count(exited) from timed_probes").fetchone()==(0,)
    summary=paired15.report(tmp_path,13200)["lanes"]["USD"]
    assert summary["matured"]==1 and summary["tracked"]==2 and summary["priced"]==0
    assert summary["missing"]=={"outside_window":1}
    assert not list(paired15.chunks(tmp_path,14400))


def test_role_and_model_data_must_be_causal(tmp_path):
    s = snapshot()
    a = paired15.decisions(s, Decimal(".99"),Decimal(10),[])
    assert a["votes"]==[True,True,True,None,True,False]
    s["committee"]["veto"]=True
    b = paired15.decisions(s, Decimal(".99"),Decimal(10),[])
    assert b["votes"]==[True,False,True,None,False,False]
    s["committee"]["source_cycle"]="3"
    c = paired15.decisions(s,Decimal(".99"),Decimal(10),[])
    assert c["votes"]==[True,None,True,None,None,False]
    s["closed_bars"][-1][-1]+=1
    assert paired15.decisions(s,Decimal(".99"),Decimal(10),[])["votes"]==[None]*5+[False]


def test_fresh_qpu_entry_only_and_distinct_cohorts(tmp_path):
    engine = SimpleNamespace(native_runtime=SimpleNamespace(authority=object()))
    row=dict(instrument="kraken:XUSD",side="buy",input_hash="a"*64,received=12005,
             expires=12300,target_pct=0,provider="test",job_id="not_exported")
    scope=dict(status="disagree",input_hash="a"*64)
    with patch("backend.native_quantum.consult",return_value=([row],scope)):
        assert paired15.physical(engine,snapshot())==[]
        later=snapshot(12010,cycle="2")
        r=paired15.physical(engine,later)
        assert r and "job_id" not in r[0]
        assert paired15.physical(engine,snapshot(12010,market="kraken:YUSD"))==[]
        assert paired15.physical(engine,snapshot(12300))==[]
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        observe(db,later,readings=r)
        observe(db,later,readings=r)
        mark(db)
        assert db.execute("select count(measured) from paired15").fetchone()==(1,)
        mark(db,12910)
        assert db.execute("select count(measured) from paired15").fetchone()==(2,)
        assert db.execute("select count(*) from timed_probes").fetchone()==(3,)
    assert not list(paired15.chunks(tmp_path,13649))
    windows=dict(paired15.chunks(tmp_path,13650))
    assert set(windows)=={"p15-USD-11700-0","p15b-USD-11700-0"}
    assert len(windows["p15b-USD-11700-0"][0])==5
    assert len(windows["p15-USD-11700-0"][0])==6
    assert windows["p15-USD-11700-0"][0][3]==0
    assert "kraken" not in json.dumps(windows)
    summary=paired15.report(tmp_path,13650)["lanes"]["USD"]
    assert summary["tracked"]==summary["extra_physical"]==summary["complete_six"]==1
    assert summary["models"]["classic_qpu"]["delta_classic"]<0


def test_no_historical_backfill_or_untrusted_pnl(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        mark(db)
        db.execute("update paired15 set pnl='[1,2,3,4,5,6]'")
    with pytest.raises(ValueError, match="unbound_outcome"):
        list(paired15.chunks(tmp_path,14400))
    assert not list(paired15.chunks(tmp_path,10**6))


def test_collector_restarts_and_recovers_after_disconnect(tmp_path):
    from concurrent.futures import Future
    t=Tournament(tmp_path)
    with closing(t.connect()) as db,db:
        observe(db,snapshot())
    s=snapshot(12935)
    row=dict(market_key=s["market"],venue="kraken",base="X",quote="USD",quantity_step=".001",
             min_quantity=".001",min_quote="1")
    collector = paired15.Collector(SimpleNamespace(native_reference=lambda market,t:row))
    failure=Future()
    failure.set_exception(ValueError("native_stale"))
    success=Future()
    rules={k:s[k] for k in ("step","min_quantity","min_notional")}
    success.set_result((s["market"],s["currency"],s["base"],s["quote"],rules,s["at"],"scheduled_l2"))
    try:
        with closing(t.connect()) as db,patch.object(collector.pool,"submit",side_effect=[failure,success]) as submit:
            collector.tick(db,12899)
            assert not submit.called
            collector.tick(db,12900)
            collector.tick(db,12901)
            collector.tick(db,12903)
            assert submit.call_count==1
            collector.tick(db,12933)
            collector.tick(db,12936)
            assert submit.call_count==2
            assert db.execute("select measured,tries,reason from paired15").fetchone()==(12935,2,None)
            assert db.execute("select exited from timed_probes where horizon=15").fetchone()==(12935,)
    finally:
        collector.close()


def test_transport_reason_is_not_bound_as_exception(tmp_path):
    from concurrent.futures import Future
    from urllib.error import URLError
    t=Tournament(tmp_path)
    with closing(t.connect()) as db,db:
        observe(db,snapshot())
        rid=db.execute("SELECT rowid FROM paired15").fetchone()[0]
        collector=paired15.Collector(SimpleNamespace())
        failure=Future()
        failure.set_exception(URLError(TimeoutError("redacted")))
        collector.busy=(failure,rid,"kraken")
        collector.next_poll=13000
        try:
            collector.tick(db,12901)
            assert db.execute("SELECT reason FROM paired15").fetchone()==("URLError",)
            assert collector.not_before["kraken"]==12961
        finally:
            collector.close()


def test_separated_currencies_chunk_limits_and_idempotence(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        for i in range(129):
            market=f"mexc:X{i}USDT"
            observe(db,snapshot(market=market,currency="USDT"))
            observe(db,snapshot(12904,market,"USDT","2"))
        observe(db,snapshot())
        mark(db)
    page=dict(paired15.chunks(tmp_path,14400))
    assert dict(paired15.chunks(tmp_path,14401))==page
    assert {k:len(v) for k,v in page.items()}=={
        "p15b-USDT-11700-0":128,"p15b-USDT-11700-1":1,"p15b-USD-11700-0":1}
    assert all(type(x) is int for group in page.values() for row in group for x in row)
    stats=paired15.report(tmp_path,14400)["lanes"]
    assert stats["USD"]["priced"]==1 and stats["USDT"]["priced"]==129


def test_cannot_freeze_old_or_future_physical_evidence(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot(),frozen_at=12011)
        assert db.execute("select count(*) from paired15").fetchone()==(0,)
        s=snapshot(12300)
        observe(db,s,readings=[dict(received=12301,expires=12600,limit=0)],frozen_at=12303)
        raw=paired15.unpack(*db.execute("select entry,commitment from paired15").fetchone())
        assert not raw["physical"] and raw["votes"][3] is None and raw["frozen_at"]==12303


def test_paired_exit_price_guards_and_commitment_integrity(tmp_path):
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        db.execute("update paired15 set commitment='changed'")
        mark(db,12905)
        assert db.execute("select measured,reason from paired15").fetchone()==(None,"invalid_evidence")
        assert db.execute("select count(exited) from timed_probes").fetchone()==(0,)


def test_no_background_fetch_when_operational_source_under_pressure(tmp_path):
    u=SimpleNamespace(native_reference=None)
    collector=paired15.Collector(u)
    try:
        with closing(Tournament(tmp_path).connect()) as db,db,patch(
                "paper_trading.network141.profile",return_value={"n":8,"failures":3}):
            observe(db,snapshot())
            collector.tick(db,12901)
            assert collector.busy is None and collector.not_before["kraken"]>12920
    finally:
        collector.close()
