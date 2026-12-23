import sqlite3
from contextlib import closing
from threading import Event
from types import SimpleNamespace
import pytest
from learning import watcher21 as w
from test_selection21 import CUT, BAR, entry, books, choice


def source(root,corrupt=None):
    with closing(sqlite3.connect(root/w.paired.FILE)) as db,db:
        db.executescript(w.paired.SCHEMA)
        e=entry()
        if corrupt=="vote":e["votes"][0]=False
        if corrupt=="spent":e["spent"]="9.80"
        blob,digest=w.paired.pack(e)
        db.execute("""INSERT INTO paired15(market,bar,reread,currency,cycle,entered,due,entry,commitment)
          VALUES(?,?,?,?,?,?,?,?,?)""",("wrong" if corrupt=="market" else e["market"],BAR,
          int(corrupt=="reread"),"USD","1",e["at"],e["at"]+900,blob,"x" if corrupt=="digest" else digest))


@pytest.mark.parametrize("problem",["vote","spent","market","digest","reread"])
def test_first_receipt_only(tmp_path,problem):
    source(tmp_path,problem)
    assert not w.shortlist(tmp_path,CUT)["picks"]


def test_recover_exit_without_scanner(tmp_path,monkeypatch):
    source(tmp_path)
    clock=[CUT]
    monkeypatch.setattr(w.time,"time",lambda:clock[0])
    market=entry()["market"]
    responses=[True,False,True,True]
    def fake(c,k,h,ws=False):
        assert k==market
        if not responses[0]:raise OSError
        clock[0]+=2
        return books(choice(),clock[0],"10" if not h else "9.1","10.01")[market]
    monkeypatch.setattr(w,"fetch",fake)
    def tick(t,expect):
        with closing(sqlite3.connect(tmp_path/w.FILE)) as db:
            clock[0]=t
            w.setup(db)
            item=w.collect(tmp_path,None,SimpleNamespace(wait=lambda d:False),*w.restore(db))
            assert item["events"]["normal/continuation"]["action"]==expect
            w.save(db,item)
            assert not w.collect(tmp_path,None,Event(),*w.restore(db))
            responses.pop(0)
            return item["wallets"]["normal/continuation"]
    assert tick(CUT,"buy")["position"]
    assert tick(CUT+60,"wait")["nav"] is None
    # Next bar. No scanner database but still protect inventory.
    (tmp_path/w.paired.FILE).rename(tmp_path/"unavailable")
    assert tick(CUT+300,"trigger")["position"]["exit"]=="protection"
    sold=tick(CUT+360,"sell")
    assert sold["closed"]==1 and float(sold["realized"])<0
    assert w.panel(tmp_path)["windows"]==4
    with closing(sqlite3.connect(tmp_path/w.FILE)) as db,db:
        db.execute("UPDATE ticks SET payload=? WHERE slot=(SELECT MAX(slot) FROM ticks)",(b"bad",))
        with pytest.raises(ValueError):w.restore(db)


def test_only_one_decision_per_bar(tmp_path,monkeypatch):
    source(tmp_path)
    clock=[CUT]
    monkeypatch.setattr(w.time,"time",lambda:clock[0])
    def offline(*args,**kw):raise OSError()
    monkeypatch.setattr(w,"fetch",offline)
    with closing(sqlite3.connect(tmp_path/w.FILE)) as db:
        w.setup(db)
        stop=SimpleNamespace(wait=lambda x:False)
        a=w.collect(tmp_path,None,stop,*w.restore(db))
        w.save(db,a)
        assert a["decision"]["valid"]==1
        assert a["errors"][entry()["market"]]==["OSError","OSError"]
        clock[0]+=60
        b=w.collect(tmp_path,None,stop,*w.restore(db))
        assert b["decision"] is None and b["parent"] and b["last_selected"]==BAR
        db.execute("UPDATE cohort SET code='modified'")
        with pytest.raises(ValueError):w.setup(db)


def test_observer_off_by_default(tmp_path):
    node=SimpleNamespace(engine=None,directory=tmp_path)
    w.launch(node)
    node.engine=SimpleNamespace(autonomous_paper=True)
    w.launch(node)
    assert not hasattr(node,"observer21")
