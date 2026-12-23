from decimal import Decimal as D
from contextlib import closing
from concurrent.futures import Future
import json,sqlite3,time
from pathlib import Path
from unittest.mock import patch
import pytest
from paper_trading.native_signal_pipeline import policy_for
from paper_trading.native_currency import NativeQuote,NativeInputError
from paper_trading.v2_market import Book
from paper_trading import native_cash_allocation95 as alloc
from learning import native_horizons95 as horizons
from paper_trading import forward_capture,hybrid_allocation
from test_forward_capture import ForwardCaptureTests

def test_operational_fee_is_same_conservative_route_cost():
    p={"fee_minima":{"USD":".05","USDT":".05"}}
    r={"venue":"kraken","base":"BTC","quote":"USD"}
    assert policy_for(p,r,None,0,operational=True).fraction==D(".008")
    assert policy_for(p,r,None,0).fraction==D(".001")
    r={"venue":"mexc","base":"BTC","quote":"USDT","catalog_fee_bps":5}
    assert policy_for(p,r,None,0,operational=True).fraction==D(".001")

def test_virtual_allocation_is_idempotent_and_replays(tmp_path,monkeypatch):
    from test_native_epoch_rehearsal88 import fixture
    from scripts import native_owner_cutover as cutover
    from paper_trading import native_owner_activation as activation
    from paper_trading.native_epoch_authorization import NativeRehearsalAuthority
    from paper_trading.native_cutover_preflight import read_snapshot
    folder=tmp_path/"data/qunbit-v02";path=folder/"paper_v2.sqlite3"
    fixture(path);old=read_snapshot(path)
    monkeypatch.setattr(activation,"ROOT",tmp_path);monkeypatch.setattr(cutover,"ROOT",tmp_path)
    cutover.migrate(path,fresh_start=True)
    a=NativeRehearsalAuthority(path,account_scope="owner",clock=time.time)
    now=time.time();rules={"lot_step":".00000001","min_quantity":"5","min_notional":".5"}
    q=NativeQuote(*alloc.CROSS,Book(D(".999"),D("1.001"),D(1000),D(1000),now,now,now))
    result=alloc.allocate(a.executor,q,rules)
    assert result["status"]=="allocated"
    balances=result["receipt"]["balances"]
    assert balances[0][0:2]==["kraken","USD"]
    assert balances[1][0:2]==["gate","USDT"] and balances[2][0:2]==["mexc","USDT"]
    assert D(balances[0][2])>=40
    assert D(result["receipt"]["fee_usd"])>0
    assert D(balances[0][2])+D(result["receipt"]["usd_gross"])+D(result["receipt"]["fee_usd"])==100
    assert alloc.allocate(a.executor,q,rules)==result
    assert a.executor.verify()["balances"]==3 and a.executor.verify()["fills"]==0
    assert read_snapshot(path)["source_sha256"]==old["source_sha256"]
    v=a.portfolio_view(account_scope="owner",marks={},usdt_usd=q)
    assert D("99")<=D(v["equity_usd"])<100
    assert D(v["fees_by_currency"]["USD"])==D(result["receipt"]["fee_usd"])
    with closing(sqlite3.connect(path)) as db,db:
        db.execute("UPDATE native_cash SET amount='1000' WHERE venue='gate'")
    with pytest.raises(NativeInputError):a.executor.verify()

def test_horizon_labels_only_after_observed_maturity(tmp_path):
    base=300000
    def observation(end):
        return {"market":"kraken:XUSD","currency":"USD","at":end+2,"fee_fraction":.008,
            "closed_bars":[[t,100.+(t-(base-300*90))/300*.1,t+1] for t in range(end-300*63,end+1,300)]}
    horizons.observe(tmp_path,observation(base))
    first=horizons.report(tmp_path)
    assert [r["minutes"] for r in first]==[15,30,60]
    assert all(r["predictions"]==1 and r["matured"]==0 for r in first)
    horizons.observe(tmp_path,observation(base+900))
    second=horizons.report(tmp_path)
    assert second[0]["matured"]==1 and second[1]["matured"]==0
    horizons.observe(tmp_path,observation(base+3600))
    assert all(r["matured"]>=1 for r in horizons.report(tmp_path))
    with closing(sqlite3.connect(tmp_path/"native-horizons-v95.sqlite3")) as db:
        assert all(t<f and f<u<=k for t,f,u,k in db.execute("SELECT bar,frozen,target,observed FROM forecasts WHERE realized IS NOT NULL"))

def test_prospective_capacity_and_priority(tmp_path):
    fixture=ForwardCaptureTests();fixture.setUp()
    try:
        path=tmp_path/"forward.sqlite"
        def e(symbol,bar):
            r=fixture.event(bar)
            r.update(symbol=symbol,reference="USD",equity=100.,native_cost={"minimum_fee":".05","slippage":".0005","step":".001","min_quantity":".001","min_notional":"1"})
            return r
        starts=[forward_capture.observe(path,e(m,99900),lambda:fixture.t) for m in ("a","b","c")]
        assert starts[0]==starts[1] and starts[2]>starts[1]
        assert set(forward_capture.due_native_symbols(path,starts[0]+2))=={"a","b"}
        forward_capture.observe(path,e("a",starts[0]),lambda:fixture.t)
        assert "a" in forward_capture.due_native_symbols(path,starts[0]+302)
    finally:fixture.doCleanups()

def test_completed_async_forecast_offered_once_and_fresh_only():
    now=time.time();event={"symbol":"X","points":[(now-2,10.)],"quote":{"bid":9.99,"ask":10.01,"observed_at":now},"fee":.008}
    job=Future()
    from paper_trading.model_arbiter import METHODS
    from datetime import datetime,timezone
    forecast={k:.02 for k in METHODS.values()};forecast["last_training_label_at"]=datetime.fromtimestamp(now-2,timezone.utc).isoformat()
    job.set_result({"forecast":forecast,"variance":.001,"risk_aversion":3,"paired_latency_ms":12})
    with patch("paper_trading.forward_capture.schedule") as schedule:
        hybrid_allocation.offer_completed("test.sqlite",event,job)
        assert schedule.call_count==1 and "forecasts" in schedule.call_args.args[1]
        hybrid_allocation.offer_completed("test.sqlite",{**event,"quote":{**event["quote"],"observed_at":now-70}},job)
        assert schedule.call_count==1

def test_compact_research_preserves_grounded_observation():
    from learning.ai_cooperative_learning import _summary
    evidence={"financial":{"reference":"USD","operations":0},"experiments":{},"quantum":{"raw":"restricted"},
        "role_observations":[{"role":1,"cycle":"7","measurement":{"summary":"Precio observado","source":"public market"},
        "shadow_hypothesis":{"summary":"No comprar","model":"fixture"}}]}
    result=_summary(evidence)
    assert result["roles_with_grounded_evidence"][0]["measurement"]=="Precio observado"
    assert "restricted" not in json.dumps(result)
