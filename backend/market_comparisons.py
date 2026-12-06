"""Measure relative quoted spreads across venues and direct quotes for matching symbols."""
from collections import defaultdict, deque
from contextlib import closing
from hashlib import sha256
import itertools
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time

LOG = logging.getLogger(__name__)
FILE = "market-comparison-metrics.sqlite3"
TARGET = 2000
# Each pass actually computes this many distinct combinations or exhausts the fresh inputs.
WORK_PER_TICK = 2048
PERIOD = .25
SCHEMA = """CREATE TABLE IF NOT EXISTS seconds(
    epoch INTEGER PRIMARY KEY,n INTEGER NOT NULL,same INTEGER NOT NULL, sources TEXT NOT NULL,
    products INTEGER NOT NULL,oldest REAL,newest REAL,sample TEXT,cost_gap_sum REAL NOT NULL)"""
def encode(obj):
    return json.dumps(obj, separators=(",",":"), sort_keys=True, ensure_ascii=True, allow_nan=False)


def fresh_quotes(rows,now,since=0):
    grouped=defaultdict(list)
    for row in rows:
        bid,ask=row.get("bid"),row.get("ask")
        source,received,end=row.get("source_at"),row.get("received_at"),row.get("expires_at")
        if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in (bid,ask,source,received,end)):
            continue
        if not 0<bid<=ask or received<since or not max(source,received)<=now<end:
            continue
        if row.get("status") in {"closed","reference","clock_skew","invalid_book","stale"}:
            continue
        key=row.get("market_key");quote=row.get("quote");base=row.get("base");venue=row.get("venue")
        if not all(isinstance(s,str) and s for s in (key,quote,base,venue)):
            continue
        grouped[venue,quote].append((key,base,bid,ask,20000*(ask-bid)/(ask+bid),source,end))
    return grouped


def candidates(left,right,offset):
    by_base=defaultdict(list)
    for b in right:
        by_base[b[1]].append(b)
    for a in left:
        for b in by_base.get(a[1],()):
            yield a,b,True
    size=len(left)*len(right)
    for begin,end in ((offset%size,size),(0,offset%size)):
        for index in range(begin,end):
            i,j=divmod(index,len(right))
            a,b=left[i],right[j]
            if a[1]!=b[1]:
                yield a,b,False


class ComparisonScan:
    def __init__(self,since=0):
        self.since=since
        self.active={}
        self.versions={}
        self.turns=deque()
        self.universe_signature=None
        self.products=0
        self.sources=[]
        self.carry={}
        self.poll_after=0

    def inputs(self,venues,meta,now):
        signature=tuple(sorted((name,info.get("source_at",0),info.get("received_at",0))
                               for name,info in meta.items() if name in venues))
        if signature==self.universe_signature and now<self.poll_after:
            return
        self.universe_signature=signature
        self.poll_after=now+10
        grouped=fresh_quotes(itertools.chain.from_iterable(v.values() for v in venues.values()),now,self.since)
        self.products=sum(map(len,grouped.values()))
        self.sources=sorted({venue for venue,quote in grouped})
        by_quote=defaultdict(list)
        for venue,quote in grouped:
            by_quote[quote].append(venue)
        available=set()
        for quote,names in by_quote.items():
            for left_venue,right_venue in itertools.combinations(sorted(names),2):
                key=(quote,left_venue,right_venue)
                left,right=grouped[left_venue,quote],grouped[right_venue,quote]
                # Every comparison is tied to the source versions of both quoted markets.
                version=(max(x[5] for x in left),max(x[5] for x in right))
                available.add(key)
                if self.versions.get(key)==version:
                    continue
                self.versions[key]=version
                size=len(left)*len(right)
                offset=self.carry.get(key,0)%size
                self.active[key]=candidates(left,right,offset)
                if key not in self.turns:
                    self.turns.append(key)
        for key in set(self.active)-available:
            self.active.pop(key,None)
        self.turns=deque(k for k in self.turns if k in self.active)

    def scan(self,now,limit):
        n=same=0
        total=0.
        oldest=newest=None
        witness=None
        used=set()
        while n<limit and self.turns:
            key=self.turns.popleft()
            stream=self.active[key]
            for _ in range(min(128,limit-n)):
                item=next(stream,None)
                if item is None:
                    self.active.pop(key,None)
                    break
                a,b,matched=item
                if now>=min(a[6],b[6]):
                    # Expiry varies by source. Try other groups on the next tick.
                    break
                diff=a[4]-b[4]
                n+=1
                total+=abs(diff)
                same+=matched
                used.update(key[1:])
                lo=min(a[5],b[5]);hi=max(a[5],b[5])
                oldest=min(oldest,lo) if oldest is not None else lo
                newest=max(newest,hi) if newest is not None else hi
                self.carry[key]=self.carry.get(key,0)+1
                if matched:
                    quote_ab=10000*(b[2]/a[3]-1)
                    quote_ba=10000*(a[2]/b[3]-1)
                if witness is None or (matched and witness["comparison"]!="same_pair"):
                    witness=dict(left=a[0],right=b[0],quote=key[0],left_at=a[5],right_at=b[5],
                                 left_bid=a[2],left_ask=a[3],right_bid=b[2],right_ask=b[3],
                                 left_spread_bps=round(a[4],6),right_spread_bps=round(b[4],6),
                                 difference_bps=round(diff,6),comparison="same_pair" if matched else "cross_asset")
                    if matched:
                        witness["bid_vs_ask_bps"]=round(quote_ab,6)
                        witness["reverse_bid_vs_ask_bps"]=round(quote_ba,6)
            if key in self.active:
                self.turns.append(key)
            if item is not None and now>=min(item[0][6],item[1][6]):
                # Avoid spinning over an expired batch while fresh sources arrive.
                self.active.pop(key,None)
                self.turns.pop()
        if witness:
            witness["receipt"]=sha256(encode(witness).encode()).hexdigest()
        return n,same,total,oldest,newest,witness,used


def base_report():
    return dict(state="measuring",measured_at=None,window_seconds=1,window_count=0,per_second=0,
                rolling_60s=0,last_5m_count=0,same_pair_count_5m=0,cross_asset_count_5m=0,
                sources=[],products=0,oldest_source_at=None,newest_source_at=None,sample=None,
                target_per_second=TARGET,processed_seconds_5m=0)


def report(directory,now=None):
    now=time.time() if now is None else now
    path=Path(directory)/FILE
    result=base_report()
    if not path.exists():
        return result
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.4)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='seconds'").fetchone():
            return result
        rows=db.execute("""SELECT epoch,n,same,sources,products,oldest,newest,sample,cost_gap_sum FROM seconds
                          WHERE epoch>=? AND epoch<? ORDER BY epoch""",(int(now)-300,int(now))).fetchall()
    if not rows:
        result["state"]="no_fresh_data"
        return result
    t,count,_,sources,products,oldest,newest,sample,_gap=rows[-1]
    current=int(now)-t<=2
    total=sum(r[1] for r in rows)
    same=sum(r[2] for r in rows)
    latest_sample=next((r for r in reversed(rows) if r[7]),None)
    result.update(state=("running" if count else "no_fresh_data") if current else "stopped",
                  measured_at=t+1,window_count=count if current else 0,per_second=count if current else 0,
                  rolling_60s=round(sum(r[1] for r in rows if r[0]>=int(now)-60)/60,1),
                  mean_abs_spread_gap_bps=round(sum(r[8] for r in rows)/total,3) if total else None,
                  last_5m_count=total,same_pair_count_5m=same,cross_asset_count_5m=total-same,
                  sources=json.loads(sources) if current else [], products=products if current else 0,
                  oldest_source_at=oldest,newest_source_at=newest,sample=json.loads(latest_sample[7]) if latest_sample else None,
                  processed_seconds_5m=sum(r[1]>0 for r in rows))
    return result


class Worker(threading.Thread):
    def __init__(self,directory,universe):
        super().__init__(name="qunbit-comparaciones",daemon=True)
        self.path=Path(directory)/FILE
        self.universe=universe
        self.stopping=threading.Event()

    def run(self):
        while not self.stopping.is_set():
            try:
                self._measure()
            except (sqlite3.Error, OSError, ValueError, ArithmeticError) as exc:
                LOG.warning("El comparador reintentará después de %s", type(exc).__name__)
                self.stopping.wait(2)

    def _measure(self):
        scan=ComparisonScan(since=time.time())
        with closing(sqlite3.connect(self.path,timeout=2)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(SCHEMA)
            db.commit()
            while not self.stopping.is_set():
                start=time.time()
                epoch=int(start)
                n=same=0
                gap=0.
                oldest=newest=sample=None
                sources=set()
                while not self.stopping.is_set() and int(time.time())==epoch:
                    tick=time.monotonic()
                    with self.universe.lock:
                        venues=dict(self.universe.venues)
                        meta=dict(self.universe.meta)
                    now=time.time()
                    scan.inputs(venues,meta,now)
                    batch,matches,diff,lo,hi,witness,used=scan.scan(now,WORK_PER_TICK)
                    n+=batch
                    same+=matches
                    gap+=diff
                    if batch:
                        oldest=lo if oldest is None else min(oldest,lo)
                        newest=hi if newest is None else max(newest,hi)
                        sample=witness
                        sources.update(used)
                    self.stopping.wait(max(0,min(PERIOD-(time.monotonic()-tick),epoch+1-time.time())))
                if self.stopping.is_set():
                    break
                with db:
                    db.execute("INSERT OR IGNORE INTO seconds VALUES (?,?,?,?,?,?,?,?,?)",
                               (epoch,n,same,encode(sorted(sources)),scan.products,oldest,newest,
                                encode(sample) if sample else None,gap))
                    if epoch%60==0:
                        db.execute("DELETE FROM seconds WHERE epoch<?",(epoch-86400,))

    def close(self):
        self.stopping.set()
        self.join(5)
