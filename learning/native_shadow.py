"""Native public-book experiments. All outputs are estimates with no order authority."""
import json
import logging
import math
import sqlite3
import threading
import time
from contextlib import closing
from decimal import Decimal as D, ROUND_FLOOR
from queue import Empty, Full, Queue

from engines.quantum import belenos_decision
from engines.quantum.physical import digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS observations(
 epoch TEXT, cycle TEXT, market TEXT, seen REAL, decided REAL, side TEXT,
 status TEXT, reason TEXT, request TEXT, probe_qty TEXT, probe_source TEXT,
 price TEXT, features TEXT, physical_hash TEXT, expires REAL, local_target REAL,
 PRIMARY KEY(epoch,cycle,market,side));
CREATE INDEX IF NOT EXISTS awaiting_book ON observations(epoch,market,seen);
CREATE TABLE IF NOT EXISTS sizing_outcomes(
 epoch TEXT,cycle TEXT,market TEXT,side TEXT,decided REAL,quantity TEXT,
 requested_quote TEXT,venue_cash TEXT,minimum_quote TEXT,reason TEXT,
 PRIMARY KEY(epoch,cycle,market,side));
CREATE INDEX IF NOT EXISTS observation_physical ON observations(physical_hash,epoch);
CREATE INDEX IF NOT EXISTS observation_deadlines ON observations(epoch,decided);
CREATE TABLE IF NOT EXISTS labels(
 epoch TEXT, cycle TEXT, market TEXT, side TEXT, measured REAL, feasible INTEGER,
 slippage_bps REAL, PRIMARY KEY(epoch,cycle,market,side));
CREATE TABLE IF NOT EXISTS validation(epoch TEXT,asof REAL,report TEXT,PRIMARY KEY(epoch,asof));
CREATE TABLE IF NOT EXISTS baskets(epoch TEXT,cycle TEXT,result TEXT,PRIMARY KEY(epoch,cycle));
CREATE TABLE IF NOT EXISTS forecasts(epoch TEXT,cycle TEXT,market TEXT,side TEXT,
 frozen REAL,trained_through REAL,n INTEGER,probability REAL,PRIMARY KEY(epoch,cycle,market,side));
CREATE TABLE IF NOT EXISTS projections(hash TEXT PRIMARY KEY,simulated TEXT,measured TEXT);
CREATE TABLE IF NOT EXISTS hardware(
 hash TEXT PRIMARY KEY, backend TEXT, job TEXT, received REAL, target REAL,
 accepted INTEGER, expires REAL);
"""


def visible_price(depth, side, quantity, now):
    """Public-book VWAP; does not reserve depth or model priority in the exchange queue."""
    remaining = quantity
    gross = D(0)
    for level in depth.asks if side == "buy" else depth.bids:
        if not 0 <= now - level.at <= 60:
            continue
        take = min(remaining, level.quantity)
        remaining -= take
        gross += take * level.price
        if not remaining:
            return gross / quantity
    return None


def features(depth, at, bars):
    bid, ask = depth.bids[0], depth.asks[0]
    mid = (bid.price + ask.price) / 2
    changes = [math.log(b[1] / a[1]) for a,b in zip(bars,bars[1:])]
    return [float((ask.price-bid.price)/mid), float((bid.quantity-ask.quantity)/(bid.quantity+ask.quantity)),
            max(at-bid.at, at-ask.at), changes[-1] if changes else 0.,
            math.sqrt(sum(x*x for x in changes)/max(1,len(changes)))]


def record(db, directory, epoch, cycle, row, bars, depth, seen, decided, result):
    market = depth.market
    depth.top(seen)
    bars = [bar for bar in bars[-32:] if bar[0] <= bar[2] <= seen and bar[1] > 0]
    if len(bars) < 3:
        return
    from paper_trading.entry_fees import entry_reserve
    # Native campaign minimum commission on the standard 10-unit research sleeve.
    from paper_trading.v2_sizing import MIN_FEE_CENTS,FEE
    fee=max(float(FEE),float(entry_reserve(row,settlement=row["quote"])[0][0])/10000,
            MIN_FEE_CENTS/100/10)
    from learning.native_shadow_circuits import reservoir
    book_features=features(depth,seen,bars)
    circuit=reservoir([b[1] for b in bars])
    # First later observation 15-60 seconds after seal, for the same market only.
    pending = db.execute("""SELECT o.cycle,o.side,o.probe_qty,o.price,o.decided FROM observations o
        LEFT JOIN labels l USING(epoch,cycle,market,side) WHERE o.epoch=? AND o.market=?
        AND o.decided BETWEEN ? AND ? AND l.measured IS NULL""",
        (epoch,market,seen-60,seen-15)).fetchall()
    for previous,side,qty,px,frozen in pending:
        top = (depth.asks if side=="buy" else depth.bids)[0]
        if top.at < frozen+15 or depth.received<frozen+15:
            continue
        price = visible_price(depth,side,D(qty),seen)
        if price is not None and price<=0:
            continue
        sign = 1 if side=="buy" else -1
        slip = float((price/D(px)-1)*10000*sign) if price is not None else None
        db.execute("INSERT OR IGNORE INTO labels VALUES(?,?,?,?,?,?,?)",
                   (epoch,previous,market,side,seen,int(price is not None),slip))
    fill = result.get("receipt",{}).get("fill",{})
    screen = result.get("screen") or {}
    selected = screen.get("selected") or {}
    sizing = screen.get("sizing") or {}
    if sizing:
        db.execute("INSERT OR IGNORE INTO sizing_outcomes VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (epoch,cycle,market,sizing["side"],decided,sizing["requested_quantity"],
                    sizing["requested_quote"],sizing["venue_cash"],sizing["minimum_quote"],
                    result.get("reason") or result.get("status")))
    decision_side = fill.get("side") or selected.get("side") or sizing.get("side") or result.get("side")
    sides = [decision_side] if decision_side in ("buy","sell") else ["buy","sell"]
    for side in sides:
        px = depth.asks[0].price if side=="buy" else depth.bids[0].price
        step = D(str(row["quantity_step"]))
        qty = D(str(fill.get("quantity") or selected.get("quantity") or 0))
        source = "proposed_quantity"
        if qty <= 0 and sizing:
            qty=D(sizing["requested_quantity"])
            source="model_requested_quantity"
        if qty <= 0 and not sizing:
            qty = (D(10)/px/step).to_integral_value(rounding=ROUND_FLOOR)*step
            source = "standard_probe_10_"+row["quote"]
        if qty<=0 or qty<D(str(row["min_quantity"])) or qty*px<D(str(row["min_quote"])):
            continue
        sized_fee=fee if source.startswith("standard_probe") else max(float(FEE),
            float(entry_reserve(row,settlement=row["quote"])[0][0])/10000,
            MIN_FEE_CENTS/100/float(qty*px))
        vector=book_features+[sized_fee]+circuit
        key = None
        expires = bars[-1][0]+330
        local_target = (result.get("screen") or {}).get("allocation_trace",{}).get("effective_target")
        if decision_side==side and expires > time.time()+50 and local_target is not None:
            # Use the exact native circuit. Do not compete for quota with a different
            # angle pair for the same bars. No physical submission in this observer.
            from backend.native_quantum import prepare
            op=prepare(epoch,market,side,bars,seen)
            if op and time.time()+50<expires:
                key=op[0]
                belenos_decision.offer(directory,op,market,side,time.time(),True)
        db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (epoch,cycle,market,seen,decided,side,result.get("status"),result.get("reason"),
             result.get("receipt",{}).get("request_id"),str(qty),source,str(px),
             json.dumps(vector,allow_nan=False),key,expires,local_target))


def reconcile(db,directory):
    from engines.quantum.belenos_live import FILE, physical_quality
    path = directory/FILE
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.2)) as source:
        from learning.native_provider_readouts import collect
        collect(db,source)
        for key,market,side,expires in db.execute("""SELECT DISTINCT physical_hash,market,side,expires
            FROM observations WHERE physical_hash IS NOT NULL AND physical_hash NOT IN
            (SELECT hash FROM hardware) AND expires>? ORDER BY expires DESC LIMIT 100""",(time.time()-86400,)):
            row = source.execute("""SELECT o.spec,r.backend,r.job_id,r.received,r.counts,r.quality
                FROM opportunities o JOIN submissions s USING(input_hash) JOIN results r USING(input_hash)
                WHERE o.input_hash=? AND o.instrument=? AND r.instrument=o.instrument AND o.side=?
                AND r.side=o.side AND r.expires=o.expires AND r.expires=? AND s.state='completed'
                AND s.job_id=r.job_id AND r.backend='qpu:belenos' AND o.created<=s.started
                AND s.started<=r.received""",(key,market,side,expires)).fetchone()
            if row:
                from uuid import UUID
                if str(UUID(row[2]))!=row[2]:
                    continue
                spec=json.loads(row[0])
                if digest([market,side,spec])!=key:
                    continue
                counts=json.loads(row[4])
                quality=physical_quality(spec,counts,json.loads(row[5]).get("provider_shots"))
                if quality.get("accepted"):
                    from learning.native_shadow_circuits import pauli_z
                    n=len(spec["probabilities"])
                    width=(n-1).bit_length()
                    weights=[counts.get(format(i,"0"+str(width)+"b"),0)/sum(counts.values()) for i in range(n)]
                    db.execute("INSERT OR REPLACE INTO projections VALUES(?,?,?)",
                               (key,json.dumps(pauli_z(spec["probabilities"])),json.dumps(pauli_z(weights))))
                db.execute("INSERT OR IGNORE INTO hardware VALUES(?,?,?,?,?,?,?)",
                           (key,row[1],row[2],row[3],quality.get("target_pct"),int(quality["accepted"]),expires))


class Observer:
    def __init__(self,directory,epoch,stop):
        self.queue=Queue(32)
        self.directory=directory
        self.epoch=epoch
        self.stop=stop
        self.dropped=0
        self.summary={}
        self.closed=threading.Event()
        self.intake=threading.Lock()
        self.thread=threading.Thread(target=self.run,name="native-shadow-study",daemon=True)
        self.thread.start()

    def close(self):
        with self.intake:
            self.closed.set()
        self.thread.join()

    def submit(self,*event):
        with self.intake:
            if self.closed.is_set():
                self.dropped+=1
                return
            try:
                self.queue.put_nowait(event)
            except Full:
                self.dropped+=1

    def run(self):
        try:
            with closing(sqlite3.connect(self.directory/"native-shadow.sqlite3",timeout=1)) as db:
                db.executescript(SCHEMA)
                last=0
                previous_cycle=None
                next_archive=0
                archive={}
                live_fit=None
                next_fit=0
                next_models=0
                scores={}
                while not self.closed.is_set() or not self.queue.empty():
                    try:
                        event=self.queue.get(timeout=1)
                    except Empty:
                        continue
                    try:
                        with db:
                            if previous_cycle is not None and event[0]!=previous_cycle:
                                from learning.native_shadow_basket import capture
                                capture(db,self.epoch,previous_cycle)
                            previous_cycle=event[0]
                            record(db,self.directory,self.epoch,*event)
                            # Commit queued observations before exit; model fits reload from this journal.
                            if self.stop.is_set() or self.closed.is_set():
                                continue
                            from learning.native_shadow_models import fit_depth,freeze_depth
                            if time.monotonic()>=next_fit:
                                live_fit=fit_depth(db,self.epoch,time.time())
                                next_fit=time.monotonic()+300
                            if live_fit:
                                freeze_depth(db,self.epoch,event[0],event[1]["market_key"],live_fit,time.time())
                        if time.monotonic()-last>=60:
                            with db:
                                reconcile(db,self.directory)
                            n,markets=db.execute("SELECT count(*),count(DISTINCT market) FROM observations WHERE epoch=?",(self.epoch,)).fetchone()
                            labeled,feasible=db.execute("SELECT count(*),coalesce(sum(feasible),0) FROM labels WHERE epoch=?",(self.epoch,)).fetchone()
                            physical=db.execute("""SELECT count(DISTINCT h.job) FROM hardware h
                                JOIN observations o ON o.physical_hash=h.hash WHERE o.epoch=?""",(self.epoch,)).fetchone()[0]
                            physical+=db.execute("""SELECT count(*) FROM provider_readouts r WHERE EXISTS
                                (SELECT 1 FROM observations o WHERE o.physical_hash=r.hash AND o.epoch=?)""",(self.epoch,)).fetchone()[0]
                            trace=db.execute("""SELECT o.market,o.side,o.request,o.local_target,h.backend,h.job,
                                CASE WHEN h.job IS NULL THEN 'pendiente de evidencia'
                                WHEN h.received>o.decided OR h.expires<=o.decided THEN 'tardía'
                                WHEN h.accepted=0 THEN 'calidad insuficiente'
                                WHEN abs(o.local_target-h.target/100.0)<0.000001 THEN 'coincide'
                                ELSE 'objetivo diferente en simulación comparativa' END
                                FROM observations o LEFT JOIN (SELECT hash,backend,job,received,expires,accepted,target FROM hardware UNION ALL SELECT hash,backend,job,received,expires,accepted,target FROM provider_readouts) h ON h.hash=o.physical_hash
                                WHERE o.epoch=? AND o.physical_hash IS NOT NULL ORDER BY o.decided DESC,(h.received<=o.decided AND o.decided<h.expires AND h.accepted=1) DESC,h.received DESC LIMIT 1""",(self.epoch,)).fetchone()
                            if time.monotonic()>=next_models:
                                from learning.native_shadow_models import execution
                                scores=execution(db,self.epoch)
                                next_models=time.monotonic()+1800
                            if time.monotonic()>=next_archive:
                                from learning.native_shadow_models import historical,tail_study
                                from learning.native_shadow_exits import review
                                next_archive=time.monotonic()+3600
                                if (self.directory/"forward-model-native-v94.sqlite3").is_file():
                                    archive=dict(returns=historical(self.directory),tails=tail_study(self.directory),
                                                 baby=review(self.directory,"gate:BABY_USDT"))
                                    from learning.native_exit_variants import variants
                                    with closing(sqlite3.connect((self.directory/"paper_v2.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as ledger:
                                        ledger.execute("BEGIN")
                                        archive["at_exits"]=variants(ledger,"gate:AT_USDT")
                                        from learning.exit_trial import report
                                        archive["paired_exits"]=report(ledger,time.time())
                                    with db:
                                        db.execute("INSERT INTO validation VALUES(?,?,?)",
                                                   (self.epoch,time.time(),json.dumps(dict(archive=archive,execution=scores),allow_nan=False)))
                            self.summary=dict(archive=archive,execution_validation=scores,last_trace=list(trace) if trace else None,observations=n,markets=markets,labels=labeled,
                                feasible=feasible,physical_jobs=physical,dropped=self.dropped,asof=time.time())
                            last=time.monotonic()
                    except (ValueError,TypeError,KeyError,ArithmeticError,OSError,sqlite3.Error):
                        logging.getLogger(__name__).exception("Native shadow observation deferred")
        except (OSError,sqlite3.Error):
            logging.getLogger(__name__).exception("Native shadow store unavailable")
