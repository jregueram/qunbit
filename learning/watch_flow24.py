"""Crash-recoverable shadow decisions on the ZBook. Only writes flow24.sqlite3."""
from contextlib import closing
from hashlib import sha256
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
import zlib

from learning import flow24 as f, paired15 as paired, selection21
from learning.flow24 import require

FILE="flow24.sqlite3"
PERIOD=20
LOG=logging.getLogger(__name__)
SCHEMA="""
CREATE TABLE IF NOT EXISTS cohort(version TEXT PRIMARY KEY,opened REAL,code TEXT);
CREATE TABLE IF NOT EXISTS plans(slot INTEGER PRIMARY KEY,parent TEXT UNIQUE NOT NULL,
                    digest TEXT UNIQUE NOT NULL,body BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS results(slot INTEGER PRIMARY KEY,plan TEXT UNIQUE NOT NULL,
                    digest TEXT UNIQUE NOT NULL,body BLOB NOT NULL);
"""


def signature():
    return paired.pack({Path(p).name:sha256(Path(p).read_bytes()).hexdigest()
                        for p in (__file__,f.__file__,paired.__file__,selection21.__file__)})[1]


def setup(db):
    db.executescript(SCHEMA)
    sig=signature()
    with db:
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)",(f.VERSION,time.time(),sig))
    require(db.execute("SELECT version,code FROM cohort").fetchall()==[(f.VERSION,sig)],"version")


def read(root,name=FILE):
    path=(Path(root)/name).resolve()
    return sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.4)


def scan(root,start,now):
    bar=int(now//300)*300
    with closing(read(root,paired.FILE)) as db:
        rows=db.execute("""SELECT market,entered,entry,commitment FROM paired15
              WHERE entered>? AND entered<=? AND bar=? AND currency='USDT' AND reread=0
              AND (market LIKE 'gate:%' OR market LIKE 'mexc:%') ORDER BY entered,market""",
              (max(start,now-40),now,bar)).fetchall()
    valid=[]
    for market,at,blob,parent in rows:
        try:
            e=paired.unpack(blob,parent)
            require(e["market"]==market and e["at"]==at and at<=e["frozen_at"]<=min(at+10,now)
                    and all(b[2]<=at for b in e["closed_bars"]),"identity")
            valid.append(dict(f.signal(e,parent,now),observed=at))
        except (ArithmeticError,KeyError,TypeError,ValueError,IndexError,zlib.error):
            continue
    return dict(chosen=f.choose(valid,now),examined=len(rows),valid=len(valid),
                sources=[r[3] for r in rows])


def restore(db):
    row=db.execute("SELECT slot,plan,body,digest FROM results ORDER BY slot DESC LIMIT 1").fetchone()
    if not row:
        require(db.execute("select count(*) from plans").fetchone()[0]<=1,"missing_result")
        opened=db.execute("SELECT opened FROM cohort").fetchone()[0]
        return "",dict(slot=-1,at=opened,used={},wallets={k:f.wallet() for k in f.KEYS})
    slot,plan,blob,digest=row
    r=paired.unpack(blob,digest)
    prev=db.execute("SELECT digest FROM results WHERE slot<? ORDER BY slot DESC LIMIT 1",(slot,)).fetchone()
    s,parent,p,body=db.execute("SELECT slot,parent,digest,body FROM plans WHERE slot=?",(slot,)).fetchone()
    a=paired.unpack(body,p)
    require(a["parent"]==parent==(prev[0] if prev else "") and plan==p==r["plan"]
            and r["slot"]==s==a["slot"]==slot and r["version"]==a["version"]==f.VERSION
            and set(r["wallets"])==set(f.KEYS),"broken_link")
    return digest,r


def prepare(db,root,head,previous,now):
    pending=db.execute("SELECT slot,parent,digest,body FROM plans WHERE slot>? ORDER BY slot",
                       (previous["slot"],)).fetchall()
    if pending:
        require(len(pending)==1,"multiple_plans")
        slot,parent,p,blob=pending[0]
        a=paired.unpack(blob,p)
        require(a["parent"]==parent==head and slot==a["slot"] and a["version"]==f.VERSION,"pending")
        return p,a
    slot=int(now//PERIOD)
    if slot<=previous["slot"]:return None
    bar=int(now//300)*300
    try:
        scan_result=scan(root,previous["at"],now)
    except (sqlite3.Error,OSError):
        scan_result=dict(chosen={},examined=0,valid=0,sources=[],scanner_unavailable=True)
    used=dict(previous["used"])
    picks={}
    orders={}
    for w in previous["wallets"].values():
        if w["position"]:
            order=w["position"]["rules"]
            orders[order["market"]]=True
    held=sorted(orders)
    for key,w in previous["wallets"].items():
        candidate=scan_result["chosen"].get(key.split("/")[1])
        if not candidate or w["position"] or w["paused"] or used.get(key)==bar:continue
        used[key]=bar
        picks[key]=candidate
        orders[candidate["rules"]["market"]]=True
    a=dict(version=f.VERSION,parent=head,slot=slot,at=now,used=used,picks=picks,
           scan=scan_result,held=held,markets=held+sorted(set(orders)-set(held)))
    blob,p=paired.pack(a)
    with db:
        db.execute("INSERT INTO plans VALUES(?,?,?,?)",(slot,head,p,blob))
    return p,a


def fetch(catalog,market,held):
    row=catalog.lookup(market,time.time())
    if held and not (row and row.get("manual_available")):
        row=catalog.native_reference(market,time.time())
    require(row and row.get("manual_available") and row["market_key"]==market
            and market==row["venue"]+":"+row["market_id"] and row["quote"]=="USDT"
            and row["venue"] in ("gate","mexc"),"catalog")
    if not held:
        require(row.get("asset_class")=="crypto" and not re.search(
            r"xstock|tokenized|\betf\b|leveraged|shares|\bstock\b",row.get("name") or "",re.I),"class")
    key,ccy,base,q,rules,at,source=paired.fetch_one(row)
    require(key==market and ccy=="USDT" and base==row["base"],"identity")
    return dict(market=market,currency=ccy,base=base,at=at,quote=q,
                rules={k:str(v) for k,v in rules.items()},source=source)


def apply(a,wallets,books,cut,end):
    events={}
    for key,w in wallets.items():
        pick=a["picks"].get(key)
        if not w["position"] and pick and not 0<=end-pick["observed"]<=40:
            events[key]=dict(action="wait",reason="expired")
            w["missed"]+=1
        else:
            events[key]=f.step(w,key,pick,books,cut,end)
    return events


def tick(db,root,catalog,stop):
    head,previous=restore(db)
    pending=prepare(db,root,head,previous,time.time())
    if pending is None:return
    p,a=pending
    cut=time.time()
    require(cut>=a["at"],"clock")
    books={}
    errors={}
    for market in a["markets"]:
        if time.time()-a["at"]>16 or stop.is_set():
            errors[market]="expired"
            continue
        if stop.wait(.35):return
        try:
            books[market]=fetch(catalog,market,market in a["held"])
        except Exception as exc:
            errors[market]=type(exc).__name__
    end=time.time()
    require(end>=cut,"clock")
    wallets=previous["wallets"]
    events=apply(a,wallets,books,cut,end)
    r=dict(version=f.VERSION,slot=a["slot"],at=a["at"],plan=p,cut=cut,end=end,used=a["used"],
           wallets=wallets,events=events,books=books,errors=errors)
    blob,digest=paired.pack(r)
    with db:
        db.execute("INSERT INTO results VALUES(?,?,?,?)",(r["slot"],p,digest,blob))
    return r


def run(root,catalog,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=2)) as db:
        setup(db)
        while not stop.is_set():
            try:
                tick(db,root,catalog,stop)
            except Exception as exc:
                LOG.warning("Flow24 observation unavailable %s",type(exc).__name__)
            try:
                from learning import osc_watch24
                osc_watch24.tick(root,time.time())
            except Exception as exc:
                LOG.warning("Oscillator observation unavailable %s",type(exc).__name__)
            stop.wait(max(1,PERIOD-time.time()%PERIOD))


def launch(worker):
    if not getattr(worker.engine,"autonomous_paper",False):return
    root=Path(worker.directory)
    if not (root/"entry-guard19-start.json").is_file():return
    worker.observer24=threading.Thread(target=run,args=(root,worker.engine.universe,worker.stop),
                                       name="flow24",daemon=True)
    worker.observer24.start()


def panel(root):
    if not (Path(root)/FILE).is_file():return {}
    with closing(read(root)) as db:
        head,r=restore(db)
        if not head:return {}
        opened=db.execute("SELECT opened FROM cohort").fetchone()[0]
        count=db.execute("SELECT count(*) FROM results").fetchone()[0]
    return dict(version=f.VERSION,at=r["end"],opened=opened,execution_authority=False,
                ticks=count,initial=f.INITIAL,
                wallets={key:{k:w[k] for k in ("closed","wins","nav","realized","paused","missed","drawdown")}
                         | {"held":bool(w["position"])} for key,w in r["wallets"].items()})
