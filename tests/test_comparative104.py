from pathlib import Path
from contextlib import closing
from unittest.mock import patch
import sqlite3,time
from backend.markets import classify,MarketUniverse
from scripts import health_interval as monitor

def test_native_usdt_catalog_has_no_fictitious_conversion():
    row=dict(bid=100.8,ask=100.81,venue="gate",base="X",quote="USDT",
             market_key="gate:X_USDT",quote_volume_24h=1000000,catalog_fee_bps=20)
    old=dict(bid=99.99,ask=100,received_at=10,source_at=10)
    archived=classify(row,old,20,20,reserve_entry_fees=True)
    native=classify(row,old,20,20,reserve_entry_fees=True,native_settlement=True)
    assert native["screen_settlement"]=="USDT"
    assert native["score_bps"]>archived["score_bps"]
    assert native["input_hash"]!=archived["input_hash"]
    assert native["manual_available"]==archived["manual_available"]
    assert native["batch_model"] is not None

def test_native_health_never_reads_archived_chf_cycles(tmp_path):
    p=tmp_path/"paper_v2.sqlite3";now=time.time()
    with closing(sqlite3.connect(p)) as db,db:
        db.executescript("""CREATE TABLE native_epoch(id,plan_sha,state);
            INSERT INTO native_epoch VALUES(1,'epoch','operational_paper');
            CREATE TABLE native_runtime_cycles(id,epoch_sha,started,finished,equity_usd,status,body);
            CREATE TABLE native_control(id,epoch_sha,halted);
            INSERT INTO native_control VALUES(1,'epoch',0);
            CREATE TABLE native_order_fills(receipt);
            INSERT INTO native_order_fills VALUES('{"fill":{"side":"buy"}}');
            CREATE TABLE cycles(id,at,equity,duration_ms);
            INSERT INTO cycles VALUES(1,1,1,1);
            CREATE TABLE portfolio(halted);
            INSERT INTO portfolio VALUES(1);""")
        db.execute("INSERT INTO native_runtime_cycles VALUES(?,?,?,?,?,?,?)",(2,"epoch",now-3,now,"99.60","observed","{}"))
    result=monitor.ledger(p)
    assert result["equity_usd"]==99.60 and result["reference"]=="USD"
    assert result["executions"]=={"buy":1} and not result["halted"]
    assert result["valuation_fresh"] and "equity_chf" not in result
    with closing(sqlite3.connect(p)) as db,db:
        db.execute("INSERT INTO native_runtime_cycles VALUES(?,?,?,?,?,?,?)",(3,"epoch",now,now+1,None,"valuation_unavailable","{}"))
    assert not monitor.ledger(p)["valuation_fresh"]

def test_public_origin_never_defaults_to_previous_private_host(tmp_path):
    assert monitor.configured_public(tmp_path) is None
    (tmp_path/"config").mkdir()
    p=tmp_path/"config/public-origin.txt"
    p.write_text("https://fixture.example.ts.net")
    assert monitor.configured_public(tmp_path)=="https://fixture.example.ts.net"
    p.write_text("https://old-relay.example.com")
    assert monitor.configured_public(tmp_path) is None
