"""Isolated quote experiments. No live balance, API, ticker, or broker calls."""
import sqlite3
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
import pytest
from learning import confirm33 as c, reserve_watch31 as w, paired15 as pair
from tests.test_reserve31 import record, BAR, quote, NOW
from tests.test_reserve_watch31 import put

SIGNAL=BAR+65
NEXT=BAR+300
M="gate:ALPHA_USDT"


def source(tmp_path):
    (tmp_path/"entry-guard19-start.json").touch()
    put(tmp_path,record(at=SIGNAL-3,frozen_at=SIGNAL-2,quote=quote(SIGNAL-3)))
    w.tick(tmp_path,BAR+3)
    w.tick(tmp_path,SIGNAL)


def book(t,**kw):
    return dict(market=M,currency="USDT",base="ALPHA",at=t,source="scheduled_l2",quote=quote(t,**kw),
                rules=dict(step="0.001",min_quantity="0.001",min_notional="1"))


def test_ranking_and_dominant_jump():
    e=record()
    p=c.variant(e,c.model.signal(e,NOW))
    assert set(p["targets"])=={"momentum","channel","distributed"}
    z=dict(p,score=.1,market="gate:ABC_USDT",at=NOW-1)
    assert c.choose([p,z],"channel")==p
    assert c.choose([p,z],"momentum")==z
    assert c.choose([p,z],"cash") is None
    j=record(tail=[9.0]*12+[9.98])
    assert "channel" not in c.variant(j,c.model.signal(j,NOW))["targets"]
    altered=deepcopy(p)
    altered["targets"]["momentum"]=100
    with pytest.raises(ValueError):c.variant(e,altered)


def test_forward_only_binding(tmp_path):
    source(tmp_path)
    assert not c.scan(tmp_path,NEXT,SIGNAL+1,NEXT+2)
    assert not c.scan(tmp_path,NEXT,BAR,SIGNAL+301)
    p,=c.scan(tmp_path,NEXT,BAR,NEXT+2)
    assert p["market"]==M
    with closing(sqlite3.connect(tmp_path/pair.FILE)) as d,d:
        d.execute("UPDATE paired15 SET commitment='tampered'")
    with pytest.raises(ValueError):c.scan(tmp_path,NEXT,BAR,NEXT+2)


@pytest.mark.parametrize("fault",["no_book","expired","no_confirmation","thin","old","lot","future"])
def test_no_forced_order(tmp_path,fault):
    source(tmp_path)
    with closing(sqlite3.connect(tmp_path/c.FILE)) as db:
        started=c.setup(db,BAR+1)
        head,last=c.restore(db)
        key,a=c.prepare(db,tmp_path,started,head,last,NEXT+1)
        q=book(NEXT+4)
        if fault=="no_confirmation":q["quote"].update(bid="9.98")
        if fault=="thin":q["quote"].update(ask_size="0.1")
        if fault=="old":q["quote"].update(bid_at=NEXT)
        if fault=="future":q["quote"].update(ask_at=NEXT+12)
        if fault=="lot":q["rules"]["step"]=".01"
        end=NEXT+(20 if fault=="expired" else 5)
        r=c.finish(db,key,a,last,{} if fault=="no_book" else {M:q},{},NEXT+2,end)
        assert r["events"]["normal/channel"]["action"]=="wait"
        assert all(w["position"] is None and w["cash"]=="100.00" for w in r["wallets"].values())


def test_restart_before_entry_and_after_entry(tmp_path):
    source(tmp_path)
    def advance(at,books):
        with closing(sqlite3.connect(tmp_path/c.FILE)) as db:
            opened=c.setup(db,at)
            head,last=c.restore(db)
            key,a=c.prepare(db,tmp_path,opened,head,last,at)
            result=c.finish(db,key,a,last,books,{},at+.1,at+4)
            assert c.prepare(db,tmp_path,opened,*c.restore(db),at+5) is None
            return result
    with closing(sqlite3.connect(tmp_path/c.FILE)) as db:
        opened=c.setup(db,BAR+1)
        k,a=c.prepare(db,tmp_path,opened,*c.restore(db),NEXT+1)
        assert a["markets"]==[M] and len(a["picks"])==6
    r=advance(NEXT+2,{M:book(NEXT+5)})
    assert r["plan"]==k
    assert r["wallets"]["normal/channel"]["cash"]=="90.24"
    assert r["wallets"]["normal/cash"]["cash"]=="100.00"
    t=NEXT+22
    r=advance(t,{})
    assert r["wallets"]["normal/channel"]["nav"] is None
    assert r["wallets"]["normal/channel"]["position"]
    r=advance(t+20,{M:book(t+23,bid="11",ask="11.01")})
    assert r["events"]["normal/channel"]["action"]=="trigger"
    r=advance(t+40,{M:book(t+43,bid="10.50",ask="10.51")})
    assert r["events"]["normal/channel"]["action"]=="sell"
    assert r["events"]["normal/channel"]["net"]=="0.36"
    assert r["wallets"]["normal/channel"]["cash"]=="100.36"
    p=c.panel(tmp_path)
    assert not p["execution_authority"] and p["stats"]["entry_fresh"]==1
    assert p["wallets"]["normal/channel"]["closed"]==1
    assert p["wallets"]["normal/cash"]["closed"]==0
    assert p["stats"]["gaps"]==0


def test_no_book_below_minimum_cannot_free_inventory(tmp_path):
    source(tmp_path)
    with closing(sqlite3.connect(tmp_path/c.FILE)) as d:
        opened=c.setup(d,BAR+1)
        k,a=c.prepare(d,tmp_path,opened,*c.restore(d),NEXT+1)
        _,old=c.restore(d)
        r=c.finish(d,k,a,old,{M:book(NEXT+4)},{},NEXT+2,NEXT+5)
        wlt=r["wallets"]["normal/channel"]
        assert wlt["position"] is not None
        at=NEXT+950
        action=c.evaluate("normal/channel",wlt,dict(picks={}),{M:book(at+3,bid="0.80",ask="0.81")},at,at+4)
        assert action["action"]=="wait" and wlt["position"] and wlt["nav"] is None
        assert wlt["cash"]=="90.24" and wlt["closed"]==0


def test_fetch_only_after_persisting(tmp_path,monkeypatch):
    source(tmp_path)
    with closing(sqlite3.connect(tmp_path/c.FILE)) as d:
        opened=c.setup(d,BAR+1)
        now=[NEXT+1]
        monkeypatch.setattr(c,"time",SimpleNamespace(time=lambda:now[0]))
        def fetch(cat,m,held):
            assert m==M and not held
            with closing(sqlite3.connect(tmp_path/c.FILE)) as other:
                assert other.execute("select count(*) from plans").fetchone()==(1,)
                assert other.execute("select count(*) from results").fetchone()==(0,)
            now[0]+=2
            return book(now[0])
        monkeypatch.setattr(c.feed,"fetch",fetch)
        r=c.tick(d,tmp_path,None,SimpleNamespace(wait=lambda delay:False),opened)
        assert r["events"]["normal/channel"]["action"]=="buy"
