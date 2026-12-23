"""Dedicated observation journal. No broker sessions, production wallet or order API."""
from contextlib import closing
from collections import Counter
from hashlib import sha256
import json,logging,sqlite3,threading,time,math
from pathlib import Path
from learning import swing35 as m, watcher21 as prices, watch_flow24 as feed, paired15 as pair
from learning.selection21 import require

FILE="swing35.sqlite3"
LOG=logging.getLogger(__name__)
SCHEMA=feed.SCHEMA+"""
CREATE TABLE IF NOT EXISTS forecasts(bar INTEGER PRIMARY KEY,known REAL,digest TEXT,body BLOB);
CREATE TABLE IF NOT EXISTS outcomes(bar INTEGER,symbol TEXT,h INTEGER,known REAL,actual REAL,
 source TEXT,PRIMARY KEY(bar,symbol,h));
CREATE TABLE IF NOT EXISTS inputs(digest TEXT PRIMARY KEY,body BLOB);
"""
def setup(db,now):
    db.executescript(SCHEMA)
    signature=pair.pack([sha256(Path(x.__file__).read_bytes()).hexdigest()
                         for x in (m,m.sim,prices,pair)]+[sha256(Path(__file__).read_bytes()).hexdigest()])[1]
    with db:
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)",(m.VERSION,now,signature))
    require(db.execute("SELECT version,code FROM cohort").fetchall()==[(m.VERSION,signature)],"version")

def snapshot(root,now):
    series={}
    end=int(now//m.STEP)*m.STEP
    for s in m.MARKETS:
        raw=(Path(root)/"strategy-study"/(s+"-240.json")).read_bytes()
        require(len(raw)<250000,"size")
        obj=json.loads(raw)
        require(obj["url"]=="https://api.kraken.com/0/public/OHLC?pair="+s+"USD&interval=240","url")
        rows=obj["rows"]
        require(650<=len(rows)<=720 and end<=obj["observed"]<=now and rows[-1][0]+m.STEP==end,"history")
        require(all(type(r[0]) is int and r[0]==end-(len(rows)-i)*m.STEP and math.isfinite(float(r[4])) and float(r[4])>0
                    for i,r in enumerate(rows)),"continuous")
        series[s]=dict(prices=[float(r[4]) for r in rows],observed=obj["observed"],source=sha256(raw).hexdigest())
    return dict(bar=end,series=series)

def ingest(db,snapshot,now):
    bar=snapshot["bar"]
    payload,h=pair.pack(snapshot)
    require(bar<=now and set(snapshot["series"])==set(m.MARKETS),"history")
    # Earlier outcomes are evaluated only after the horizon ends, never used in their signal.
    with db:
        db.execute("INSERT OR IGNORE INTO inputs VALUES(?,?)",(h,payload))
        for b,t,d,raw in db.execute("SELECT * FROM forecasts WHERE bar<? AND bar>=?",(bar,bar-600*m.STEP)).fetchall():
            require(t<=now,"clock")
            f=pair.unpack(raw,d)
            for horizon in m.HOURS:
                due=b+horizon*3600
                if due>bar:continue
                for s,r in f["signals"].items():
                    p=snapshot["series"][s]["prices"]
                    actual=p[-1-(bar-due)//m.STEP]/r["close"]-1
                    db.execute("INSERT OR IGNORE INTO outcomes VALUES(?,?,?,?,?,?)",(b,s,horizon,now,actual,h))
        if now>=bar+3600:return
        signals={}
        for s,row in snapshot["series"].items():
            p=row["prices"]
            signals[s]=m.forecast(p,m.features(p),len(p)-1)
        payload,d=pair.pack(dict(bar=bar,signals=signals,input=h))
        db.execute("INSERT INTO forecasts VALUES(?,?,?,?)",(bar,now,d,payload))

def restore(db):
    rows=db.execute("SELECT slot,plan,body,digest FROM results ORDER BY slot DESC LIMIT 2").fetchall()
    if not rows:return "",dict(slot=-1,bar=-1,attempt=-1,end=0,wallets={k:m.wallet() for k in m.KEYS},stats={})
    slot,p,raw,d=rows[0]
    r=pair.unpack(raw,d)
    parent,signature,a=db.execute("SELECT parent,digest,body FROM plans WHERE slot=?",(slot,)).fetchone()
    plan=pair.unpack(a,signature)
    require(parent==plan["parent"]==(rows[1][3] if len(rows)==2 else "") and r["plan"]==signature==p
           and plan["slot"]==slot==r["slot"] and set(r["wallets"])==set(m.KEYS)
           and plan["version"]==m.VERSION==r["version"] and plan["at"]<=r["cut"]<=r["end"],"chain")
    return d,r

def prepare(db,root,head,prev,now):
    require(now>=prev["end"],"clock")
    pending=db.execute("SELECT slot,parent,digest,body FROM plans WHERE slot>?",(prev["slot"],)).fetchall()
    if pending:
        require(len(pending)==1,"pending")
        slot,prior,p,data=pending[0]
        a=pair.unpack(data,p)
        require(prior==a["parent"]==head and a["slot"]==slot and a["at"]<=now and a["version"]==m.VERSION,"pending")
        return p,a
    slot=int(now//60)
    if slot<=prev["slot"]:return
    bar=int(now//m.STEP)*m.STEP
    picks={}
    source=None
    error=None
    selected=prev["bar"]
    attempt=prev["attempt"]
    if bar>attempt:
        try:
            row=db.execute("SELECT digest,body FROM forecasts WHERE bar=?",(bar,)).fetchone()
            if not row:
                ingest(db,snapshot(root,now),now)
                row=db.execute("SELECT digest,body FROM forecasts WHERE bar=?",(bar,)).fetchone()
            if row and selected<bar and now<bar+3600:
                source,blob=row
                picks=m.shortlist(pair.unpack(blob,source)["signals"])
                selected=bar
            attempt=bar
        except (ValueError,ArithmeticError,KeyError,OSError,IndexError,TypeError) as exc:
            error=type(exc).__name__
    held=set()
    markets=set()
    for key,w in prev["wallets"].items():
        arm=key.split("/")[1]
        if w["position"]:held.add(w["position"]["market"])
        elif arm in picks and not w["paused"] and not (arm=="passive" and w["closed"]):
            markets.add(picks[arm]["market"])
    a=dict(version=m.VERSION,at=now,bar=selected,attempt=attempt,picks=picks,error=error,slot=slot,
           parent=head,input=source,held=sorted(held),markets=sorted(held)+sorted(markets-held))
    body,p=pair.pack(a)
    with db:db.execute("INSERT INTO plans VALUES(?,?,?,?)",(slot,head,p,body))
    return p,a

def finish(db,prev,p,a,books,cut,end,errors):
    require(a["at"]<=cut<=end and pair.pack(a)[1]==p,"plan")
    wallets=prev["wallets"]
    events={k:m.step(w,k,a,books,cut,end) for k,w in wallets.items()}
    stats=Counter(prev["stats"])
    stats.update(ticks=1,decisions=int(bool(a["input"])),missing_series=int(bool(a["error"])),
                 requested=len(a["markets"]),returned=len(books),gaps=int(prev["slot"]>=0 and a["slot"]-prev["slot"]>1))
    for event in events.values():
        if event["action"]=="wait" and "market" in event:stats["miss_"+event["reason"]]+=1
    r=dict(version=m.VERSION,slot=a["slot"],bar=a["bar"],attempt=a["attempt"],plan=p,
           wallets=wallets,cut=cut,end=end,events=events,books=books,errors=errors,stats=dict(stats))
    body,h=pair.pack(r)
    with db:db.execute("INSERT INTO results VALUES(?,?,?,?)",(a["slot"],p,h,body))
    return r

def tick(db,root,catalog,stop):
    head,prev=restore(db)
    planned=prepare(db,root,head,prev,time.time())
    if not planned:return
    p,a=planned
    books,errors={},{}
    cut=time.time()
    # Retry only if the available public book predates the frozen plan. Never
    # retry a valid but unfavourable book. Bound total traffic across markets.
    pending=list(a["markets"])
    retries=0
    while pending:
        symbol=pending.pop(0)
        if stop.wait(1.5):return
        if time.time()-cut>24:break
        if symbol not in a["held"] and time.time()-a["at"]>28:continue
        try:
            record=prices.fetch(catalog,symbol,symbol in a["held"])
            q=record["quote"]
            if min(float(q[k]) for k in ("bid_at","ask_at"))<=cut and retries<2:
                retries+=1
                pending.append(symbol)
                errors[symbol]="predecision"
                continue
            books[symbol]=record
            errors.pop(symbol,None)
        except Exception as exc:errors[symbol]=type(exc).__name__
    return finish(db,prev,p,a,books,cut,time.time(),errors)

def panel(root):
    with closing(feed.read(root,FILE)) as db:
        db.execute("BEGIN")
        h,r=restore(db)
        return dict(version=m.VERSION,execution_authority=False,checked=r["end"],stats=r["stats"],
            forecasts=db.execute("SELECT count(*) FROM forecasts").fetchone()[0]*len(m.MARKETS)*len(m.HOURS),
            matured=db.execute("SELECT count(*) FROM outcomes").fetchone()[0],
            wallets={k:{f:w[f] for f in ("nav","closed","realized","missed","paused","drawdown")}|
                     {"held":bool(w["position"])} for k,w in r["wallets"].items()})

class Worker(threading.Thread):
    def __init__(self,root,catalog):
        super().__init__(name="swing35-study",daemon=True)
        self.root=Path(root)
        self.catalog=catalog
        self.stop=threading.Event()

    def run(self):
        with closing(sqlite3.connect(self.root/FILE,timeout=.5)) as db:
            setup(db,time.time())
            while not self.stop.is_set():
                try:tick(db,self.root,self.catalog,self.stop)
                except Exception as exc:LOG.warning("Swing35 deferred %s",type(exc).__name__)
                self.stop.wait(max(1,60-time.time()%60))
    def close(self):
        self.stop.set()
        self.join(3)
