from contextlib import closing
import sqlite3
from types import SimpleNamespace
import pytest
from learning import limit_watch22 as a

BAR=1797890400
STOP=SimpleNamespace(wait=lambda s:False,is_set=lambda:False)
BTC=a.base.BTC


def test_recovery_full_path(tmp_path,monkeypatch):
    clock=[BAR+72]
    monkeypatch.setattr(a.time,"time",lambda:clock[0])
    def sample(sym):
        return dict(known=clock[0],ohlcv=[[BAR-300*(119-i),50000+i,50001+i,49999+i,50000+i,2] for i in range(120)])
    def book(catalog,symbols,cut,stop,errors):
        clock[0]=cut+3
        return {sym:dict(bid="50118",ask="50119",bid_size="2",ask_size="2",step=".00000001",minimum=".00006",
                min_quote=".5",bid_at=cut+1,ask_at=cut+1,received=cut+2) for sym in symbols},{}
    monkeypatch.setattr(a.capture,"candles",sample)
    monkeypatch.setattr(a,"quotes",book)
    parent=""
    def step(at):
        nonlocal parent
        clock[0]=at
        with closing(sqlite3.connect(tmp_path/a.FILE)) as db:
            a.setup(db)
            old,prior=a.restore(db)
            assert old==parent
            item=a.collect(None,STOP,old,prior)
            a.save(db,item)
            parent,saved=a.restore(db)
            assert len(parent)==64 and len(saved["events"])==44
            assert saved["wallets"]==item["wallets"]
            assert not a.collect(None,STOP,parent,saved)
            return saved
    x=step(BAR+72)
    assert x["events"]["normal/maker/passive"]["action"]=="reserve"
    assert x["events"]["normal/taker/passive"]["action"]=="buy"
    assert x["events"]["stress/taker/passive"]["action"]=="wait"
    def trades(sym,after,until):
        assert sym in a.base.SYMBOLS and until-after==35
        return dict(ok=True,rows=[[after+1,"50117","1","s",27]])
    monkeypatch.setattr(a.kraken_prints22,"read",trades)
    y=step(BAR+132)
    assert not y["decisions"]
    assert y["events"]["normal/maker/passive"]["action"]=="buy"
    assert y["wallets"]["normal/maker/passive"]["position"]["market"]==BTC
    assert a.panel(tmp_path)["windows"]==2
    monkeypatch.setattr(a,"quotes",lambda *args:({},{}))
    z=step(BAR+192)
    assert z["wallets"]["normal/maker/passive"]["equity"] is None
    assert z["wallets"]["normal/maker/passive"]["position"]
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db,db:
        db.execute("update observations set body=? where slot=(select max(slot) from observations)",(b"invalid",))
        with pytest.raises(ValueError):a.restore(db)
        db.execute("update cohort set code='changed'")
        with pytest.raises(ValueError):a.setup(db)


def test_incomplete_bars_no_candidates(tmp_path,monkeypatch):
    monkeypatch.setattr(a.time,"time",lambda:BAR+72)
    def unavailable(*args):
        raise ValueError("offline")
    monkeypatch.setattr(a.capture,"candles",unavailable)
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db:
        a.setup(db)
        x=a.collect(None,STOP,*a.restore(db))
        assert len(x["errors"])==4 and not x["decisions"]
        assert all(v["action"]=="wait" for v in x["events"].values())


def test_quotes_only_research_scope(monkeypatch):
    raw=dict(market_key="kraken:"+BTC,market_id=BTC,venue="kraken",quote="USD",base="BTC",
             quantity_step=".00000001",min_quantity=".00006",min_quote=".5",manual_available=True)
    def secondary(*args):raise OSError()
    monkeypatch.setattr(a.paired15.shadow_books,"fetch",secondary)
    sample=dict(bid="50118",ask="50119",bid_size="2",ask_size="2",step=".00000001",minimum=".00006",
                min_quote=".5",bid_at=BAR+1,ask_at=BAR+1,received=BAR+2)
    monkeypatch.setattr(a.capture,"quote",lambda *args:sample)
    monkeypatch.setattr(a.time,"time",lambda:BAR+3)
    errors={}
    b,p=a.quotes(SimpleNamespace(native_reference=lambda *_:raw),[BTC,"FAKE"],BAR,STOP,errors)
    assert b=={BTC:sample} and p[BTC]["source"]=="public_depth" and "FAKE" in errors
    assert not a.quotes(SimpleNamespace(native_reference=lambda *_:raw),[BTC],BAR+1,STOP,{})[0]


def test_no_nonpaper_worker(tmp_path):
    w=SimpleNamespace(engine=None,directory=tmp_path)
    a.launch(w)
    w.engine=SimpleNamespace(autonomous_paper=True)
    a.launch(w)
    assert not hasattr(w,"observer22")
