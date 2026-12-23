import json
import sqlite3
from decimal import Decimal as D
from unittest.mock import patch
import pytest
from learning import discard_followup as study
from paper_trading.native_l2_depth88 import L2,Level

def book(t,bid='1.02'):
    return L2('gate','gate:A_USDT','A','USDT',t,(Level(D(bid),D(20),t),),(Level(D('1.04'),D(20),t),))

def test_same_quantity_measured_with_fees():
    with patch.object(study,'fetch_l2',return_value=book(1301)),patch.object(study.time,'time',return_value=1302):
        state,data=study.measure({'min_quote':'3'},dict(cost='10',quantity='10',rate='.002'),1300)
    assert state=='measured' and D(data['net_profit'])<D('.20') and D(data['net_profit'])>0
    assert data['levels'][0]['quantity']=='10' and data['bids'][0][1]=='20'

def test_no_stale_quote_backfill():
    with patch.object(study,'fetch_l2',return_value=book(1299)),patch.object(study.time,'time',return_value=1302),pytest.raises(ValueError):
        study.measure({}, {},1300)

def test_undercapacity_is_recorded_with_depth():
    with patch.object(study,'fetch_l2',return_value=book(1301)),patch.object(study.time,'time',return_value=1302):
        state,data=study.measure({},dict(cost='99',quantity='100',rate='.002'),1300)
    assert state=='exit_depth_unavailable' and data['bids'] and 'net_profit' not in data

def test_persistent_queue_deduplicates_cycles_and_requires_instrumented_entry():
    db=sqlite3.connect(':memory:');db.executescript(study.SCHEMA)
    db.execute('create table native_runtime_cycles(id integer,finished real,body text,epoch_sha text)')
    event=dict(reason='allocation_unchanged',forecast={'target_fraction':0},market='gate:A_USDT')
    for idx in [1,2]:
        if idx==2:event['discard_probe']=dict(at=1000,cost='10')
        db.execute('insert into native_runtime_cycles values(?,?,?,?)',(idx,1001,json.dumps(dict(results=[event])),'epoch'))
    study.ingest(db,db,'epoch');study.ingest(db,db,'epoch')
    assert db.execute('select cycle,due,state from probes').fetchall()==[(2,1300,'pending')]
