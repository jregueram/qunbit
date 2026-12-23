"""Append-only paper laboratory. Independent of all order and credential paths."""
from contextlib import closing
from pathlib import Path
from hashlib import sha256
import json, sqlite3, threading, time, zlib, logging
from learning import sleeve19 as sim
from paper_trading.market_orders import request_json

FILE="shadow19.sqlite3"
LOG=logging.getLogger(__name__)
DAY=86400
SCHEMA="""
CREATE TABLE IF NOT EXISTS cohort(version TEXT PRIMARY KEY, opened REAL, first INTEGER, rules TEXT);
CREATE TABLE IF NOT EXISTS ticks(bar INTEGER PRIMARY KEY, at REAL NOT NULL,
  parent TEXT NOT NULL, digest TEXT UNIQUE NOT NULL, payload BLOB NOT NULL);
"""
BASE="https://api.kraken.com/0/public/"


def candles(symbol, count=120, interval=5):
    raw=request_json(BASE+"OHLC",dict(pair=symbol,interval=interval))
    known=time.time()
    if raw["error"]:raise ValueError("ohlc")
    data=raw["result"][symbol][:-1]
    rows=[[int(x[0])+interval*60,*map(float,x[1:5]),float(x[6])] for x in data[-count:]]
    if not rows or rows[-1][0]>known:raise ValueError("open bar")
    return dict(ohlcv=rows,known=known)


def rules(row, symbol):
    if not (row and row["manual_available"] and row["venue"]=="kraken"
            and row["market_key"]=="kraken:"+symbol and row["market_id"]==symbol
            and row["quote"]=="USD" and symbol in sim.SYMBOLS):
        raise ValueError("catalog")
    return dict(step=str(row["quantity_step"]),minimum=str(row["min_quantity"]),
                min_quote=str(row["min_quote"]))


def quote(symbol, limits):
    raw=request_json(BASE+"Depth",dict(pair=symbol,count=5))
    received=time.time()
    if raw["error"]:raise ValueError("book")
    book=raw["result"][symbol]
    b,a=book["bids"][0],book["asks"][0]
    return dict(limits,bid=str(b[0]),ask=str(a[0]),bid_size=str(b[1]),ask_size=str(a[1]),
                bid_at=float(b[2]),ask_at=float(a[2]),received=received)


def unpack(row):
    bar,parent,digest,blob=row
    raw=zlib.decompress(blob)
    if sha256(parent.encode()+raw).hexdigest()!=digest:raise ValueError("digest")
    result=json.loads(raw)
    if result["bar"]!=bar:raise ValueError("bar")
    return result


def restore(db):
    row=db.execute("SELECT bar,parent,digest,payload FROM ticks ORDER BY bar DESC LIMIT 1").fetchone()
    if not row:return 0,"",{}
    data=unpack(row)
    return row[0],row[2],data["wallets"]


def save(db,parent,data):
    raw=sim.encode(data).encode()
    digest=sha256(parent.encode()+raw).hexdigest()
    with db:
        db.execute("INSERT INTO ticks VALUES(?,?,?,?,?)",
            (data["bar"],data["at"],parent,digest,zlib.compress(raw,3)))
    return digest


def collect(catalog, stop, bar, wallets):
    samples, limits, errors={},{},{}
    for symbol in sim.SYMBOLS:
        if stop.is_set():return
        try:
            limits[symbol]=rules(catalog.lookup("kraken:"+symbol,time.time()),symbol)
            samples[symbol]=candles(symbol)
        except Exception as exc:
            errors[symbol]=type(exc).__name__
        if stop.wait(1.1):return
    decisions,ranks=sim.decide(samples,time.time())
    start=time.time()
    if int(start//300)*300!=bar:return
    actions,observations={},{}
    for scenario in ("normal","stress"):
        # Separate later request for the stressed arm, never an earlier book.
        if stop.wait(2 if scenario=="normal" else 5):return
        cutoff=time.time() if scenario=="stress" else start
        books={}
        for symbol in limits:
            if stop.wait(1.1):return
            try:
                b=quote(symbol,limits[symbol])
                if sim.good(b,cutoff,time.time()):books[symbol]=b
                else:errors[scenario+symbol]="predecision_or_stale"
            except Exception as exc:
                errors[scenario+symbol]=type(exc).__name__
        end=time.time()
        observations[scenario]=dict(books=books,end=end,after=cutoff)
        for arm in sim.ARMS:
            key=scenario+"/"+arm
            wallet=wallets.setdefault(key,sim.new())
            actions[key]=sim.tick(wallet,arm,decisions,ranks,books,start,end,scenario=="stress")
    return dict(version=sim.VERSION,bar=bar,at=time.time(),start=start,samples=samples,
                decisions=decisions,observations=observations,events=actions,wallets=wallets,errors=errors)


def identity():
    return sim.digest({p.name:sha256(p.read_bytes()).hexdigest()
        for p in map(Path,(__file__,sim.__file__,sim.signals.__file__))})


def run(root,catalog,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=2)) as db:
        db.executescript(SCHEMA)
        now=time.time()
        code=identity()
        with db:
            db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?,?)",
                       (sim.VERSION,now,(int(now//DAY)+1)*DAY,code))
        if db.execute("SELECT version,rules FROM cohort").fetchall()!=[(sim.VERSION,code)]:
            LOG.warning("Shadow version mismatch. Separate cohort required.")
            return
        first=db.execute("SELECT first FROM cohort").fetchone()[0]
        while not stop.is_set():
            now=time.time()
            bar=int(now//300)*300
            try:
                last,parent,wallets=restore(db)
                if now>=bar+4 and now<bar+210 and bar>last:
                    # Lab-only phase boundaries. Preserve the preceding snapshot
                    # even if an unliquidated lot disqualifies its prior phase.
                    if any(last < first+d*DAY <= bar for d in (0,31,122)):
                        wallets={}
                    obs=collect(catalog,stop,bar,wallets)
                    if obs:save(db,parent,obs)
            except Exception as exc:
                LOG.warning("Paper shadow observation unavailable %s",type(exc).__name__)
            stop.wait(max(1,min(300,bar+304-time.time())) if now>=bar+4 else max(1,bar+4-now))


def launch(worker):
    if not getattr(worker.engine,"autonomous_paper",False):return
    root=Path(worker.directory)
    if not (root/"entry-guard19-start.json").is_file():return
    thread=threading.Thread(target=run,args=(root,worker.engine.universe,worker.stop),
                            name="shadow19-observer",daemon=True)
    thread.start()
    worker.observer19=thread


def panel(root):
    path=Path(root)/FILE
    if not path.exists():return {}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as db:
        first=db.execute("SELECT first FROM cohort").fetchone()[0]
        row=db.execute("SELECT bar,parent,digest,payload FROM ticks ORDER BY bar DESC LIMIT 1").fetchone()
        if not row:return {}
        data=unpack(row)
        trial=first+31*DAY
        return dict(version=sim.VERSION,at=data["at"],bar=row[0],first=first,
                    observed=len(data["observations"]["normal"]["books"]),
                    signals=len(data["decisions"]),next_review=trial+90*DAY,
                    execution_authority=False, windows=db.execute("SELECT count(*) FROM ticks").fetchone()[0],
                    # Do not inspect interim economics of reserved windows.
                    development={k:dict(nav=w["equity"],closed=w["closed"],paused=w["paused"])
                        for k,w in data["wallets"].items() if row[0]<first+30*DAY and k.startswith("normal/")})
