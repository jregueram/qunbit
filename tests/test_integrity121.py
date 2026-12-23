import sqlite3
from decimal import Decimal as D
from contextlib import closing
from types import SimpleNamespace
import pytest
import test_native_epoch_execution88 as fixtures
from paper_trading.native_currency import NativeInputError
from paper_trading.native_execution_depth import reserve
from paper_trading.native_order_lifecycle import reconcile_reports


def test_reports():
    rows=[("a","cumulative",3),("b","cumulative",10)]
    for events in [rows,rows*2,rows[::-1]]:
        assert reconcile_reports(events)==10
    assert reconcile_reports([("a","increment",3),("b","increment",7)])==10
    assert reconcile_reports([(None,"increment",3)]) is None
    assert reconcile_reports([("a","increment",3),("a","increment",4)]) is None


class Replay(fixtures.NativeExecution):
    def test_ack(self):
        ticket=self.ticket()
        first=self.execute(ticket)
        self.e=fixtures.NativeEpochExecutor(self.path,clock=lambda:self.now,grant_reader=lambda _:None)
        assert self.execute(ticket)==first
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("update native_order_fills set digest='bad'")
        with pytest.raises(NativeInputError):
            self.execute(ticket)

    def test_volume(self):
        f=SimpleNamespace(venue="kraken",market="kraken:XUSD",side="buy")
        with closing(sqlite3.connect(self.path)) as db,db:
            def use(q,old,total,t):
                reserve(db,f,[dict(price="1",previous_spent=str(old),quantity=str(q),
                                   available=str(total),observed=t)])
            use(46,0,46,1)
            with pytest.raises(NativeInputError):
                use(48,0,48,2)
            use(2,46,48,2)
            assert D(db.execute("select spent from native_depth_usage").fetchone()[0])==48

def test_disconnect(monkeypatch):
    from paper_trading import kraken_snapshot97 as ws
    calls=[]
    def offline(*a,**kw):
        calls.append(1)
        raise NativeInputError("snapshot_unavailable")
    monkeypatch.setattr(ws,"_backoff",{})
    monkeypatch.setattr(ws,"_snapshot",offline)
    for reason in ["snapshot_unavailable","snapshot_rate_limit"]:
        with pytest.raises(NativeInputError,match=reason):
            ws.fetch_snapshot({"market_key":"kraken:test"})
    assert len(calls)==1
