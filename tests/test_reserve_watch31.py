"""Isolated journals, no server, network or production holdings."""
from contextlib import closing
import sqlite3
import pytest
from learning import reserve_watch31 as w, paired15 as p
from tests.test_reserve31 import BAR, NOW, record, observed


def put(root,entry):
    with closing(sqlite3.connect(root/p.FILE)) as src,src:
        src.executescript(p.SCHEMA)
        src.execute("""INSERT INTO paired15(market,bar,reread,currency,cycle,entered,due,entry,commitment)
            VALUES(?,?,0,'USDT','test',?,?,?,?)""",
            (entry["market"],entry["bar"],entry["at"],entry["at"]+900,*p.pack(entry)))


def journal(root):
    (root/"entry-guard19-start.json").touch()
    put(root,record())
    w.tick(root,BAR+1)
    w.tick(root,NOW)
    w.tick(root,NOW+10)
    assert w.panel(root)["phases"]=={"reserved":1}
    e=record(BAR+300)
    put(root,e)
    return e


def test_observe_after_commitment_and_restart(tmp_path):
    e=journal(tmp_path)
    w.tick(tmp_path,BAR+300)
    assert w.panel(tmp_path)["phases"]=={"reserved":1}
    w.tick(tmp_path,BAR+312)
    out=observed(e)
    with closing(sqlite3.connect(tmp_path/p.FILE)) as src,src:
        src.execute("UPDATE paired15 SET measured=?,outcome=?,digest=? WHERE bar=?",
                    (out["at"],*p.pack(out),e["bar"]))
    w.tick(tmp_path,out["at"]-1)
    assert w.panel(tmp_path)["phases"]["open"]==1
    w.tick(tmp_path,out["at"]+1)
    w.tick(tmp_path,out["at"]+2)
    stats=w.panel(tmp_path)
    assert stats["phases"]["priced"]==stats["latest_priced"]==1
    assert stats["portfolio_return"] is None and stats["execution_authority"] is False
    assert stats["overlapping_cases"]["normal/distributed"]["net_sum_usdt"]=="0.85"
    assert stats["overlapping_cases"]["stress/momentum"]["net_sum_usdt"]=="0.74"
    with pytest.raises(ValueError,match="clock"):w.tick(tmp_path,BAR)


@pytest.mark.parametrize("scenario",["missed","missing","invalid","rejected","no_book"])
def test_missing_or_tampered_is_never_cash(tmp_path,scenario):
    e=journal(tmp_path)
    if scenario=="no_book":
        with closing(sqlite3.connect(tmp_path/p.FILE)) as src,src:
            src.execute("DELETE FROM paired15 WHERE bar=?",(e["bar"],))
    if scenario=="rejected":
        e["quote"]["bid_size"]="0.1"
        with closing(sqlite3.connect(tmp_path/p.FILE)) as src,src:
            src.execute("UPDATE paired15 SET entry=?,commitment=? WHERE bar=?",(*p.pack(e),e["bar"]))
    w.tick(tmp_path,BAR+(360 if scenario=="missed" else 314))
    if scenario=="invalid":
        with closing(sqlite3.connect(tmp_path/w.FILE)) as db,db:
            item=p.unpack(*db.execute("SELECT fill,ticket FROM cases WHERE phase='open'").fetchone())
            item["fills"]["normal"]["paid"]="0.01"
            db.execute("UPDATE cases SET fill=?,ticket=? WHERE phase='open'",p.pack(item))
    w.tick(tmp_path,e["at"]+1030)
    assert w.panel(tmp_path)["phases"][scenario]>=1
    assert w.panel(tmp_path)["overlapping_cases"]=={}


def test_unarmed_and_wrong_code(tmp_path):
    w.tick(tmp_path,NOW)
    assert not (tmp_path/w.FILE).exists()
    journal(tmp_path)
    with closing(sqlite3.connect(tmp_path/w.FILE)) as db,db:
        db.execute("UPDATE study SET code='unexpected'")
    with pytest.raises(ValueError,match="code_change"):w.tick(tmp_path,NOW+20)
