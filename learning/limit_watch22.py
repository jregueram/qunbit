"""Autonomous, isolated limit-order research. Public observations only."""
from contextlib import closing
from pathlib import Path
from hashlib import sha256
import logging
import sqlite3
import threading
import time
import zlib

from learning import observer19 as capture, sleeve19 as base, paired15
from learning import kraken_prints22, maker22

VERSION="maker22.1"
FILE="maker22.sqlite3"
LOG=logging.getLogger(__name__)
KEYS=tuple(f"{mode}/{kind}/{arm}" for mode in ("normal","stress")
           for kind in ("maker","taker") for arm in base.ARMS)
SCHEMA="""
CREATE TABLE IF NOT EXISTS cohort(version TEXT PRIMARY KEY, opened REAL NOT NULL, code TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations(slot INTEGER PRIMARY KEY,parent TEXT NOT NULL UNIQUE,
   digest TEXT NOT NULL UNIQUE, body BLOB NOT NULL);
"""


def signature():
    return base.digest({p.name:sha256(p.read_bytes()).hexdigest() for p in map(Path,
               (__file__,maker22.__file__,base.__file__,base.signals.__file__,kraken_prints22.__file__))})


def require(ok):
    if not ok:raise ValueError("maker22_invalid")


def setup(db):
    db.executescript(SCHEMA)
    code=signature()
    with db:
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)",(VERSION,time.time(),code))
    require(db.execute("SELECT version,code FROM cohort").fetchall()==[(VERSION,code)])


def restore(db):
    rows=db.execute("SELECT * FROM observations ORDER BY slot DESC LIMIT 2").fetchall()
    if not rows:
        return "",dict(slot=-1,bar=-1,wallets={k:maker22.new() for k in KEYS})
    slot,parent,digest,body=rows[0]
    try:
        item=paired15.unpack(body,digest)
    except zlib.error as exc:
        raise ValueError("corrupt_observation") from exc
    require(item["slot"]==slot and item["version"]==VERSION and set(item["wallets"])==set(KEYS)
            and parent==item["parent"]==(rows[1][2] if len(rows)>1 else ""))
    return digest,item


def save(db,item):
    with db:
        body,digest=paired15.pack(item)
        db.execute("INSERT INTO observations VALUES(?,?,?,?)",(item["slot"],item["parent"],digest,body))


def compute(wallets,decisions,ranks,books,start,end,prints):
    events={}
    for key,w in wallets.items():
        mode,kind,arm=key.split("/")
        events[key]=maker22.tick(w,arm,decisions,ranks,books,start,end,
                                   stress=mode=="stress",maker=kind=="maker",prints=prints)
    return events


def demand(wallets,decisions):
    held=set()
    for w in wallets.values():
        if w["position"]:held.add(w["position"]["market"])
        if w["pending"] and not w["unknown"]:held.add(w["pending"]["market"])
    for instrument,signals in decisions.items():
        if any(x["valid"] and x["buy"] for x in signals.values()):held.add(instrument)
    return sorted(held)


def quotes(catalog,symbols,cut,stop,errors):
    rows={}
    books={}
    proofs={}
    for sym in symbols:
        try:
            require(sym in base.SYMBOLS)
            key="kraken:"+sym
            row=catalog.native_reference(key,time.time())
            capture.rules(row,sym)
            rows[key]=row
        except Exception as exc:errors[sym]=type(exc).__name__
    if not rows:return books,proofs
    # A single acknowledged depth snapshot if the shared research quota permits.
    # Never take the trading client's connection or borrow a priority slot.
    if stop.wait(1.1):return books,proofs
    try:
        observations=paired15.shadow_books.fetch(list(rows.values()))
        for key,ccy,asset,q,_,at,source in observations:
            row=rows[key]
            sym=row["market_id"]
            require((row["base"],row["quote"])==(asset,ccy))
            paired15.shadow_books.verify(dict(market=key,currency=ccy,base=asset),q,at)
            b=dict(capture.rules(row,sym),bid=q["bid"],ask=q["ask"],bid_size=q["bid_size"],
                   ask_size=q["ask_size"],bid_at=float(q["bid_at"]),ask_at=float(q["ask_at"]),received=at)
            if base.good(b,cut,time.time()):
                books[sym]=b
                proofs[sym]=dict(source=source,asset=asset,proof=q["l2_proof"])
    except Exception as exc:errors["snapshot"]=type(exc).__name__
    for row in rows.values():
        sym=row["market_id"]
        if sym in books:continue
        if stop.wait(1.1) or time.time()-cut>24:break
        try:
            b=capture.quote(sym,capture.rules(row,sym))
            require(base.good(b,cut,time.time()))
            books[sym]=b
            proofs[sym]={"source":"public_depth"}
        except Exception as exc:errors[sym]=type(exc).__name__
    return books,proofs


def collect(catalog,stop,prev,prior):
    now=time.time()
    slot=int(now//60)
    if slot<=prior["slot"]:return
    wallets=prior["wallets"]
    errors={}
    windows={}
    records={}
    for w in wallets.values():
        p=w["pending"]
        if p and not w["unknown"] and p["until"]<now<=p["until"]+180:
            require(p["market"] in base.SYMBOLS)
            window=(p["after"],p["until"])
            require(windows.setdefault(p["market"],window)==window)
    for sym,window in windows.items():
        if stop.wait(1.1):return
        try:
            records[sym]=kraken_prints22.read(sym,*window)
            records[sym]["received_at"]=time.time()
        except Exception as exc:errors["trades_"+sym]=type(exc).__name__
    last=prior["bar"]
    current=int(now//300)*300
    samples={}
    decisions={}
    ranks={}
    if current>last and 65<=now-current<118:
        last=current
        for sym in base.SYMBOLS:
            if stop.wait(1.1):return
            try:
                a=capture.candles(sym)
                require(len(a["ohlcv"])==120 and a["ohlcv"][-1][0]==current)
                samples[sym]=a
            except Exception as exc:errors["bars_"+sym]=type(exc).__name__
        if len(samples)==len(base.SYMBOLS):
            try:
                decisions,ranks=base.decide(samples,time.time())
                require(len(decisions)==len(base.SYMBOLS))
            except Exception as exc:
                errors["signals"]=type(exc).__name__
                decisions,ranks={},{}
    symbols=demand(wallets,decisions)
    cut=time.time()
    books,proofs=quotes(catalog,symbols,cut,stop,errors)
    if stop.is_set():return
    end=time.time()
    if not (current<=cut<=end<current+300):
        decisions,ranks={},{}
    events=compute(wallets,decisions,ranks,books,cut,end,records)
    return dict(version=VERSION,parent=prev,slot=slot,bar=last,at=now,cut=cut,end=end,
                samples=samples,decisions=decisions,ranks=list(ranks.items()),books=books,
                proofs=proofs,prints=records,events=events,wallets=wallets,errors=errors)


def run(root,catalog,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=2)) as db:
        setup(db)
        while not stop.is_set():
            stamp=time.time()
            if stamp%60<12 and stop.wait(12-stamp%60):return
            try:
                obs=collect(catalog,stop,*restore(db))
                if obs:save(db,obs)
            except Exception as exc:
                LOG.warning("Maker shadow observation deferred %s",type(exc).__name__)
            stop.wait(max(1,(int(stamp//60)+1)*60+12-time.time()))


def launch(worker):
    if not getattr(worker.engine,"autonomous_paper",False):return
    root=Path(worker.directory)
    if not (root/"entry-guard19-start.json").is_file():return
    worker.observer22=threading.Thread(target=run,args=(root,worker.engine.universe,worker.stop),
                                     name="maker22-observer",daemon=True)
    worker.observer22.start()


def panel(root):
    path=(Path(root)/FILE).resolve()
    if not path.is_file():return {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.4)) as db:
        current,a=restore(db)
        if not current:return {}
        n=db.execute("SELECT count(*) FROM observations").fetchone()[0]
        first=db.execute("SELECT opened FROM cohort").fetchone()[0]
    wallets={k:dict(nav=w["equity"],closed=w["closed"],unknown=w["unknown"],paused=w["paused"],
             pending=bool(w["pending"]),held=bool(w["position"])) for k,w in a["wallets"].items()}
    return dict(at=a["end"],version=VERSION,windows=n,first=first,bar=a["bar"],
                wallets=wallets,execution_authority=False)
