"""Local observer. No engine orders, no remote workers and no shared writer."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import logging
import sqlite3
import threading
import time
import zlib

from learning import paired15 as paired, selection21 as sim

LOG=logging.getLogger(__name__)
FILE="selection21.sqlite3"
SCHEMA="""
CREATE TABLE IF NOT EXISTS cohort(version TEXT PRIMARY KEY, first REAL NOT NULL, code TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticks(slot INTEGER PRIMARY KEY, at REAL NOT NULL, parent TEXT UNIQUE NOT NULL,
  digest TEXT UNIQUE NOT NULL, payload BLOB NOT NULL);
"""


def code():
    return paired.pack({x.name:sha256(x.read_bytes()).hexdigest()
                        for x in map(Path,(__file__,sim.__file__,paired.__file__))})[1]


def setup(db):
    db.executescript(SCHEMA)
    sig=code()
    with db:
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)",(sim.VERSION,time.time(),sig))
    sim.require(db.execute("SELECT version,code FROM cohort").fetchall()==[(sim.VERSION,sig)],"code_changed")


def restore(db):
    rows=db.execute("SELECT slot,at,parent,digest,payload FROM ticks ORDER BY slot DESC LIMIT 2").fetchall()
    if not rows:return "",dict(slot=-1,last_selected=-1,wallets={k:sim.wallet() for k in sim.KEYS})
    slot,stamp,parent,digest,blob=rows[0]
    try:
        data=paired.unpack(blob,digest)
    except zlib.error as exc:
        raise ValueError("invalid_tick") from exc
    sim.require(data["version"]==sim.VERSION and data["slot"]==slot and stamp==data["end"]
                and data["parent"]==parent==(rows[1][3] if len(rows)>1 else "")
                and set(data["wallets"])==set(sim.KEYS),"broken_link")
    return digest,data


def save(db,item):
    payload,digest=paired.pack(item)
    with db:
        db.execute("INSERT INTO ticks VALUES(?,?,?,?,?)",
                   (item["slot"],item["end"],item["parent"],digest,payload))


def shortlist(root,now):
    bar=int(now//300)*300
    entries=[]
    rejected=0
    with closing(sqlite3.connect((Path(root)/paired.FILE).resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as reader:
        rows=reader.execute("""SELECT market,currency,entered,entry,commitment FROM paired15
            WHERE entered BETWEEN ? AND ? AND bar=? AND reread=0 ORDER BY entered,market""",
            (now-60,now,bar)).fetchall()
    for market,currency,at,blob,parent in rows:
        try:
            e=paired.unpack(blob,parent)
            sim.require((e["market"],e["currency"],e["bar"],e["at"])==(market,currency,bar,at),"identity")
            qty=sim.decimal(e["quantity"],positive=True)
            spent=sim.decimal(e["spent"],positive=True)
            sim.check_lot(qty,e["step"],e["min_quantity"])
            sim.require(qty<=sim.decimal(e["quote"]["ask_size"],positive=True) and spent<=10,"size")
            gross=qty*(sim.decimal(e["quote"]["ask"],positive=True)*(1+sim.decimal(e["slippage"])))
            actual=gross+paired.fee(gross,sim.decimal(e["fee_fraction"]),sim.decimal(e["minimum_fee"]))
            sim.require(gross>=sim.decimal(e["min_notional"]) and actual==spent,"price")
            check=paired.decisions(e,qty,spent,e["physical"])
            sim.require(all(e.get(k)==check.get(k) for k in ("initial_guard","votes","hurdle")),"mismatch")
            entries.append((e,parent))
        except (ValueError,TypeError,KeyError,IndexError,AttributeError,ArithmeticError,zlib.error):
            rejected+=1
    selection=sim.select(entries,now)
    selection["excluded"]+=rejected
    selection["sources"]=[r[4] for r in rows]
    return selection


def fetch(catalog,symbol,held,ws=False):
    now=time.time()
    row=catalog.lookup(symbol,now)
    if (held or symbol==sim.FX) and not (row and row.get("manual_available")):
        row=catalog.native_reference(symbol,now)
    sim.require(row and row.get("manual_available") and row["market_key"]==symbol
                and row["quote"] in ("USD","USDT") and row["venue"] in ("kraken","gate","mexc")
                and symbol.startswith(row["venue"]+":"),"catalog")
    if ws:
        # Only a spare research subscription, never an entry or emergency slot.
        responses=paired.shadow_books.fetch([row])
        sim.require(len(responses)==1,"missing_snapshot")
        key,currency,base,q,rules,at,source=responses[0]
        paired.shadow_books.verify(dict(market=key,currency=currency,base=base),q,at)
    else:
        key,currency,base,q,rules,at,source=paired.fetch_one(row)
    sim.require(key==symbol and (symbol!=sim.FX or (base,currency)==("USDT","USD")),"mismatch")
    return dict(base=base,currency=currency,quote=q,rules={k:str(v) for k,v in rules.items()},at=at,source=source)


def collect(root,catalog,stop,parent,previous):
    now=time.time()
    slot=int(now//60)
    if slot<=previous["slot"]:return
    bar=int(now//300)*300
    wallets=previous["wallets"]
    last=previous["last_selected"]
    decision=None
    errors={}
    if 150<=now-bar<270 and bar>last:
        try:
            decision=shortlist(root,now)
            last=bar
        except Exception as exc:
            errors["scanner"]=type(exc).__name__
    picks=decision["picks"] if decision else {}
    held={};new={}
    for key,w in wallets.items():
        if w["position"]:
            order=w["position"]["rules"]
            held[order["market"]]=order["currency"]
        elif not w["paused"] and key.split("/")[1] in picks:
            order=picks[key.split("/")[1]]["entry"]
            new[order["market"]]=order["currency"]
    symbols=list(held)
    if "USDT" in (*held.values(),*new.values()):symbols.append(sim.FX)
    symbols.extend(k for k in new if k not in held)
    # Decisions and symbol order are immutable before any execution observation.
    cut=time.time()
    books={}
    for attempt in range(2):
        for symbol in symbols:
            if symbol in books:continue
            if time.time()-cut>23:
                errors.setdefault(symbol,[]).append("deadline")
                continue
            if stop.wait(1.1 if not attempt else 2.1):return
            try:
                book=fetch(catalog,symbol,symbol in held,ws=attempt==1 and symbol==sim.FX)
                sim.fresh(book["quote"],cut,time.time())
                books[symbol]=book
            except Exception as exc:
                errors.setdefault(symbol,[]).append(type(exc).__name__)
    end=time.time()
    events={k:sim.evaluate(w,k,picks.get(k.split("/")[1]),books,cut,end) for k,w in wallets.items()}
    return dict(version=sim.VERSION,slot=slot,parent=parent,bar=bar,at=now,start=cut,end=end,
                last_selected=last,decision=decision,books=books,events=events,wallets=wallets,errors=errors)


def run(root,catalog,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=2)) as db:
        setup(db)
        while not stop.is_set():
            now=time.time()
            if now%60<35:
                if stop.wait(35-now%60):return
            try:
                item=collect(root,catalog,stop,*restore(db))
                if item:save(db,item)
            except Exception as exc:
                LOG.warning("Selection21 observation unavailable %s",type(exc).__name__)
            stop.wait(max(1,(int(now//60)+1)*60+35-time.time()))


def launch(worker):
    if not getattr(worker.engine,"autonomous_paper",False):return
    root=Path(worker.directory)
    if not (root/"entry-guard19-start.json").is_file():return
    worker.observer21=threading.Thread(target=run,args=(root,worker.engine.universe,worker.stop),
                                      name="selection21",daemon=True)
    worker.observer21.start()


def panel(root):
    path=(Path(root)/FILE).resolve()
    if not path.is_file():return {}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
        digest,item=restore(db)
        if not digest:return {}
        first=db.execute("SELECT first FROM cohort").fetchone()[0]
        count=db.execute("SELECT count(*) FROM ticks").fetchone()[0]
    return dict(version=sim.VERSION,execution_authority=False,first=first,at=item["end"],windows=count,
                last_selected=item["last_selected"],errors=len(item["errors"]),
                wallets={k:dict(nav=w["nav"],closed=w["closed"],wins=w["wins"],missed=w["missed"],
                        realized=w["realized"],paused=w["paused"],held=bool(w["position"]))
                        for k,w in item["wallets"].items()})
