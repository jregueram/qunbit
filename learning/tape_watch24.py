"""Incremental public-market specialist. Sole writer of a separate research journal."""
from contextlib import closing
from decimal import Decimal as D, ROUND_FLOOR
import logging
from pathlib import Path
import sqlite3
import threading
import time

from learning import paired15 as pair, sleeve19 as base, kraken_prints22 as prints, tape24 as model
from learning.selection21 import require
from learning.watch_flow24 import read

LOG=logging.getLogger(__name__)
FILE="tape24.sqlite3"
SYMBOL=base.BTC
SCHEMA="""
CREATE TABLE IF NOT EXISTS forecasts(
 minute INTEGER PRIMARY KEY, at REAL NOT NULL, status TEXT NOT NULL,
 payload BLOB NOT NULL, digest TEXT NOT NULL UNIQUE,
 label BLOB, receipt TEXT);
CREATE INDEX IF NOT EXISTS waiting ON forecasts(minute) WHERE status='waiting';
CREATE TABLE IF NOT EXISTS learner(id INTEGER PRIMARY KEY CHECK(id=1), body BLOB, digest TEXT);
"""


def setup(db):
    db.executescript(SCHEMA)
    with db:
        db.execute("INSERT OR IGNORE INTO learner VALUES(1,?,?)",pair.pack(model.state()))


def state(db):
    s=pair.unpack(*db.execute("SELECT body,digest FROM learner").fetchone())
    require(s["version"]==model.VERSION,"version")
    return s


def forecast(db,minute,raw,at):
    require(minute%60==0 and minute<=at<minute+60,"window")
    data=dict(symbol=SYMBOL,minute=minute,at=at,version=model.VERSION)
    status="unavailable"
    if raw.get("ok") is True:
        try:
            x=model.features(raw["rows"],minute-55,minute-10)
        except (TypeError,ValueError,ArithmeticError,KeyError):
            data["reason"]="insufficient_trades"
        else:
            s=state(db)
            data.update(rows=raw["rows"],x=x,model=pair.pack(s)[1],n=s["n"],
                        prob=model.forecast(s,x),control=model.baseline(s))
            status="waiting"
    else:
        data["reason"]=raw.get("reason")
    with db:
        db.execute("INSERT INTO forecasts(minute,at,status,payload,digest) VALUES(?,?,?,?,?)",
                   (minute,at,status,*pair.pack(data)))


def markets(root,now):
    from learning import limit_watch22
    with closing(read(root,limit_watch22.FILE)) as db:
        rows=db.execute("SELECT slot,body,digest FROM observations WHERE slot>=? ORDER BY slot",
                        (int((now-660)//60),)).fetchall()
    items=[]
    for slot,blob,digest in rows:
        obs=pair.unpack(blob,digest)
        require(obs["version"]==limit_watch22.VERSION and obs["slot"]==slot,"market_version")
        b=obs["books"].get(SYMBOL)
        if not b or not obs["cut"]<=obs["end"]<=now or not base.good(b,obs["cut"],obs["end"]):continue
        r=obs["proofs"][SYMBOL]
        if r["source"]==pair.shadow_books.SOURCE:
            q={k:b[k] for k in ("bid","ask","bid_size","ask_size","bid_at","ask_at")}
            q.update(received_at=b["received"],l2_proof=r["proof"])
            pair.shadow_books.verify(dict(market="kraken:"+SYMBOL,base=r["asset"],currency="USD"),
                                     q,b["received"])
        else:
            require(r["source"]=="public_depth","market_source")
        items.append(dict(book=b,at=obs["end"],digest=digest))
    return items


def outcome(data,items,now):
    def first(start):
        return next((r for r in items if start<r["at"]<=min(start+120,now)
                     and base.good(r["book"],start,r["at"])),None)
    a=first(data["at"])
    if a is None:
        return None if now<=data["at"]+120 else dict(reason="no_entry")
    b=a["book"]
    policy=base.POLICIES[0]
    step=D(b["step"])
    qty=(D("9.70")/D(b["ask"])/step).to_integral_value(rounding=ROUND_FLOOR)*step
    paid,_=base.settlement(b,qty,"buy",policy)
    mark,_=base.settlement(b,qty,"sell",policy)
    require(0<paid<=10 and mark>paid*D(".97") and D(b["ask"])<=D(b["bid"])*D("1.002"),"risk")
    due=a["at"]+300
    z=first(due)
    if z is None:
        return None if now<=due+120 else dict(reason="no_exit")
    require(all(D(z["book"][k])==D(b[k]) for k in ("minimum","min_quote","step")),"rules")
    proceeds,_=base.settlement(z["book"],qty,"sell",policy)
    return dict(enter=a,exit=z,qty=str(qty),paid=str(paid),sold=str(proceeds),
                net=str(proceeds-paid),positive=proceeds>paid)


def mature(db,items,now):
    rows=db.execute("SELECT minute,at,payload,digest FROM forecasts WHERE status='waiting' ORDER BY minute").fetchall()
    with db:
        s=state(db)
        for minute,at,blob,parent in rows:
            data=pair.unpack(blob,parent)
            require(data["minute"]==minute and data["at"]==at and data["symbol"]==SYMBOL
                    and data["version"]==model.VERSION and at<=now,"forecast_identity")
            if now<=at+120:break
            try:
                result=outcome(data,items,now)
            except (ValueError,ArithmeticError,TypeError,KeyError):
                result=dict(reason="insufficient_execution")
            if result is None:break
            result.update(parent=parent,observed=now)
            status="missing"
            if "positive" in result:
                model.update(s,data["x"],data["prob"],result["positive"],data["control"])
                status="trained"
            db.execute("UPDATE forecasts SET status=?,label=?,receipt=? WHERE minute=? AND status='waiting'",
                       (status,*pair.pack(result),minute))
        db.execute("UPDATE learner SET body=?,digest=? WHERE id=1",pair.pack(s))


def tick(db,root):
    now=time.time()
    minute=int(now//60)*60
    if (Path(root)/"maker22.sqlite3").is_file():
        mature(db,markets(root,now),now)
    if db.execute("SELECT 1 FROM forecasts WHERE minute>=?",(minute,)).fetchone():return
    raw=prints.read(SYMBOL,minute-55,minute-10)
    forecast(db,minute,raw,time.time())


def run(root,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=2)) as db:
        setup(db)
        while not stop.is_set():
            try:
                tick(db,root)
            except Exception as exc:
                LOG.warning("Public trade research deferred %s",type(exc).__name__)
            stop.wait(max(2,62-time.time()%60))


def launch(worker):
    if not getattr(worker,"observer24",None):return
    worker.tape24=threading.Thread(target=run,args=(worker.directory,worker.stop),
                                   daemon=True,name="public-tape24")
    worker.tape24.start()


def panel(root):
    if not (Path(root)/FILE).is_file():return {}
    with closing(read(root,FILE)) as db:
        s=state(db)
        counts=dict(db.execute("SELECT status,count(*) FROM forecasts GROUP BY status"))
        row=db.execute("SELECT payload,digest FROM forecasts ORDER BY minute DESC LIMIT 1").fetchone()
        if not row:return {}
        data=pair.unpack(*row)
        return dict(version=s["version"],symbol=SYMBOL,execution_authority=False,at=data["at"],
                    prob=data.get("prob"),trades=len(data.get("rows",[])),counts=counts,
                    **{k:s[k] for k in ("n","positives","brier","baseline_brier","ece")})
