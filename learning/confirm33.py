"""Directed public confirmations. No broker sessions, portfolio writes or execution handles."""
from contextlib import closing
from decimal import Decimal as D
from hashlib import sha256
import logging
from pathlib import Path
import sqlite3
import threading
import time
from learning import reserve31 as model, reserve_watch31 as source, paired15 as pair
from learning import flow24 as f, watch_flow24 as feed, selection21

VERSION="confirm33.1"
FILE="confirm33.sqlite3"
ARMS=("momentum","distributed","channel","cash")
KEYS=tuple(mode+"/"+arm for mode in model.MODES for arm in ARMS)
LOG=logging.getLogger(__name__)
require=selection21.require


def variant(e,plan):
    """Freeze only the original bars. Never consult subsequent books to rank."""
    require(plan==model.signal(e,plan["at"]),"binding")
    prices=[x[1] for x in e["closed_bars"]]
    rise=prices[-1]-prices[-6]
    path=sum(abs(v-u) for u,v in zip(prices[-6:-1],prices[-5:]))
    targets={k:v for k,v in plan["targets"].items() if k in ("momentum","distributed")}
    if ("momentum" in targets and prices[-1]>max(prices[-21:-1])
        and 0<2*(prices[-1]-prices[-2])<=rise):
        targets["channel"]=targets["momentum"]
    return dict(plan,targets=targets,score=rise/path if path else 0.)


def choose(candidates,arm):
    choices=[p for p in candidates if arm in p["targets"]]
    if not choices:return None
    return min(choices,key=lambda p:(-p["score"] if arm=="channel" else 0,p["at"],p["market"]))


def signature():
    modules=(model,source,f,feed,selection21,pair)
    return pair.pack({p.name:sha256(p.read_bytes()).hexdigest() for p in
                      [Path(__file__)]+[Path(x.__file__) for x in modules]})[1]


def setup(db,now):
    db.executescript(feed.SCHEMA)
    code=signature()
    with db:
        db.execute("INSERT OR IGNORE INTO cohort VALUES(?,?,?)",(VERSION,now,code))
    require(db.execute("SELECT version,code FROM cohort").fetchall()==[(VERSION,code)],"version")
    return db.execute("SELECT opened FROM cohort").fetchone()[0]


def scan(root,bar,opened,now):
    # Only the original reservation. Neither its later phase nor its exit is read.
    candidates=[]
    with closing(feed.read(root,source.FILE)) as reservations,closing(feed.read(root,pair.FILE)) as src:
        require(reservations.execute("SELECT version,code FROM study").fetchall()==
                [(model.VERSION,source.signature())],"source_code")
        for market,body,digest in reservations.execute(
                "SELECT market,plan,digest FROM cases WHERE bar=? ORDER BY market",(bar-300,)):
            x=pair.unpack(body,digest)
            plan=x["plan"]
            if not (opened<=plan["at"]<bar and 0<now-plan["at"]<300):continue
            row=src.execute("SELECT entry,commitment FROM paired15 WHERE market=? AND bar=? AND reread=0",
                            (market,bar-300)).fetchone()
            require(row and row[1]==x["parent"] and plan["market"]==market and plan["bar"]==bar-300,"source")
            candidates.append(dict(variant(pair.unpack(*row),plan),signal=digest))
    return candidates


def wallet():
    return dict(f.wallet(),cash="100.00",peak="100.00",nav="100.00")


def restore(db):
    rows=db.execute("SELECT slot,plan,body,digest FROM results ORDER BY slot DESC LIMIT 2").fetchall()
    if not rows:
        require(db.execute("SELECT count(*) FROM plans").fetchone()[0]<=1,"missing")
        return "",dict(slot=-1,end=0,bar=-1,wallets={k:wallet() for k in KEYS},stats={})
    slot,p,body,h=rows[0]
    r=pair.unpack(body,h)
    row=db.execute("SELECT parent,digest,body FROM plans WHERE slot=?",(slot,)).fetchone()
    require(row and row[1]==p==r["plan"] and row[0]==(rows[1][3] if len(rows)>1 else ""),"parent")
    a=pair.unpack(row[2],p)
    require(a["parent"]==row[0] and a["slot"]==slot==r["slot"] and set(r["wallets"])==set(KEYS)
            and a["version"]==r["version"]==VERSION and a["at"]<=r["cut"]<=r["end"],"chain")
    return h,r


def prepare(db,root,opened,head,last,now):
    require(now>=last["end"],"clock")
    pending=db.execute("SELECT slot,parent,digest,body FROM plans WHERE slot>?",(last["slot"],)).fetchall()
    if pending:
        require(len(pending)==1,"duplicate")
        s,parent,p,body=pending[0]
        a=pair.unpack(body,p)
        require(a["slot"]==s and a["parent"]==parent==head and a["version"]==VERSION and a["at"]<=now,"pending")
        return p,a
    slot=int(now//20)
    if slot<=last["slot"]:return
    bar=int(now//300)*300
    choose_now=last["bar"]<bar and now<bar+60
    picks={}
    held=sorted({w["position"]["rules"]["market"] for w in last["wallets"].values() if w["position"]})
    error=None
    candidates=[]
    if choose_now:
        try:
            candidates=scan(root,bar,opened,now)
        except (sqlite3.Error,OSError,*source.BAD) as exc:
            error=type(exc).__name__
        for k,w in last["wallets"].items():
            if not w["paused"] and not w["position"]:
                pick=choose(candidates,k.split("/")[1])
                if pick:picks[k]=pick
    markets=held+sorted({x["market"] for x in picks.values()}-set(held))
    a=dict(slot=slot,parent=head,version=VERSION,at=now,bar=bar if choose_now else last["bar"],
           selected=choose_now,candidates=len(candidates),scanner_error=error,held=held,picks=picks,markets=markets)
    body,p=pair.pack(a)
    with db:db.execute("INSERT INTO plans VALUES(?,?,?,?)",(slot,head,p,body))
    return p,a


def evaluate(key,w,a,books,cut,end):
    plan=a["picks"].get(key)
    if w["position"] or not plan:
        return f.step(w,key,None,books,cut,end)
    m=plan["market"]
    try:
        require(plan["at"]<a["at"]<=cut<end<=min(plan["at"]+300,a["at"]+16)
                and a["bar"]==plan["bar"]+300<=cut<end<a["bar"]+300,"expired")
        q=f.book_for(plan["rules"],books.get(m),cut,end)
        require(D(q["bid"])>D(str(plan["close"])),"confirmation")
        arm=key.split("/")[1]
        room=plan["targets"][arm]/plan["close"]-1
        # Execution bar and source bar are distinct. The original commitment
        # remains unchanged in the persisted plan.
        pick=dict(bar=a["bar"],parent=plan["signal"],close=plan["close"],rules=plan["rules"],room={arm:room})
        return f.step(w,key,pick,books,cut,end)
    except source.BAD as exc:
        w["missed"]+=1
        return dict(action="wait",reason=str(exc)[:48] if type(exc)==ValueError else "invalid",market=m)


def finish(db,p,a,last,books,errors,cut,end):
    from collections import Counter
    require(a["at"]<=cut<=end,"clock")
    stats=Counter(last["stats"])
    stats.update(ticks=1,decisions=int(a["selected"]),scanner_errors=int(bool(a["scanner_error"])),
                 candidates=a["candidates"],requested=len(a["markets"]),returned=len(books),
                 gaps=int(last["slot"]>=0 and a["slot"]>last["slot"]+1))
    for m in a["markets"]:
        entering=any(plan["market"]==m for plan in a["picks"].values())
        if entering:stats["entry_requests"]+=1
        try:
            if m not in books:continue
            selection21.fresh(books[m]["quote"],cut,end)
            if entering:stats["entry_fresh"]+=1
        except source.BAD:pass
    wallets=last["wallets"]
    events={k:evaluate(k,w,a,books,cut,end) for k,w in wallets.items()}
    for k,event in events.items():
        if k in a["picks"] and event["action"]=="wait":stats["blocked_"+event["reason"]]+=1
    r=dict(version=VERSION,slot=a["slot"],plan=p,bar=a["bar"],cut=cut,end=end,
           events=events,books=books,errors=errors,wallets=wallets,stats=dict(stats))
    body,h=pair.pack(r)
    with db:db.execute("INSERT INTO results VALUES(?,?,?,?)",(a["slot"],p,h,body))
    return r


def tick(db,root,catalog,stop,opened):
    head,last=restore(db)
    prepared=prepare(db,root,opened,head,last,time.time())
    if not prepared:return
    p,a=prepared
    cut=time.time()
    books={}
    errors={}
    for m in a["markets"]:
        if stop.wait(.45):return
        if time.time()-cut>14 or (m not in a["held"] and time.time()-a["at"]>14):
            errors[m]="expired"
            continue
        try:books[m]=feed.fetch(catalog,m,m in a["held"])
        except Exception as exc:errors[m]=type(exc).__name__
    return finish(db,p,a,last,books,errors,cut,time.time())


def run(root,catalog,stop):
    with closing(sqlite3.connect(Path(root)/FILE,timeout=.5)) as db:
        opened=setup(db,time.time())
        while not stop.is_set():
            try:tick(db,root,catalog,stop,opened)
            except Exception as exc:LOG.warning("Confirm33 observation deferred %s",type(exc).__name__)
            stop.wait(max(1,20-time.time()%20))


def panel(root):
    if not (Path(root)/FILE).is_file():return {}
    with closing(feed.read(root,FILE)) as db:
        db.execute("BEGIN")
        head,r=restore(db)
        if not head:return {}
        opened=db.execute("SELECT opened FROM cohort").fetchone()[0]
    return dict(version=VERSION,opened=opened,checked=r["end"],stats=r["stats"],execution_authority=False,
                units="USDT",wallets={k:dict(closed=w["closed"],realized=w["realized"],held=bool(w["position"]),
                paused=w["paused"],missed=w["missed"],nav=w["nav"],drawdown=w["drawdown"]) for k,w in r["wallets"].items()})


class Worker(threading.Thread):
    def __init__(self,root,catalog):
        super().__init__(daemon=True,name="confirm33-public")
        self.root=Path(root)
        self.catalog=catalog
        self.stop=threading.Event()

    def run(self):
        if (self.root/"entry-guard19-start.json").is_file():
            run(self.root,self.catalog,self.stop)

    def close(self):
        self.stop.set()
        self.join(3)
