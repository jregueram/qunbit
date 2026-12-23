from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
import json,sqlite3,threading,time
from unittest.mock import patch
from learning.hybrid_tournament_v93 import Tournament,report
from test_hybrid_tournament93 import snapshot
from paper_trading.forward_capture import observe
from test_forward_capture import ForwardCaptureTests
from engines.inference.resource_manager import FairSlot
from test_native_signal_pipeline88 import Pipeline,Registry
from paper_trading.native_l2_depth88 import L2,Level
from paper_trading.native_signal_pipeline import run_native_signal
from paper_trading.native_cutover_preflight import read_snapshot

def test_usdt_shadow_uses_observed_cross_and_preserves_usd_lane(tmp_path):
    a=Tournament(tmp_path)
    b=Tournament(tmp_path,lane="USDT")
    x=snapshot()|{"currency":"USDT","market":"kraken:XUSDT"}
    assert b.ingest(x)=="ineligible_fx"
    def fx(t):
        return {"bid":"0.98","ask":"1.01","bid_size":"10000","ask_size":"10000",
                "bid_at":str(t),"ask_at":str(t),"received_at":str(t)}
    x["fx"]=fx(x["at"])
    assert b.ingest(x)=="opened"
    y=snapshot(3300)|{"currency":"USDT","market":"kraken:XUSDT","exit_only":True,"fx":fx(3300)}
    assert b.ingest(y)=="exit_only"
    r=report(tmp_path)
    assert r["episodes"]=={}
    assert r["usdt_research"]["episodes"]=={"settled":1}
    assert r["usdt_research"]["measured_forecast_labels"]==1
    assert all(m["cash_usd"]==100 for m in r["models"])
    assert any(m["fees_usd"]>0 for m in r["usdt_research"]["models"])
    assert all(m["cash_usd"]<=100 for m in r["usdt_research"]["models"])

def test_native_forward_receipts_have_correct_currency_and_min_fees(tmp_path):
    fixture=ForwardCaptureTests();fixture.setUp()
    try:
        path=tmp_path/"forward-model-native-v94.sqlite3"
        def event(bar,price=10.,forecast=True):
            r=fixture.event(bar,price,forecast=forecast)
            r.update(reference="USD",equity=100.,native_cost={"minimum_fee":".05","slippage":".0005",
                     "step":".001","min_quantity":".001","min_notional":"1"})
            return r
        first=observe(path,event(99900),lambda:fixture.t)
        assert first==100200
        observe(path,event(first),lambda:fixture.t)
        observe(path,event(first+300,11.,False),lambda:fixture.t)
        with closing(sqlite3.connect(path)) as db:
            x=json.loads(db.execute("SELECT payload FROM predictions").fetchone()[0])["evidence"]
            assert x["reference"]=="USD" and x["equity_quote"]==100
            assert "equity_chf" not in x
            result=json.loads(db.execute("SELECT payload FROM outcomes").fetchone()[0])
            assert result["candidates"]["ridge"]["commission"]>=.001
            assert result["candidates"]["ridge"]["slippage"]>0
    finally:fixture.doCleanups()

def test_fifo_slot_prevents_new_requests_jumping_waiter():
    gate=FairSlot()
    assert gate.acquire(timeout=0)
    order=[]
    def waiter():
        if gate.acquire(timeout=2):
            order.append("waiter");gate.release()
    t=threading.Thread(target=waiter);t.start()
    end=time.monotonic()+1
    while not gate.queue and time.monotonic()<end:time.sleep(.001)
    assert gate.queue and not gate.acquire(timeout=0)
    gate.release();t.join(2)
    assert order==["waiter"]

class RoundTrip94(Pipeline):
    def test_native_pipeline_opens_and_closes_with_reconciled_receipts(self):
        opened=self.run_pipeline(lambda **k:dict(target_fraction=.12,forecast_used=.12,method="fixture",
                            input_digest="c"*64),execute=True)
        assert opened["status"]=="native_rehearsal_fill",opened
        fill=opened["receipt"]["fill"]
        qty=D(fill["quantity"])
        self.now+=301
        depth=L2("kraken","kraken:XUSD","X","USD",self.now,
            (Level(D("5.80"),D(100),self.now-1),),(Level(D("5.81"),D(100),self.now-1),))
        row,bars,_=self.inputs()
        end=int(self.now//300)*300
        bars=[(end-300*(59-i),7.2-.018*i,end-300*(59-i)) for i in range(60)]
        closed=run_native_signal(self.a,row,bars,depth,registry=Registry(),signal_cycle=2,
                   news_fresh=True,marks={},traded=[1]*5,forecast=lambda **k:dict(target_fraction=0.,
                   forecast_used=-.12,method="fixture",input_digest="d"*64),execute=True)
        assert closed["status"]=="native_rehearsal_fill",closed
        assert closed["receipt"]["fill"]["side"]=="sell"
        assert D(closed["receipt"]["fill"]["quantity"])==qty
        assert self.e.verify()["fills"]==2
        with closing(sqlite3.connect(self.path)) as db:
            assert db.execute("SELECT COUNT(*) FROM native_positions WHERE units>0").fetchone()[0]==0
        assert read_snapshot(self.path)["source_sha256"]==self.source["source_sha256"]


def test_current_native_report_and_study_persistence(tmp_path,monkeypatch):
    from test_native_epoch_rehearsal88 import fixture
    from scripts import native_owner_cutover as cutover
    from paper_trading import native_owner_activation as activation
    from learning.native_feedback94 import collect,public_status
    from learning import ai_cooperative_learning as ai
    folder=tmp_path/"data/qunbit-v02";path=folder/"paper_v2.sqlite3"
    fixture(path)
    monkeypatch.setattr(activation,"ROOT",tmp_path)
    monkeypatch.setattr(cutover,"ROOT",tmp_path)
    cutover.migrate(path,fresh_start=True)
    assert collect(folder)["financial"]["status"]=="unavailable"
    from paper_trading.native_owner_runtime import SCHEMA
    with closing(sqlite3.connect(path)) as db,db:
        db.execute(SCHEMA)
        ep=db.execute("SELECT plan_sha FROM native_epoch").fetchone()[0]
        now=time.time()
        db.execute("INSERT INTO native_runtime_cycles VALUES(?,?,?,?,?,'observed','{}')",(1000001,ep,now-1,now,"100.00"))
    data=collect(folder)
    assert data["financial"]["reference"]=="USD"
    assert data["financial"]["operations"]==0 and data["financial"]["equity_usd"]==100
    from paper_trading.native_cutover_preflight import fingerprint
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO native_runtime_cycles VALUES(?,?,?,?,?,'observed','{}')",
                       [(1000002+i,ep,now+i,now+i+1,"80") for i in range(500)])
        archived = {"epoch_sha256": "archived", "fill": {"currency":"USD","side":"buy",
                    "fee":"1","quantity":"1","market":"fixture"}}
        db.execute("INSERT INTO native_order_fills VALUES(?,?,?,?)",
                   ("archive","archive",fingerprint(archived),json.dumps(archived)))
    window = collect(folder)["financial"]
    assert window["operations"] == 0
    assert window["drawdown_pct_recent"] == 0
    assert data["quantum"]=={} and "net_pnl_chf" not in data["financial"]
    captured=[]
    def mock_ask(messages,**kw):
        captured.append((messages,kw))
        return {"model":"fixture","text":"Measured native portfolio."}
    with patch.object(ai,"ask",side_effect=mock_ask),patch("backend.personal_finance.seal",side_effect=lambda x:x):
        assert ai.cycle(folder)=="completed"
    assert captured[0][1]["task"]=="general" and captured[0][1]["slot_timeout"]==90
    with closing(sqlite3.connect(folder/"ai-learning.sqlite3")) as db:
        raw=db.execute("SELECT evidence FROM studies").fetchone()[0]
        assert json.loads(raw)["financial"]["epoch"]==ep
    assert public_status(folder)["studies"]==1
