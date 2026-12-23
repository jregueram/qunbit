"""Only synthetic Maker22 observations. No other journal or external API."""
from contextlib import closing
import json
import sqlite3
import pytest
from learning import osc_watch24 as a

BAR=1797890400
SYMBOLS=a.source.base.SYMBOLS


def sample(bar=BAR,flat=False):
    rows=[]
    for i in range(120):
        price=100 if flat else 100+i
        rows.append([bar-(119-i)*300,price,price+1,price-1,price,10])
    return dict(ohlcv=rows,known=bar+75.)


def obs(bar=BAR):
    return dict(slot=bar//60+1,bar=bar,version=a.source.VERSION,at=bar+72.,
                cut=bar+78.,end=bar+80.,parent="",
                samples={sym:sample(bar) for sym in SYMBOLS})


def write(root,item):
    with closing(sqlite3.connect(root/a.source.FILE)) as db:
        a.source.setup(db)
        with db:
            db.execute("UPDATE cohort SET opened=?", (BAR-600,))
        a.source.save(db,item)
        return db.execute("SELECT digest FROM observations ORDER BY slot DESC LIMIT 1").fetchone()[0]


def test_prospective_only_and_recovery(tmp_path):
    assert not a.panel(tmp_path)["ticks"]
    assert not (tmp_path/a.FILE).exists()
    prior=write(tmp_path,obs())
    assert not a.tick(tmp_path,BAR+85)
    assert a.panel(tmp_path)["status"]=="before_start"
    x=obs(BAR+300)
    x["parent"]=prior
    sha=write(tmp_path,x)
    before=(tmp_path/a.source.FILE).read_bytes()
    assert a.tick(tmp_path,BAR+400)
    assert not a.tick(tmp_path,BAR+400)
    assert not a.tick(tmp_path,BAR+420)
    assert not a.tick(tmp_path,BAR+399)
    view=a.panel(tmp_path)
    assert view["current"] and view["status"]=="ready" and view["ticks"]==1 and view["valid"]==12
    assert view["bar"]==BAR+300 and view["at"]==BAR+400 and view["checked"]==BAR+420
    assert not view["execution_authority"]
    assert set(view["signals"])==set(SYMBOLS)
    for symbol in SYMBOLS:
        assert view["signals"][symbol]==a.osc.decide(sample(BAR+300)["ohlcv"],BAR+300,300,symbol)
    json.dumps(view,allow_nan=False)
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db:
        digest,body=db.execute("SELECT digest,body FROM signals").fetchone()
        record=a.source.paired15.unpack(body,digest)
        assert record["source_digest"]==sha
        assert record["samples_digest"]==a.source.base.digest(x["samples"])
    assert (tmp_path/a.source.FILE).read_bytes()==before
    y=obs(BAR+600)
    y["parent"]=sha
    write(tmp_path,y)
    assert a.tick(tmp_path,BAR+690)
    assert a.panel(tmp_path)["ticks"]==2


def test_skips_marks_but_recovers_samples_from_current_bar(tmp_path):
    assert not a.tick(tmp_path,BAR)
    assert a.panel(tmp_path)["status"]=="missing_source"
    x=obs()
    sha=write(tmp_path,x)
    write(tmp_path,dict(x,slot=x["slot"]+1,at=BAR+132.,cut=BAR+133.,end=BAR+134.,samples={},parent=sha))
    assert a.tick(tmp_path,BAR+150)
    assert not a.tick(tmp_path,BAR+315)
    assert a.panel(tmp_path)["status"]=="waiting_bar"
    assert not a.panel(tmp_path)["current"]
    assert not a.tick(tmp_path,BAR+490)
    assert a.panel(tmp_path)["status"]=="missing_bar"
    assert a.panel(tmp_path)["ticks"]==1


@pytest.mark.parametrize("kind,expected",[
    ("gap","invalid_candle"),("partial","incomplete_samples"),("empty","history_length"),
    ("invalid","invalid_candle"),("unknown","source_identity"),("future","source_time"),
    ("late_sample","sample_time"),("wrong_bar","source_identity"),("wrong_slot","waiting_source"),
    ("digest","source_digest"),("chain","source_chain"),("future_bar","invalid_candle"),
    ("source_version","source_version")])
def test_invalid_source(tmp_path,kind,expected):
    assert not a.tick(tmp_path,BAR)
    item=obs()
    x=item["samples"][SYMBOLS[0]]
    if kind=="gap":x["ohlcv"][10][0]+=300
    if kind=="partial":del item["samples"][SYMBOLS[1]]
    if kind=="empty":x["ohlcv"]=[]
    if kind=="invalid":x["ohlcv"][-1][-1]=-1
    if kind=="unknown":item["version"]="maker99"
    if kind=="future":item["end"]=BAR+101
    if kind=="late_sample":x["known"]=BAR+80
    if kind=="wrong_bar":item["bar"]+=300
    if kind=="wrong_slot":item["slot"]+=1
    if kind=="chain":item["parent"]="b"*64
    if kind=="future_bar":x["ohlcv"][-1][0]+=300
    write(tmp_path,item)
    with closing(sqlite3.connect(tmp_path/a.source.FILE)) as db,db:
        if kind=="digest":db.execute("UPDATE observations SET digest='mismatch'")
        if kind=="source_version":db.execute("UPDATE cohort SET code='changed'")
    assert not a.tick(tmp_path,BAR+100)
    state=a.panel(tmp_path)
    assert state["status"]==expected and state["ticks"]==0 and state["signals"]=={}


def test_undefined_indicator_and_value_error(tmp_path,monkeypatch):
    assert not a.tick(tmp_path,BAR)
    x=obs()
    x["samples"][SYMBOLS[0]]=sample(flat=True)
    write(tmp_path,x)
    def fail(*args):
        raise ValueError("variable context must not escape")
    with monkeypatch.context() as m:
        m.setattr(a.osc,"decide",fail)
        assert not a.tick(tmp_path,BAR+100)
    assert a.panel(tmp_path)["status"]=="indicator_error"
    assert a.tick(tmp_path,BAR+110)
    s=a.panel(tmp_path)
    assert s["valid"]==9
    assert all(not v["valid"] and not v["buy"] and not v["exit"]
               for v in s["signals"][SYMBOLS[0]].values())


def test_corrupt_result_not_exposed(tmp_path):
    a.tick(tmp_path,BAR)
    write(tmp_path,obs())
    assert a.tick(tmp_path,BAR+100)
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db,db:
        db.execute("UPDATE signals SET body=?", (b"broken",))
    result=a.panel(tmp_path)
    assert result["status"]=="unavailable" and not result["signals"]


def test_cohort_is_not_restarted_on_code_change(tmp_path):
    a.tick(tmp_path,BAR)
    write(tmp_path,obs())
    assert a.tick(tmp_path,BAR+100)
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db,db:
        db.execute("UPDATE cohort SET code='other'")
    assert not a.tick(tmp_path,BAR+150)
    assert not a.panel(tmp_path)["signals"]
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db:
        assert db.execute("SELECT count(*) FROM signals").fetchone()==(1,)
        assert db.execute("SELECT checked FROM health").fetchone()==(BAR+100,)


def test_replaced_source_never_replaces_result(tmp_path):
    a.tick(tmp_path,BAR)
    record=obs()
    original=write(tmp_path,record)
    assert a.tick(tmp_path,BAR+95)
    record["samples"][SYMBOLS[0]]=sample(flat=True)
    payload,sha=a.source.paired15.pack(record)
    with closing(sqlite3.connect(tmp_path/a.source.FILE)) as db,db:
        db.execute("UPDATE observations SET digest=?,body=?",(sha,payload))
    assert not a.tick(tmp_path,BAR+100)
    panel=a.panel(tmp_path)
    assert panel["status"]=="source_changed" and not panel["current"]
    with closing(sqlite3.connect(tmp_path/a.FILE)) as db:
        assert db.execute("SELECT source_digest FROM signals").fetchall()==[(original,)]


def test_simultaneous_attempts_deduplicate(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    a.tick(tmp_path,BAR)
    write(tmp_path,obs())
    with ThreadPoolExecutor(max_workers=2) as pool:
        done=list(pool.map(lambda _:a.tick(tmp_path,BAR+100),range(2)))
    assert sorted(done)==[False,True]
    assert a.panel(tmp_path)["ticks"]==1
