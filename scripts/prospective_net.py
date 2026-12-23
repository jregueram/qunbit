"""Read-only BTC/USD V3 challenger and a separate append-only proof ledger.

Only freshly sealed observations are eligible. Commit predictions first; a new
witness timestamp taken *after commit* must precede both exchange quote sides.
Each UTC day is an untouched evaluation cohort until the next day. No orders.
"""
import argparse
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
from math import exp, fsum
from pathlib import Path
import sqlite3
import time

from backend.authority import exclusive
from learning import netprob_study as v3

FILE = "paired-net-v1.sqlite3"
DAY = 86400
DDL = """
CREATE TABLE IF NOT EXISTS protocol(
 id INTEGER PRIMARY KEY CHECK(id=1), registered REAL NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(
 slot INTEGER PRIMARY KEY, source_sha TEXT NOT NULL, formed REAL NOT NULL,
 prediction TEXT NOT NULL, commitment TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS witnesses(
 slot INTEGER PRIMARY KEY REFERENCES candidates(slot), durable REAL NOT NULL,
 witness TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outcomes(
 slot INTEGER PRIMARY KEY REFERENCES candidates(slot), state TEXT NOT NULL,
 observed REAL NOT NULL, body TEXT NOT NULL, receipt TEXT NOT NULL);
"""


def protocol(use_river):
    return dict(version="paired-net-v1", mode="shadow", authority=False, currency="USD",
                period=v3.PERIOD, horizon=v3.HORIZON, control="empirical", utc_block_s=DAY,
                lookback=512, same_prices=True, threshold=.5, minimum_training=12,
                river=version("river") if use_river else None,
                source_sha=sha256(Path(v3.__file__).read_bytes()).hexdigest(),
                code_sha=sha256(Path(__file__).read_bytes()).hexdigest())


def open_ledger(work, now, policy):
    db = sqlite3.connect(work/FILE, timeout=.5)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(DDL)
        with db:
            db.execute("INSERT OR IGNORE INTO protocol VALUES(1,?,?)", (now,v3.encode(policy)))
        stored = db.execute("SELECT body FROM protocol").fetchone()[0]
        v3.check(stored==v3.encode(policy), "protocol_changed")
        return db
    except BaseException:
        db.close()
        raise


def reader(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.3)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def features(packet):
    x = packet["compact"]
    changes = x["returns_bps"]
    v3.check(len(changes)==12, "missing_inputs")
    def capped(v):
        return min(4.,max(-4.,float(v)))
    return dict(short=capped(fsum(changes[-3:])/100),trend=capped(fsum(changes)/200),
                volatility=capped((fsum(v*v for v in changes)/12)**.5/50),
                range=capped(x["range_bps"]/100), spread=capped(x["spread_bps"]/10),
                volume=capped(x["volume_ratio"] if x["volume_ratio"] is not None else 0),
                missing_volume=float(x["volume_ratio"] is None))


def training(src, cutoff):
    records = src.execute("""SELECT * FROM samples WHERE state='priced' AND observed<?
                             ORDER BY observed DESC LIMIT 512""",(cutoff,)).fetchall()
    data = []
    for row in reversed(records):
        v3.verify(row)
        packet,_ = v3.sealed(row)
        data.append((row["outcome_hash"],features(packet),int(row["net_cents"]>0)))
    return data


def candidates(q, rows, use_river):
    """Keep every frozen arm, including abstention during model warmup."""
    x = features(q)
    probs = {}
    history = [key for key,_,_ in rows]
    local = [(key,label) for key,f,label in rows if (x["range"]>.8)==(f["range"]>.8)]
    rate = (1+sum(y for _,_,y in rows))/(len(rows)+12)
    probs["conditional"] = (12*rate+sum(y for _,y in local))/(len(local)+12)
    if len(rows)>=12:
        # Bounded incremental logistic calibration with an explicit rare-event prior.
        bias = -2.3978952727983707
        weights = {k:0. for k in x}
        def logistic(f):
            z = bias+fsum(weights[k]*v for k,v in f.items())
            return 1./(1.+exp(-min(20.,max(-20.,z))))
        for _,f,y in rows:
            gradient = .025*(y-logistic(f))
            bias += gradient
            for k,v in f.items():
                weights[k] = .999*weights[k]+gradient*v
        probs["incremental_logit"] = logistic(x)
    resets = None
    if use_river and len(rows)>=12:
        from river import drift,linear_model,optim
        detector = drift.ADWIN(delta=.002)
        resets = 0
        def new():
            return linear_model.LogisticRegression(optimizer=optim.SGD(.025),intercept_init=-2.3978952727983707)
        model = new()
        for _,f,y in rows:
            detector.update((model.predict_proba_one(f)[True]-y)**2)
            if detector.drift_detected:
                model = new()
                resets += 1
            model.learn_one(f,bool(y))
        probs["river_adwin"] = model.predict_proba_one(x)[True]
    v3.check(all(0 <= y <= 1 for y in probs.values()), "invalid_prediction")
    return dict(p=probs,n_train=len(history),history_sha256=v3.digest(history),drift_resets=resets)


def observe(src, db, row, policy, clock):
    slot = row["slot"]
    if db.execute("SELECT 1 FROM candidates WHERE slot=?", (slot,)).fetchone():
        return
    if row["state"] != "sealed" or clock() >= row["sealed"]+45:
        return
    registered = db.execute("SELECT registered FROM protocol").fetchone()[0]
    if registered > row["sealed"]:
        return
    packet,_ = v3.sealed(row)
    cutoff = int(row["sealed"]//DAY)*DAY
    prediction = candidates(packet,training(src,cutoff),policy["river"] is not None)
    prediction["training_before"] = cutoff
    formed = clock()
    if not row["sealed"] <= formed < row["sealed"]+45:
        return
    source = row["fingerprint"]
    commitment = v3.digest([policy,slot,source,formed,prediction])
    with db:
        db.execute("INSERT INTO candidates VALUES(?,?,?,?,?)",
                   (slot,source,formed,v3.encode(prediction),commitment))
    durable = clock()
    with db:
        db.execute("INSERT INTO witnesses VALUES(?,?,?)",(slot,durable,v3.digest([commitment,durable])))


def proof(candidate,policy):
    p = v3.json.loads(candidate["prediction"])
    expected = v3.digest([policy,candidate["slot"],candidate["source_sha"],candidate["formed"],p])
    v3.check(expected==candidate["commitment"],"prediction_changed")
    durable = candidate["durable"]
    v3.check(durable is not None and durable>=candidate["formed"]
             and candidate["witness"]==v3.digest([expected,durable]),"invalid_witness")
    return p


def settle(src,db,policy,clock):
    pending = db.execute("""SELECT c.*,w.durable,w.witness FROM candidates c
        LEFT JOIN witnesses w USING(slot) LEFT JOIN outcomes o USING(slot)
        WHERE o.slot IS NULL""").fetchall()
    for candidate in pending:
        slot = candidate["slot"]
        row = src.execute("SELECT * FROM samples WHERE slot=?",(slot,)).fetchone()
        if row is None:
            continue
        result = {}
        try:
            p = proof(candidate,policy)
            v3.check(row["fingerprint"]==candidate["source_sha"] and row["sealed"]<=candidate["formed"],
                     "source_changed")
            if row["state"].endswith("_unpriced"):
                state = "unpriced"
            elif row["state"] in ("awaiting_exit","priced"):
                entry = v3.json.loads(row["entry"])
                book = v3.restore(entry["book"])
                if candidate["durable"] >= min(book.bid_at,book.ask_at,book.received_at):
                    state = "late"
                elif row["state"] == "awaiting_exit" or row["observed"] > clock():
                    continue
                else:
                    v3.verify(row)
                    _,base = v3.sealed(row)
                    state = "paired"
                    result = dict(source_outcome=row["outcome_hash"],net_cents=row["net_cents"],
                                  p=dict(base["p"],**p["p"]),buy_at=book.received_at,
                                  sell_at=row["observed"],volume=entry["units"])
            else:
                continue
        except (ValueError,ArithmeticError,KeyError,TypeError):
            state = "invalid"
        at = clock()
        receipt = v3.digest([candidate["commitment"],candidate["witness"],state,at,result])
        with db:
            db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?)",(slot,state,at,v3.encode(result),receipt))


def tick(directory,work,policy,clock=time.time):
    source = directory/v3.ROOT/v3.FILE
    if (directory/v3.ROOT/"paused").exists() or (work/"paused").exists():
        return 10.
    if not source.exists():
        return 1.
    with closing(reader(source)) as src, closing(open_ledger(work,clock(),policy)) as db:
        reg = src.execute("SELECT * FROM protocol").fetchone()
        v3.check(reg["code_hash"]==policy["source_sha"] and reg["config"]==v3.encode(v3.PROTOCOL),
                 "unknown_source")
        now = clock()
        phase = (now-reg["anchor"])%v3.PERIOD
        if phase < v3.GRACE+45:
            for row in src.execute("SELECT * FROM samples WHERE state='sealed' AND sealed>?",(now-45,)).fetchall():
                observe(src,db,row,policy,clock)
        settle(src,db,policy,clock)
        # Poll quickly only during the brief race between seal and entry.
        latest = src.execute("SELECT state FROM samples ORDER BY slot DESC LIMIT 1").fetchone()
        near = phase < v3.GRACE+45 and (not latest or latest[0] in ("reserved","sealed"))
        return .5 if near else min(12.,max(.25,v3.PERIOD-phase))


def summary(work):
    if not (work/FILE).is_file():
        return dict(status="not_registered")
    with closing(reader(work/FILE)) as db:
        reg = db.execute("SELECT * FROM protocol").fetchone()
        policy = v3.json.loads(reg["body"])
        v3.check(policy==protocol(policy["river"] is not None),"unknown_protocol")
        rows = db.execute("""SELECT c.*,w.durable,w.witness,o.state,o.observed,o.body,o.receipt
                FROM candidates c LEFT JOIN witnesses w USING(slot) LEFT JOIN outcomes o USING(slot)
                ORDER BY slot""").fetchall()
    states, scores = {}, {}
    for r in rows:
        state = r["state"] or "pending"
        states[state] = states.get(state,0)+1
        if state != "paired":
            continue
        proof(r,policy)
        data = v3.json.loads(r["body"])
        v3.check(r["receipt"]==v3.digest([r["commitment"],r["witness"],state,r["observed"],data]),
                 "result_changed")
        p, net = data["p"], data["net_cents"]
        for name,prob in p.items():
            s = scores.setdefault(name,dict(pairs=0,long=0,net_usd=0.,brier=0.,paired_empirical_brier=0.,
                                           excess_vs_empirical_usd=0.,excess_vs_cash_usd=0.))
            s["pairs"] += 1
            s["long"] += int(prob>.5)
            s["net_usd"] += net/100*int(prob>.5)
            s["excess_vs_empirical_usd"] += net/100*(int(prob>.5)-int(p["empirical"]>.5))
            s["excess_vs_cash_usd"] = s["net_usd"]
            s["brier"] += (prob-int(net>0))**2
            s["paired_empirical_brier"] += (p["empirical"]-int(net>0))**2
    for stats in scores.values():
        for name in ("brier","paired_empirical_brier"):
            stats[name] /= stats["pairs"]
    return dict(policy=policy,registered=reg["registered"],states=states,scores=scores,
                after_compute_usd=None,activation=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["watch","once","report"])
    parser.add_argument("--directory",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--work",type=Path,required=True)
    parser.add_argument("--river",action="store_true",help="Register River at first activation")
    args = parser.parse_args()
    if args.action=="report":
        print(v3.encode(summary(args.work)))
        return
    if args.work.resolve().is_relative_to(args.directory.resolve()):
        raise ValueError("Choose an independent work directory")
    policy = protocol(args.river)
    with exclusive(args.work/"lifecycle"):
        while True:
            try:
                wait = tick(args.directory,args.work,policy)
            except sqlite3.OperationalError:
                if args.action=="once":
                    raise
                wait = 5.
            if args.action=="once":
                break
            time.sleep(wait)


if __name__ == "__main__":
    main()

