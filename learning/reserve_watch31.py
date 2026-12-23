"""Observe the next distinct bar without new network requests or a second engine writer."""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
import sqlite3
import zlib
from learning import paired15 as pair, reserve31 as model
from learning.selection21 import require
from learning.watch_flow24 import read

FILE="reserve31.sqlite3"
SCHEMA="""
CREATE TABLE IF NOT EXISTS study(
 version TEXT PRIMARY KEY, code TEXT, opened REAL, checked REAL, scans INTEGER,
 examined INTEGER, eligible INTEGER, gaps INTEGER);
CREATE TABLE IF NOT EXISTS cases(
 market TEXT, bar INTEGER, due REAL NOT NULL, phase TEXT NOT NULL,
 plan BLOB NOT NULL, digest TEXT UNIQUE NOT NULL,
 fill BLOB, ticket TEXT, result BLOB, receipt TEXT,
 PRIMARY KEY(market,bar));
CREATE INDEX IF NOT EXISTS active31 ON cases(phase,due);
"""
BAD=(ValueError,KeyError,TypeError,ArithmeticError,IndexError,OverflowError,zlib.error)


def signature():
    return pair.pack({p.name:sha256(p.read_bytes()).hexdigest() for p in map(Path,(
        __file__,model.__file__,model.flow24.__file__,model.settle.__code__.co_filename,
        pair.__file__))})[1]


def setup(db,now):
    db.executescript(SCHEMA)
    code=signature()
    with db:
        db.execute("INSERT OR IGNORE INTO study VALUES(?,?,?,?,0,0,0,0)",(model.VERSION,code,now,now))
    require(db.execute("SELECT version,code FROM study").fetchall()==[(model.VERSION,code)],"code_change")


def record(db,src,now):
    opened,checked=db.execute("SELECT opened,checked FROM study").fetchone()
    require(now>=checked>=opened,"clock")
    if now==checked and db.execute("SELECT scans FROM study").fetchone()[0]:return
    bar=int(now//300)*300
    # Overlap the scans to allow for a late source commit. The primary key
    # fixes the first eligible decision even across restarts.
    rows=src.execute("""SELECT market,entered,commitment,entry FROM paired15
       WHERE entered>=? AND entered<=? AND bar=? AND currency='USDT' AND reread=0
       AND (market LIKE 'gate:%' OR market LIKE 'mexc:%') ORDER BY entered,market""",
       (max(opened,bar,now-40),now,bar)).fetchall()
    eligible=0
    for market,at,parent,body in rows:
        try:
            e=pair.unpack(body,parent)
            require((market,at,bar)==(e["market"],e["at"],e["bar"]),"identity")
            plan=model.signal(e,now)
        except BAD:
            continue
        eligible+=1
        if plan["targets"]:
            doc=dict(parent=parent,plan=plan)
            db.execute("""INSERT INTO cases(market,bar,due,phase,plan,digest)
                VALUES(?,?,?,'reserved',?,?) ON CONFLICT(market,bar) DO NOTHING""",
                (market,bar,bar+300,*pair.pack(doc)))
    db.execute("""UPDATE study SET checked=?, scans=scans+1, examined=examined+?,
                eligible=eligible+?, gaps=gaps+?""",(now,len(rows),eligible,int(now-checked>40)))


def finish(db,key,phase,parent,now,**fields):
    payload=dict(at=now,phase=phase,parent=parent,**fields)
    db.execute("UPDATE cases SET phase=?,result=?,receipt=? WHERE digest=?",
               (phase,*pair.pack(payload),key))


def advance(db,src,row,now):
    market,bar,phase,blob,key,raw,ticket=row
    doc=pair.unpack(blob,key)
    plan=doc["plan"]
    require((market,bar)==(plan["market"],plan["bar"]) and plan["at"]<=now,"plan")
    row2=src.execute("""SELECT entered,entry,commitment FROM paired15
        WHERE market=? AND bar=? AND reread=0 AND currency='USDT'""",(market,bar+300)).fetchone()
    if phase=="reserved":
        if not row2 or row2[0]>now:
            if now>plan["at"]+300:
                finish(db,key,"no_book",key,now)
            return
        at,body,parent=row2
        e=pair.unpack(body,parent)
        require(at==e["at"],"entry_time")
        if e["frozen_at"]>now:return
        # Never reconstruct a prospective fill from a missed processing window.
        if now-at>40:
            finish(db,key,"missed",key,now,source=parent)
            return
        try:
            fills=model.enter(plan,e)
        except BAD as exc:
            finish(db,key,"rejected",key,now,source=parent,
                   reason=str(exc)[:40] if isinstance(exc,ValueError) else "invalid")
            return
        if not fills:
            finish(db,key,"rejected",key,now,source=parent,reason="net_margin")
            return
        entry=dict(at=now,parent=key,source=parent,fills=fills)
        db.execute("UPDATE cases SET phase='open',due=?,fill=?,ticket=? WHERE digest=?",
                   (at+900,*pair.pack(entry),key))
        return
    entry=pair.unpack(raw,ticket)
    require(entry["parent"]==key and entry["at"]<=now,"ticket")
    if not row2:
        finish(db,key,"missing",ticket,now,reason="source_lost")
        return
    at,body,parent=row2
    require(entry["source"]==parent,"parent")
    e=pair.unpack(body,parent)
    require(at==e["at"] and entry["fills"]==model.enter(plan,e),"entry_replay")
    measured,outcome,digest=src.execute("""SELECT measured,outcome,digest FROM paired15
        WHERE market=? AND bar=? AND reread=0""",(market,bar+300)).fetchone()
    if measured is None or measured>now:
        if now>at+900+pair.MAX_LAG:
            finish(db,key,"missing",ticket,now,reason="unpriced")
        return
    try:
        out=pair.unpack(outcome,digest)
        require(measured==out["at"] and entry["at"]<measured,"timestamp")
        net={m:model.exit_net(fill,e,out,m) for m,fill in entry["fills"].items()}
    except BAD:
        finish(db,key,"missing",ticket,now,reason="invalid_exit")
        return
    finish(db,key,"priced",ticket,now,source=digest,net=net)


def tick(root,now):
    if not (Path(root)/"entry-guard19-start.json").is_file():return
    with closing(read(root,pair.FILE)) as src,closing(sqlite3.connect(Path(root)/FILE,timeout=.3)) as db:
        setup(db,now)
        with db:
            record(db,src,now)
            due=db.execute("""SELECT market,bar,phase,plan,digest,fill,ticket FROM cases
                WHERE phase IN ('reserved','open') AND due<=? ORDER BY due,market LIMIT 128""",
                (now,)).fetchall()
            for row in due:
                try:
                    advance(db,src,row,now)
                except BAD:
                    # Quarantine corruption without freeing a position as a profit.
                    finish(db,row[4],"invalid",row[6] or row[4],now)


def panel(root):
    if not (Path(root)/FILE).is_file():return {}
    with closing(read(root,FILE)) as db:
        db.execute("BEGIN")
        version,opened,checked,scans,examined,eligible,gaps=db.execute(
            "SELECT version,opened,checked,scans,examined,eligible,gaps FROM study").fetchone()
        phases=dict(db.execute("SELECT phase,count(*) FROM cases GROUP BY phase"))
        rows=db.execute("""SELECT digest,fill,ticket,result,receipt FROM cases
             WHERE phase='priced' ORDER BY bar DESC,market LIMIT 256""").fetchall()
    counts={}
    for digest,raw,ticket,body,receipt in rows:
        entry=pair.unpack(raw,ticket)
        out=pair.unpack(body,receipt)
        require(entry["parent"]==digest and out["parent"]==ticket and out["phase"]=="priced","receipt")
        for mode,net in out["net"].items():
            for arm in entry["fills"][mode]["arms"]:
                m=counts.setdefault(mode+"/"+arm,dict(cases=0,positive=0,net_sum_usdt="0"))
                m["cases"]+=1
                m["positive"]+=int(D(net)>0)
                m["net_sum_usdt"]=str(D(m["net_sum_usdt"])+D(net))
    return dict(version=version,opened=opened,checked=checked,scans=scans,
                scans_with_overlap=dict(examined=examined,eligible=eligible),gaps=gaps,
                phases=phases,latest_priced=len(rows),overlapping_cases=counts,
                execution_authority=False,portfolio_return=None)
