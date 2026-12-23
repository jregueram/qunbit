"""Prospective 15/30/60-minute research; observed closed prices, never fills."""
from contextlib import closing
import json,math,sqlite3
from pathlib import Path
from statistics import fmean
from hashlib import sha256
HORIZONS=(3,6,12)
SCHEMA="""CREATE TABLE IF NOT EXISTS forecasts(
 market TEXT NOT NULL,bar INTEGER NOT NULL,horizon INTEGER NOT NULL, frozen REAL NOT NULL,
 target INTEGER NOT NULL,predicted REAL NOT NULL,receipt TEXT NOT NULL,
 realized REAL,observed REAL,PRIMARY KEY(market,bar,horizon))"""
def encode(x):return json.dumps(x,sort_keys=True,allow_nan=False,separators=(",",":"))
def estimate(prices,h):
    # Mature labels only; a simple shrinkage regression over prior momentum.
    rows=[(prices[i]/prices[i-3]-1,prices[i+h]/prices[i]-1) for i in range(3,len(prices)-h)]
    if len(rows)<24:return None
    mx=fmean(x for x,y in rows);my=fmean(y for x,y in rows)
    slope=sum((x-mx)*(y-my) for x,y in rows)/(sum((x-mx)**2 for x,y in rows)+.0001)
    return my+slope*(prices[-1]/prices[-4]-1-mx)
def observe(directory,s):
    bars=s.get("closed_bars") or [];now=s["at"]
    if len(bars)<40 or s["currency"] not in ("USD","USDT"):return
    if not all(len(x)==3 and all(math.isfinite(float(z)) for z in x) and x[1]>0 and x[0]<=x[2]<=now for x in bars):return
    if any(b[0]-a[0]!=300 for a,b in zip(bars,bars[1:])):return
    bar=int(bars[-1][0]);prices=[float(x[1]) for x in bars]
    if not 0<=now-bar<300:return
    labels={int(t):(p,k) for t,p,k in bars}
    path=Path(directory)/"native-horizons-v95.sqlite3"
    with closing(sqlite3.connect(path,timeout=3)) as db,db:
        # A multi-second aggregation for the dashboard must not block inserts.
        # The journal is local on this host and snapshots use SQLite backup.
        if db.execute("PRAGMA journal_mode").fetchone()[0]!="wal":
            db.execute("PRAGMA journal_mode=WAL")
        db.execute(SCHEMA)
        for t,h,target,raw,frozen in db.execute("SELECT bar,horizon,target,receipt,frozen FROM forecasts WHERE market=? AND realized IS NULL AND target<=?",(s["market"],bar)).fetchall():
            if target not in labels:continue
            p,known=labels[target];entry=json.loads(raw)
            if frozen<target<=known<=now:
                db.execute("UPDATE forecasts SET realized=?,observed=? WHERE market=? AND bar=? AND horizon=? AND realized IS NULL",
                           (float(p/entry["entry_close"]-1),now,s["market"],t,h))
        for h in HORIZONS:
            if db.execute("SELECT 1 FROM forecasts WHERE market=? AND bar=? AND horizon=?",
                          (s["market"],bar,h*300)).fetchone():
                continue
            prediction=estimate(prices,h)
            if prediction is None or not math.isfinite(prediction):continue
            receipt={"kind":"mature_label_ridge_research_v95","quote_currency":s["currency"],"entry_close":prices[-1],
                 "training_through":bar,"training_samples":len(prices)-h-3,"observed_at":now,
                 "fee_fraction":s["fee_fraction"],"input_sha256":sha256(encode(bars).encode()).hexdigest(),
                 "authority":False}
            if len(prices) > 40:
                receipt["prediction_40_bars"] = estimate(prices[-40:], h)
            db.execute("INSERT OR IGNORE INTO forecasts VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                 (s["market"],bar,h*300,now,bar+h*300,prediction,encode(receipt)))
def report(directory):
    p=Path(directory)/"native-horizons-v95.sqlite3"
    if not p.is_file():return []
    try:
        with closing(sqlite3.connect(p.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
            rows = db.execute("""
                SELECT horizon, count(*), count(realized), avg(abs(predicted-realized)),
                       avg(abs(realized)), count(short), count(realized*short),
                       avg(CASE WHEN short IS NOT NULL THEN abs(predicted-realized) END),
                       avg(abs(short-realized))
                FROM (SELECT horizon, predicted, realized,
                             json_extract(receipt, '$.prediction_40_bars') AS short
                      FROM forecasts)
                GROUP BY horizon ORDER BY horizon
            """)
            return [dict(minutes=h//60, predictions=n, matured=m, mae=err,
                         zero_return_mae=baseline, paired_predictions=paired,
                         paired_matured=completed, paired_full_mae=full_error,
                         paired_short_mae=short_error, scope="research_only")
                    for h,n,m,err,baseline,paired,completed,full_error,short_error in rows]
    except sqlite3.Error:return []
