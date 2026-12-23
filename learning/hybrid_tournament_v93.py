"""Independent paired shadow tournament, USD cash only, no execution authority.

One shared contemporaneous public quote per entry/exit. One episode at a time
prevents reusing the same virtual capital. Physical QI results never enter
this ledger. All policies are research policies, not promoted trading rules.
"""
import json, math, sqlite3, time, threading, logging
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D, ROUND_FLOOR
from queue import Queue, Empty, Full
from hashlib import sha256
from engines.quantum.tournament import probabilities

MODES=("A","B","C","E")
LABELS={"A":"Clasico exacto","B":"Comite multiagente","C":"QAOA simulado","E":"Hibrido local"}
SIZES=(0,5,10,15)
HORIZON=300
MAX_EXIT_LAG=120
SCHEMA="""
CREATE TABLE IF NOT EXISTS wallets(mode TEXT PRIMARY KEY, cash TEXT NOT NULL, peak TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS episodes(id TEXT PRIMARY KEY,market TEXT NOT NULL,bar INTEGER NOT NULL,
 at REAL NOT NULL,deadline REAL NOT NULL,state TEXT NOT NULL,snapshot TEXT NOT NULL,outcome TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS episode_market_bar ON episodes(market,bar);
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY,episode TEXT NOT NULL,mode TEXT NOT NULL,
 at REAL NOT NULL,body TEXT NOT NULL,UNIQUE(episode,mode));
CREATE TABLE IF NOT EXISTS calibration(mode TEXT PRIMARY KEY,n INTEGER NOT NULL,mean REAL NOT NULL,m2 REAL NOT NULL);
CREATE TABLE IF NOT EXISTS operational_observations(cycle TEXT NOT NULL,market TEXT NOT NULL,at REAL NOT NULL,
 status TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(cycle,market));
"""
LOG=logging.getLogger(__name__)
def enc(x):return json.dumps(x,sort_keys=True,separators=(",",":"),allow_nan=False)
def dec(x):return D(str(x))
def valid(x):return math.isfinite(float(x))
def cash(x):return str(dec(x).quantize(D(".00000001")))
def quote(q,now):
    if not q.current(now) or q.received_at is None:raise ValueError("stale_quote")
    return {k:str(getattr(q,k)) for k in ("bid","ask","bid_size","ask_size","bid_at","ask_at","received_at")}
def top_ok(q,t):
    times=[float(q[k]) for k in ("bid_at","ask_at","received_at")]
    return all(0<=t-x<=60 for x in times) and 0<dec(q["bid"])<=dec(q["ask"]) and min(dec(q["bid_size"]),dec(q["ask_size"]))>0

def fee(amount,fraction,minimum):
    from decimal import ROUND_CEILING
    return max(minimum,(amount*fraction).quantize(D(".01"),rounding=ROUND_CEILING))

def proposals(snapshot,history):
    q=snapshot["quote"];p=snapshot["bars"];m=float(p[-1]/p[-6]-1)
    returns=[b/a-1 for a,b in zip(p,p[1:])]
    sigma=(sum(x*x for x in returns)/len(returns))**.5
    spread=float((dec(q["ask"])-dec(q["bid"]))/((dec(q["ask"])+dec(q["bid"]))/2))
    friction=spread+2*float(snapshot["fee_fraction"])+2*float(snapshot["slippage"])
    if snapshot.get("currency")=="USDT":
        fx=snapshot["fx"]
        friction+=float((dec(fx["ask"])-dec(fx["bid"]))/((dec(fx["ask"])+dec(fx["bid"]))/2))+.009
    scores=[m*f/100-friction*f/100-2*sigma*(f/100)**2 for f in SIZES]
    exact=max(range(4),key=lambda j:(scores[j],-j))
    # one-hot QUBO, cardinality penalty and forecast-derived scores
    scale=max(.00001,max(abs(x) for x in scores))
    energies=[4*(mask.bit_count()-1)**2-sum(scores[i]/scale for i in range(4) if mask&(1<<i)) for mask in range(16)]
    best=None
    for g in range(8):
        for b in range(8):
            gamma=g*math.pi/4;beta=b*math.pi/16
            prob=probabilities(energies,4,gamma,beta)
            expectation=sum(x*y for x,y in zip(prob,energies))
            if best is None or expectation<best[0]:best=(expectation,prob,gamma,beta)
    _,prob,gamma,beta=best
    sim=max(range(4),key=lambda j:(prob[1<<j],-j))
    # Never label a missing committee opinion as agent evidence.
    committee=snapshot.get("committee")
    factor=float(committee["factor"]) if committee and not committee["veto"] else 0
    bsize=max((v for v in SIZES if v<=SIZES[exact]*factor),default=0)
    # Independent prior settled samples only; no same-episode update.
    w=0.5
    a=history.get("B");c=history.get("C")
    if a and c and min(a[0],c[0])>=30:
        diff=a[1]-c[1]
        w=.75 if diff>0 else .25 if diff<0 else .5
    hsize=max((v for v in SIZES if v<=factor*(w*SIZES[exact]+(1-w)*SIZES[sim])),default=0)
    # Fixed positive-edge condition for all simulated purchases.
    if max(scores)<=0:exact=sim=0;bsize=hsize=0
    return {"A":SIZES[exact],"B":bsize,"C":SIZES[sim],"E":hsize}, {
        "momentum":m,"volatility":sigma,"friction":friction,"scores":scores,
        "simulator":"exact_statevector_qaoa_p1","qaoa_gamma":gamma,"qaoa_beta":beta,
        "qaoa_feasible_probability":sum(prob[1<<i] for i in range(4)),
        "classical_weight":w,"calibration_samples":{k:v[0] for k,v in history.items()},
        "committee_available":committee is not None,"committee":committee}

class Tournament:
    def __init__(self,directory,*,lane="USD"):
        if lane not in ("USD","USDT"):raise ValueError("invalid research currency")
        self.lane=lane
        self.path=Path(directory)/("hybrid-learning-v93.sqlite3" if lane=="USD" else "hybrid-learning-usdt-v94.sqlite3")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with closing(self.connect()) as db,db:
            db.executescript(SCHEMA)
            db.executemany("INSERT OR IGNORE INTO wallets VALUES(?,'100.00','100.00')",[(m,) for m in MODES])
    def connect(self):
        db=sqlite3.connect(self.path,timeout=2)
        db.execute("PRAGMA journal_mode=WAL")
        return db
    def ingest(self,s):
        now=s["at"];market=s["market"]
        if s["currency"]!=self.lane or "CHF" in s["base"].upper() or not top_ok(s["quote"],now):return "ineligible"
        if self.lane=="USDT" and not valid_fx(s,now):return "ineligible_fx"
        if len(s["bars"])<6 or not all(valid(x) and x>0 for x in s["bars"]):return "ineligible"
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            pending=db.execute("SELECT id,market,deadline,snapshot FROM episodes WHERE state='open'").fetchone()
            if pending:
                ident,m,deadline,raw=pending
                if now>deadline+MAX_EXIT_LAG:
                    db.execute("UPDATE episodes SET state='unobservable',outcome=? WHERE id=?",(enc({"reason":"missed_exit_quote","at":now}),ident))
                elif market==m and now>=deadline:
                    if not self.finish(db,ident,json.loads(raw),s):return "exit_depth_wait"
                else:return "open"
            # B and E must be paired with actual committee evidence, not missing data.
            if s.get("exit_only"):return "exit_only"
            if s.get("committee") is None:return "waiting_committee"
            key=sha256(enc([market,s["bar"]]).encode()).hexdigest()
            if db.execute("SELECT 1 FROM episodes WHERE id=?",(key,)).fetchone():return "duplicate"
            # Restrict to one new shared observation per market bar (no repeated decisions).
            history={m:(n,mu) for m,n,mu in db.execute("SELECT mode,n,mean FROM calibration")}
            targets,meta=proposals(s,history)
            allocations={}
            for mode,amount,peak in db.execute("SELECT mode,cash,peak FROM wallets"):
                budget_usd=dec(amount)*D(targets[mode])/100
                # Preserve max drawdown and minimum fees; don't assume fills beyond visible depth.
                if dec(amount)<=dec(peak)*D(".85"):budget_usd=D(0)
                budget=quote_budget(s,budget_usd)
                q=s["quote"];ask=dec(q["ask"])*(1+dec(s["slippage"]))
                step=dec(s["step"]);minimum=dec(s["minimum_fee"]);fr=dec(s["fee_fraction"])
                qty=(min(dec(q["ask_size"]),max(D(0),budget-minimum)/(ask*(1+fr)))/step).to_integral_value(rounding=ROUND_FLOOR)*step
                gross=qty*ask;cost=fee(gross,fr,minimum) if qty else D(0)
                if qty<dec(s["min_quantity"]) or gross<dec(s["min_notional"]) or gross+cost>budget:qty=gross=cost=D(0)
                spent,fx_fee=usd_entry(s,gross+cost)
                if spent>budget_usd:qty=gross=cost=spent=fx_fee=D(0)
                allocations[mode]={"before":amount,"quantity":str(qty),"gross":str(gross),"fee":str(cost),"target_pct":targets[mode],
                    "usd_spent":str(spent),"entry_fx_fee_usd":str(fx_fee)}
            snapshot={**s,"allocations":allocations,"models":meta,"policy":"paired_v94_quote_explicit"}
            db.execute("INSERT INTO episodes VALUES(?,?,?,?,?,'open',?,NULL)",(key,market,s["bar"],now,now+HORIZON,enc(snapshot)))
            return "opened"
    def observe_operational(self,s):
        # Actual receipts are references only: never copy a simulation into production.
        with closing(self.connect()) as db,db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='timed_probes'").fetchone():
                db.execute("UPDATE timed_probes SET status=?,reason=? WHERE market=? AND bar=? AND cycle=? AND status IS NULL",
                           (s["status"],s.get("reason"),s["market"],s.get("bar"),s["cycle"]))
            db.execute("INSERT OR IGNORE INTO operational_observations VALUES(?,?,?,?,?)",
                (s["cycle"],s["market"],s["at"],s["status"],enc(s)))
    def next_exit(self,now):
        with closing(self.connect()) as db,db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT id,deadline,snapshot FROM episodes WHERE state='open'").fetchone()
            if row is None:return None
            if now>row[1]+MAX_EXIT_LAG:
                db.execute("UPDATE episodes SET state='unobservable',outcome=? WHERE id=?",
                           (enc({"reason":"missed_exit_quote","at":now}),row[0]))
                return None
            return json.loads(row[2]) if now>=row[1] else None
    def finish(self,db,ident,entry,exit):
        q=exit["quote"];bid=dec(q["bid"])*(1-dec(entry["slippage"]))
        if any(dec(x["quantity"])>dec(q["bid_size"]) for x in entry["allocations"].values()):return False
        results={}
        for m,a in entry["allocations"].items():
            qty=dec(a["quantity"]);before=dec(a["before"])
            gross=qty*bid;f=fee(gross,dec(entry["fee_fraction"]),dec(entry["minimum_fee"])) if qty else D(0)
            if qty and gross<=f:return False
            received,exit_fx_fee=usd_exit(exit,gross-f)
            if received is None:return False
            spent=dec(a.get("usd_spent",dec(a["gross"])+dec(a["fee"])))
            pnl=received-spent;after=before+pnl
            if after<0:raise ValueError("shadow_negative_cash")
            entry_fee_usd=dec(a["fee"])*(dec(entry["fx"]["ask"]) if self.lane=="USDT" else 1)
            exit_fee_usd=f*(dec(exit["fx"]["bid"]) if self.lane=="USDT" else 1)
            results[m]={"before":cash(before),"after":cash(after),"pnl":cash(pnl),"return":float(pnl/before),
                        "fees":cash(entry_fee_usd+exit_fee_usd+dec(a.get("entry_fx_fee_usd","0"))+exit_fx_fee),
                        "filled":bool(qty),"entry":a,"exit_gross":str(gross),"exit_fee":str(f),
                        "quote_currency":self.lane,"usd_received":str(received)}
        for m,x in results.items():
            db.execute("UPDATE wallets SET cash=?,peak=? WHERE mode=?",(x["after"],cash(max(dec(x["after"]),dec(db.execute("SELECT peak FROM wallets WHERE mode=?",(m,)).fetchone()[0]))),m))
            db.execute("INSERT INTO evidence(episode,mode,at,body) VALUES(?,?,?,?)",(ident,m,exit["at"],enc(x)))
            row=db.execute("SELECT n,mean,m2 FROM calibration WHERE mode=?",(m,)).fetchone() or (0,0.,0.)
            n,mu,m2=row;n+=1;diff=x["return"]-mu;mu+=diff/n;m2+=diff*(x["return"]-mu)
            db.execute("INSERT INTO calibration VALUES(?,?,?,?) ON CONFLICT(mode) DO UPDATE SET n=excluded.n,mean=excluded.mean,m2=excluded.m2",(m,n,mu,m2))
        before_mid=(dec(entry["quote"]["bid"])+dec(entry["quote"]["ask"]))/2
        after_mid=(dec(q["bid"])+dec(q["ask"]))/2
        label={"observed_mid_return":float(after_mid/before_mid-1),"forecast_momentum":entry["models"]["momentum"],
               "elapsed_seconds":exit["at"]-entry["at"],"source":"paired_observed_quotes",
               "not_a_fill":True,"quote_currency":self.lane}
        db.execute("UPDATE episodes SET state='settled',outcome=? WHERE id=?",(enc({"at":exit["at"],"quote":q,"fx":exit.get("fx"),"results":results,"forecast_label":label}),ident))
        return True

def report(directory,*,lane="USD"):
    p=Path(directory)/("hybrid-learning-v93.sqlite3" if lane=="USD" else "hybrid-learning-usdt-v94.sqlite3")
    result={"scope":"research_only","currency":"USD","quote_currency":lane,"execution_authority":False,"physical":"separate_synthetic_research","models":[]}
    qi=Path(directory)/"qi-independent-research/status.json"
    try:
        # Only sanitized status, never physical results or account credentials.
        v=json.loads(qi.read_bytes());result["tuna"]={k:v[k] for k in ("status","checked_at","backends","jobs","queue_verified","bell_receipt","receipt_error","collection_error") if k in v}
    except (OSError,ValueError,TypeError):result["tuna"]={"status":"not_checked"}
    if lane=="USD":
        from learning.paired15 import report as paired_report
        result["paired_15m"]=paired_report(directory)
        other=report(directory,lane="USDT")
        other.pop("tuna",None)
        result["usdt_research"]=other
    if not p.is_file():return result
    try:
        with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            result["episodes"]=dict(db.execute("SELECT state,count(*) FROM episodes GROUP BY state"))
            if lane == "USD":
                # Both currencies share the operational journal. Shadow episodes have separate databases.
                counts = db.execute("""SELECT json_extract(body,'$.currency'), status, count(*)
                                       FROM operational_observations GROUP BY 1, 2""")
                for currency, status, count in counts:
                    if currency in ("USD", "USDT"):
                        target = result if currency == "USD" else result["usdt_research"]
                        target.setdefault("operational_observations", {})[status] = count
                result.setdefault("operational_observations", {})
                result["usdt_research"].setdefault("operational_observations", {})
            result["calibration"]=dict((m,n) for m,n in db.execute("SELECT mode,n FROM calibration"))
            result["measured_forecast_labels"]=db.execute("SELECT COUNT(*) FROM episodes WHERE state='settled' AND json_type(outcome,'$.forecast_label')='object'").fetchone()[0]
            for m,amount,peak in db.execute("SELECT mode,cash,peak FROM wallets ORDER BY mode"):
                rows=[json.loads(r[0]) for r in db.execute("SELECT body FROM evidence WHERE mode=? ORDER BY id",(m,))]
                rets=[x["return"] for x in rows];wins=sum(max(0,float(x["pnl"])) for x in rows);loss=-sum(min(0,float(x["pnl"])) for x in rows)
                mu=sum(rets)/len(rets) if rets else None
                sd=(sum((x-mu)**2 for x in rets)/(len(rets)-1))**.5 if len(rets)>1 else 0
                downside=(sum(min(0,x)**2 for x in rets)/len(rets))**.5 if rets else 0
                high=100.;dd=0.
                for x in rows:
                    v=float(x["after"]);high=max(high,v);dd=max(dd,1-v/high)
                result["models"].append(dict(id=m,label=LABELS[m],cash_usd=float(amount),pnl_usd=float(dec(amount)-100),
                   observations=len(rows),fills=sum(x["filled"] for x in rows),fees_usd=sum(float(x["fees"]) for x in rows),
                   profit_factor=wins/loss if loss else None,drawdown_pct=dd*100,
                   sharpe_per_episode=mu/sd if sd else None,sortino_per_episode=mu/downside if downside else None,
                   mean_return=mu))
    except (sqlite3.Error,ValueError,TypeError,KeyError):result["status"]="temporarily_unavailable"
    return result

class Worker:
    def __init__(self,directory,engine=None):
        self.directory=Path(directory);self.engine=engine;self.queue=Queue(maxsize=24);self.stop=threading.Event()
        self.thread=threading.Thread(target=self.run,name="hybrid-paired-shadow",daemon=True)
    def start(self):
        self.thread.start()
        try:
            from learning.observer19 import launch
            launch(self)
        except Exception as exc:
            LOG.warning("Shadow observer unavailable %s",type(exc).__name__)
        try:
            from learning.watcher21 import launch as launch21
            launch21(self)
        except Exception as exc:
            LOG.warning("Independent shadow unavailable %s",type(exc).__name__)
        try:
            from learning.limit_watch22 import launch as launch22
            launch22(self)
        except Exception as exc:
            LOG.warning("Limit shadow unavailable %s",type(exc).__name__)
        try:
            from learning.watch_flow24 import launch as launch24
            launch24(self)
            from learning.share24 import SHARED
            if getattr(self,"observer24",None):
                SHARED.reset((getattr(self,"observer21",None),getattr(self,"observer22",None)))
        except Exception as exc:
            LOG.warning("Flow study unavailable %s",type(exc).__name__)
        try:
            from learning.tape_watch24 import launch as launch_tape
            launch_tape(self)
        except Exception as exc:
            LOG.warning("Trade learner unavailable %s",type(exc).__name__)
    def close(self):
        self.stop.set()
        self.thread.join(3)
        if getattr(self,"observer19",None):self.observer19.join(5)
        if getattr(self,"observer21",None):self.observer21.join(3)
        if getattr(self,"observer22",None):self.observer22.join(3)
        if getattr(self,"observer24",None):self.observer24.join(3)
        if getattr(self,"tape24",None):self.tape24.join(3)
    def offer(self,s):
        try:self.queue.put_nowait(s)
        except Full:pass
    def run(self):
        from learning import paired15
        tournament=Tournament(self.directory);usdt=Tournament(self.directory,lane="USDT")
        collector=paired15.Collector(self.engine.universe) if self.engine else None
        try:
            with closing(tournament.connect()) as db:
                db.executescript(paired15.SCHEMA)
                self.process(tournament,usdt,db,collector)
        finally:
            if collector:
                collector.close()

    def process(self,tournament,usdt,db,collector):
        from learning import paired15
        next_check=0;next_usdt=0
        while not self.stop.is_set():
            try:
                s=self.queue.get(timeout=1)
            except Empty:s=None
            try:
                if s:
                    if s.get("kind")=="operational_result":tournament.observe_operational(s)
                    elif 0<=time.time()-s["at"]<=10:
                        from learning.native_horizons95 import observe as observe_horizons
                        observe_horizons(self.directory,s)
                        from learning.timed_probes import observe as observe_probes
                        try:
                            readings=paired15.physical(self.engine,s)
                        except (ValueError, OSError, KeyError, TypeError, ArithmeticError, sqlite3.Error):
                            readings=[]
                        with db:
                            observe_probes(db,s,readings=readings,frozen_at=time.time())
                        (usdt if s.get("currency")=="USDT" else tournament).ingest(s)
                now=time.time()
                if collector:
                    if getattr(self,"observer24",None):
                        try:
                            from learning.share24 import SHARED
                            SHARED.coordinate(db,collector,now)
                        except Exception as exc:
                            LOG.warning("Shared research books unavailable %s",type(exc).__name__)
                    collector.tick(db,now)
                if now>=next_check:
                    next_check=now+15
                    for book in (tournament,usdt):
                        entry=book.next_exit(now)
                        if entry:
                            from paper_trading.native_l2_depth88 import fetch_l2
                            depth=fetch_l2(entry["catalog"])
                            fx=fx_snapshot(self.engine.universe) if book.lane=="USDT" and self.engine else None
                            at=time.time()
                            book.ingest({**entry,"at":at,"quote":quote(depth.top(at),at),"fx":fx,"exit_only":True})
                if self.engine and now>=next_usdt:
                    next_usdt=now+90
                    self.research_usdt(usdt,now)
            except (OSError,ValueError,ArithmeticError,sqlite3.Error,KeyError,TypeError) as e:
                from backend.local_diagnostics import location
                LOG.warning("Hybrid comparison deferred: %s",location(e))

    def research_usdt(self,tournament,now):
        # Independent virtual research does not require the principal wallet to
        # hold USDT. One public sample per 90 seconds; no writes to its ledger.
        with closing(tournament.connect()) as db:
            if db.execute("SELECT 1 FROM episodes WHERE state='open'").fetchone():return
        catalog=self.engine.universe;funded={(v,"USDT") for v in ("kraken","gate","mexc")}
        rows=catalog.shortlist(now,limit=5,funded=funded)+catalog.research_rotation(now,limit=3,funded=funded)
        rows=[r for r in rows if r.get("manual_available") and r.get("base") not in ("USD","USDT") and "CHF" not in str(r.get("base","")).upper()]
        if not rows:return
        row=rows[int(now//90)%len(rows)]
        from paper_trading.universe_strategy import candles
        from paper_trading.native_l2_depth88 import fetch_l2
        bars=[r[:3] for r in candles(row,time.time,count=64)]
        fx=fx_snapshot(catalog);depth=fetch_l2(row);at=time.time()
        p=self.directory/"paper_v2.sqlite3"
        with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=.25)) as db:
            cycle=db.execute("SELECT id FROM native_runtime_cycles WHERE status='observed' ORDER BY id DESC LIMIT 1").fetchone()
        if cycle:
            capture(self,row,bars,depth,self.engine.registry,cycle[0],at,fx=fx)

def fx_snapshot(catalog):
    from paper_trading.native_l2_depth88 import fetch_l2
    row=catalog.lookup("kraken:USDTZUSD",time.time())
    if not row or (row.get("base"),row.get("quote"))!=("USDT","USD"):return None
    d=fetch_l2(row);now=time.time()
    return quote(d.top(now),now)

def valid_fx(s,now):
    try:return bool(s.get("fx") and top_ok(s["fx"],now))
    except (ValueError,TypeError,KeyError,ArithmeticError):return False

def quote_budget(s,budget):
    if s["currency"]=="USD":return budget
    fx=s["fx"];ask=dec(fx["ask"])*D("1.0005")
    return min(dec(fx["ask_size"]),max(D(0),budget-D(".05"))/(ask*D("1.004")))

def usd_entry(s,value):
    if not value:return D(0),D(0)
    if s["currency"]=="USD":return value,D(0)
    fx=s["fx"]
    if value>dec(fx["ask_size"]):raise ValueError("insufficient conversion depth")
    gross=value*dec(fx["ask"])*D("1.0005")
    charge=fee(gross,D(".004"),D(".05"))
    return gross+charge,charge

def usd_exit(s,value):
    if not value:return D(0),D(0)
    if s["currency"]=="USD":return value,D(0)
    fx=s["fx"]
    if value>dec(fx["bid_size"]):return None,D(0)
    gross=value*dec(fx["bid"])*D(".9995")
    charge=fee(gross,D(".004"),D(".05"))
    return (gross-charge,charge) if gross>charge else (None,D(0))

def capture(worker,row,bars,depth,registry,signal_cycle,now,*,fx=None):
    if worker is None or row.get("quote") not in ("USD","USDT") or "CHF" in str(row.get("base","")).upper():return
    if row["quote"]=="USDT" and not fx:return
    try:
        from paper_trading.entry_fees import entry_reserve
        if not bars or not 0<=now-bars[-1][0]<330 or any(not t<=k<=now for t,p,k in bars):return
        verdict=registry.committee_for_external(str(signal_cycle),row["market_key"],"buy",now=now,base=row["base"],venue=row["venue"])
        from backend.qwen_peer import source_roles
        committee=None if not verdict else {"factor":float(verdict.get("factor",0)),"veto":bool(verdict.get("veto")),
            "source_cycle":str(signal_cycle),"source_roles":source_roles(verdict)}
        if committee and not 0<=committee["factor"]<=1:return
        fr=max(.001,entry_reserve(row,settlement=row["quote"])[0][0]/10000)
        s=dict(signal_cycle=str(signal_cycle),at=now,bar=int(bars[-1][0]),market=row["market_key"],base=row["base"],currency=row["quote"],fx=fx,
            bars=[float(p) for t,p,k in bars[-32:]],closed_bars=[list(b) for b in bars[-142:]],quote=quote(depth.top(now),now),
            committee=committee,fee_fraction=fr,slippage=.0005,minimum_fee=".05",
            step=str(row["quantity_step"]),min_quantity=str(row["min_quantity"]),min_notional=str(row["min_quote"]),
            catalog={k:row[k] for k in ("venue","market_key","market_id","base","quote","manual_available")})
        worker.offer(s)
    except (ValueError,ArithmeticError,KeyError,TypeError,sqlite3.Error,OSError):pass


def observe_result(worker,row,bars,cycle,result,now):
    if worker is None:return
    try:
        # Keep only traceable metadata; no user account balances or credentials.
        receipt=result.get("receipt") or {}
        s=dict(kind="operational_result",cycle=str(cycle),market=row["market_key"],at=now,
               bar=int(bars[-1][0]) if bars else None,status=result.get("status","unknown"),
               reason=(result.get("decision") or {}).get("reason") or result.get("reason"),receipt_id=receipt.get("request_id"),currency=row.get("quote"),
               forecast_method=(result.get("forecast") or {}).get("method"),
               learned_version=(result.get("forecast") or {}).get("learned_version"))
        worker.offer(s)
    except (AttributeError,ValueError,TypeError,KeyError):pass
