import sqlite3
import time
from datetime import datetime, timezone
import pytest
from backend.global_quotes114 import saxo_book, iex_book
from paper_trading.global_shadow114 import observe


@pytest.mark.parametrize('key,qty',[('SaxoSIM:EURUSD',1000),('IEX:EWP',1)])
def test_cycle(tmp_path,key,qty):
    def tick(ts,bid,ask,depth=2000):
        return observe(tmp_path,key,ts,bid,ask,depth,depth,qty,lambda:ts)
    assert tick(1,1,1.001)=='warmup'
    assert tick(61,1.05,1.051)=='buy'
    assert tick(61,1.05,1.051)=='repeat'
    assert tick(91,1.06,1.061,0.5)=='exit_depth'
    assert tick(121,1.12,1.121)=='sell'
    with sqlite3.connect(tmp_path/'global-shadow114.sqlite3') as c:
        assert c.execute('select count(*) from longs').fetchone()==(0,)
        assert c.execute('select count(*),sum(delta)>0 from trades').fetchone()==(2,1)


def test_guards(tmp_path):
    for ts,price,state in [(10,1,'stale'),(31,1,'stale'),(30,3,'cash')]:
        assert observe(tmp_path,'x',ts,price,price,1000,1000,1000,lambda:30)==state
    assert iex_book(tmp_path,'AAPL',{})=='venue'
    assert saxo_book(tmp_path,'EURUSD',{})=='identity'
    row=dict(Uic=21,AssetType='FxSpot',Quote={'PriceTypeBid':'NoAccess'})
    assert saxo_book(tmp_path,'EURUSD',row)=='no_access'
    row['Quote']={'DelayedByMinutes':15}
    assert saxo_book(tmp_path,'EURUSD',row)=='delayed_or_unknown'
