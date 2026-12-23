from contextlib import closing
from threading import Event,current_thread
from types import SimpleNamespace
import sqlite3
import pytest
from learning import watch_flow24 as w, share24
from learning.hybrid_tournament_v93 import Tournament
from learning.timed_probes import observe
from test_flow24 import entry,books,CUT,M,T,KEY
from tests.test_paired15 import snapshot
from tests.test_shadow_books import ROW,fake,books as kraken


def seed(root,at=CUT-1,damage=False):
    e=dict(entry(),at=at,frozen_at=at)
    raw,digest=w.paired.pack(e)
    with closing(sqlite3.connect(root/w.paired.FILE)) as d,d:
        d.executescript(w.paired.SCHEMA)
        d.execute("""insert into paired15(market,bar,reread,currency,cycle,entered,due,entry,commitment)
                  values(?,?,0,'USDT','1',?,?,?,?)""",(M,T,at,at+900,raw,'bad' if damage else digest))


@pytest.fixture
def env(monkeypatch,tmp_path):
    clock=[T]
    monkeypatch.setattr(w.time,"time",lambda:clock[0])
    with closing(sqlite3.connect(tmp_path/w.FILE)) as d:
        w.setup(d)
        def fetch(c,m,h):
            assert d.execute("select count(*) from plans").fetchone()[0]>d.execute(
                "select count(*) from results").fetchone()[0]
            assert m==M
            r=books(clock[0],bid="9.46" if h else "9.99")[m]
            clock[0]+=1
            return r
        monkeypatch.setattr(w,"fetch",fetch)
        def tick(at):
            clock[0]=at
            return w.tick(d,tmp_path,None,SimpleNamespace(wait=lambda x:False,is_set=lambda:False))
        yield d,tick,clock


def test_restart_exit_and_damage(tmp_path,env):
    db,tick,clock=env
    seed(tmp_path)
    a=tick(CUT)
    assert a["events"][KEY]["action"]=="buy"
    assert tick(CUT+2) is None
    w.setup(db)
    assert tick(CUT+20)["events"][KEY]["action"]=="trigger"
    with closing(w.read(tmp_path)) as d:
        assert w.restore(d)[1]["wallets"][KEY]["position"]["exit"]=="protection"
    assert tick(CUT+40)["events"][KEY]["action"]=="sell"
    assert w.panel(tmp_path)["wallets"][KEY]["closed"]==1
    with db:db.execute("update results set digest='x' where slot=(select max(slot) from results)")
    with pytest.raises(ValueError):w.restore(db)


def test_crash_after_plan_no_stale_execution(tmp_path,env):
    db,tick,clock=env
    seed(tmp_path)
    h,r=w.restore(db)
    w.prepare(db,tmp_path,h,r,CUT)
    w.setup(db)
    a=tick(CUT+60)
    assert a["events"][KEY]["reason"]=="expired" and not a["wallets"][KEY]["position"]
    assert tick(CUT+61)["events"][KEY]["reason"]=="flat"


def test_no_substitution_in_bar(tmp_path,env,monkeypatch):
    db,tick,clock=env
    seed(tmp_path)
    monkeypatch.setattr(w,"fetch",lambda *args:None)
    a=tick(CUT)
    assert a["events"][KEY]["action"]=="wait"
    monkeypatch.setattr(w,"scan",lambda *args:dict(chosen={"stair":w.f.signal(entry(),"x",CUT)}))
    assert tick(CUT+20)["events"][KEY]["reason"]=="flat"


def test_corrupt_entry(tmp_path,env):
    seed(tmp_path,damage=True)
    assert env[1](CUT)["events"][KEY]["action"]=="wait"
    assert w.scan(tmp_path,T,CUT)["valid"]==0


def test_no_scan_does_not_block_sale(tmp_path,env,monkeypatch):
    seed(tmp_path)
    tick=env[1]
    tick(CUT)
    def bad(*a):raise sqlite3.OperationalError()
    monkeypatch.setattr(w,"scan",bad)
    assert tick(CUT+905)["events"][KEY]["reason"]=="timeout"


def test_no_mislabelled_stock_or_venue():
    row=dict(market_key=M,market_id="ALPHA_USDT",venue="gate",base="ALPHA",quote="USDT",
             manual_available=True,name="Alpha xStock",asset_class="crypto")
    c=SimpleNamespace(lookup=lambda *a:row)
    with pytest.raises(ValueError,match="class"):w.fetch(c,M,False)
    row["venue"]="other"
    with pytest.raises(ValueError,match="catalog"):w.fetch(c,M,True)


def test_shared_only_extra_books_to_parent(tmp_path):
    s=share24.Shared()
    reader=SimpleNamespace(universe=SimpleNamespace(native_reference=lambda *a:ROW),next_snapshot=0)
    s.reset((current_thread(),))
    fx=dict(ROW,base="USDT",market_key="kraken:USDTZUSD",market_id="USDTZUSD")
    def send(table):
        assert len(table)==2
        return kraken.receive(fake(12908),{"X/USD":ROW},lambda:12908)
    with closing(Tournament(tmp_path).connect()) as db,db:
        observe(db,snapshot())
        s.coordinate(db,reader,12908)
        assert not s.fetch({"USDT/USD":fx},send,clock=lambda:12908)
        assert not db.execute("select measured from paired15").fetchone()[0]
        s.coordinate(db,reader,12909)
        assert db.execute("select measured from paired15").fetchone()[0]==12908
        assert s.counts["matched"]==1 and reader.next_snapshot>12909
        reader.next_snapshot=0
        s.coordinate(db,reader,12980)
        assert reader.next_snapshot==0


def test_isolation_and_expiry():
    s=share24.Shared()
    s.reset((current_thread(),))
    s.pending=[ROW]
    s.scanned=100
    assert s.fetch({},lambda table:list(table),clock=lambda:115)==[]
    s.reset(())
    assert s.fetch({"x":ROW},lambda table:list(table))==["x"]


def test_disabled_without_marker_or_autonomy(tmp_path):
    worker=SimpleNamespace(directory=tmp_path,engine=SimpleNamespace(autonomous_paper=True))
    w.launch(worker)
    assert not hasattr(worker,"observer24")
    worker.engine.autonomous_paper=False
    (tmp_path/'entry-guard19-start.json').touch()
    w.launch(worker)
    assert not hasattr(worker,"observer24") and not w.panel(tmp_path)
