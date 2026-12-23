"""Bounded follow-ups on the existing paper observer. No order or balance writes."""
from collections import Counter
import json
from decimal import Decimal as D
import sqlite3


SCHEMA = """
CREATE TABLE IF NOT EXISTS cost_watch(
 epoch TEXT, bar INTEGER, seconds INTEGER, arm TEXT, market TEXT, cycle INTEGER,
 due REAL, tries INTEGER DEFAULT 0, state TEXT DEFAULT 'pending', measured REAL, outcome TEXT,
 PRIMARY KEY(epoch,bar,seconds,arm), UNIQUE(epoch,market,bar,seconds));
CREATE INDEX IF NOT EXISTS cost_due ON cost_watch(epoch,state,due);
"""


def schedule(db,epoch,cycle,market,entry):
    """First signal per direction and one comparison without signals per bar and horizon."""
    from strategies import cost_edge as edge
    study = entry.get("cost128")
    if not study or study.get("version") != edge.VERSION:
        return
    for h in edge.HOLD[1:]:
        if str(h) not in study["forecasts"]:
            continue
        signal = any(str(h) in t["signals"] for t in study["tickets"].values())
        inverse = any(str(h) in t["inverse"] for t in study["tickets"].values())
        db.execute("""INSERT OR IGNORE INTO cost_watch(epoch,bar,seconds,arm,market,cycle,due)
                      VALUES(?,?,?,?,?,?,?)""",
                   (epoch,study["bar"],h,"signal" if signal else "inverse" if inverse else "control",
                    market,cycle,entry["at"]+h))


def tick(db,epoch,now,fetch,clock,*,dispatch=False):
    """One bounded slot. The worker interleaves this with primary five-minute probes."""
    if not db.execute("SELECT 1 FROM cost_watch WHERE epoch=? AND state='pending' AND due<=? LIMIT 1",
                      (epoch,now)).fetchone():
        return
    with db:
        db.execute("""UPDATE cost_watch SET state='expired',
                      outcome=coalesce(outcome,'{"error":"missed_deadline"}')
                      WHERE epoch=? AND state='pending' AND due<?""",(epoch,now-30))
    if not dispatch and db.execute("""SELECT 1 FROM probes WHERE epoch=? AND state='pending'
                     AND due<=? LIMIT 1""",(epoch,now+2)).fetchone():
        return
    # Stale cached FX quotes need a new tick. Avoid spending retries on the same book.
    job = db.execute("""SELECT rowid,market,due,tries FROM cost_watch WHERE epoch=?
                        AND state='pending' AND due<=? AND tries<5
                        AND (measured IS NULL OR measured+min(6,2*tries)<=? OR
                             json_extract(outcome,'$.error')='wrong_market')
                        ORDER BY due,rowid LIMIT 1""",(epoch,now,now)).fetchone()
    if not job:
        return
    rid,market,due,tries = job
    try:
        book = fetch(market)
        measured = clock()
        book.validate(measured)
        bid = book.bids[0]
        if book.market != market:
            raise ValueError("wrong_market")
        if not due <= book.received <= measured <= due+30 or not due <= bid.at <= measured:
            raise ValueError("outside_window")
        state = "measured"
        outcome = dict(received=book.received,top=[str(bid.price),str(bid.quantity),bid.at])
    except (ValueError,OSError,ArithmeticError,KeyError,TypeError,IndexError) as exc:
        measured = clock()
        code = str(exc) if str(exc) in {"wrong_market","outside_window","native_stale",
            "catalog_unavailable","missing_depth","provider_depth_missing"} else type(exc).__name__
        cap = 2 if code == "wrong_market" else 5
        state = "pending" if tries+1 < cap and measured < due+30 else "missing"
        outcome = dict(error=code)
    with db:
        db.execute("""UPDATE cost_watch SET tries=tries+1,state=?,measured=?,outcome=?
                      WHERE rowid=? AND epoch=? AND state='pending' AND tries=?""",
                   (state,measured,json.dumps(outcome),rid,epoch,tries))


def observations(db,epoch,start,now):
    rows = db.execute("""
        SELECT market,decided,json_extract(entry,'$.cost128'),state,measured,
               json_extract(outcome,'$.received'),json_extract(outcome,'$.bids[0]')
        FROM probes WHERE epoch=? AND state IN ('measured','pending','expired',
        'entry_unavailable','exit_depth_unavailable','exit_below_minimum')
        AND due>=? AND due<? AND json_type(entry,'$.cost128')='object' ORDER BY decided,cycle
    """,(epoch,start+300,now+300))
    seen = set()
    for market,at,raw,state,stamp,received,bid in rows:
        setup = json.loads(raw)
        key = market,setup["bar"]
        if key in seen:
            continue
        seen.add(key)
        yield 300,setup,at+300,state,stamp,received,bid
    for h,raw,due,state,stamp,received,bid in db.execute("""
        SELECT w.seconds,json_extract(p.entry,'$.cost128'),w.due,w.state,w.measured,
               json_extract(w.outcome,'$.received'),json_extract(w.outcome,'$.top')
        FROM cost_watch w JOIN probes p USING(epoch,market,cycle)
        WHERE w.epoch=? AND w.bar>=? AND p.decided<? AND json_type(p.entry,'$.cost128')='object'
    """,(epoch,start,now)):
        yield h,json.loads(raw),due,state,stamp,received,bid


def summary(db,epoch,start,now):
    """Only compare different sizes when every budget could buy and exit at the same top."""
    from strategies import cost_edge as edge
    groups = {}
    counts = Counter()
    for h,setup,due,state,stamp,received,bid in observations(db,epoch,start,now):
        if setup["version"] != edge.VERSION:
            continue
        counts["cases"] += 1
        if due > now or (state == "pending" and now <= due+30):
            counts["pending"] += 1
            continue
        if not (state in ('measured','entry_unavailable','exit_below_minimum','exit_depth_unavailable') and bid and received and stamp and
                due <= received <= min(stamp,due+30) and stamp <= now):
            counts["missing"] += 1
            continue
        levels = json.loads(bid)
        tickets = setup["tickets"]
        results = {n:edge.pnl(t,setup,levels,due,stamp) for n,t in tickets.items()}
        paired = len(results)==len(edge.BUDGETS) and None not in results.values()
        if paired:
            counts["paired"] += 1
        for n,t in tickets.items():
            selected = str(h) in t["signals"]
            inverse = str(h) in t["inverse"]
            g = groups.setdefault((h,int(n)),Counter())
            if selected:
                g["signals"] += 1
            if inverse:
                g["inverse"] += 1
            if results[n] is None:
                g["thin"] += 1
                continue
            bps = results[n]*10000/D(t["cost"])
            if paired:
                g["control"] += bps
                g["pairs"] += 1
            if selected:
                g["measured"] += 1
                g["wins"] += int(bps>0)
                g["net"] += bps
            if inverse:
                g["opposite"] += 1
                g["rebound_wins"] += int(bps>0)
                g["rebound"] += bps
    rows = []
    for (h,size),g in sorted(groups.items()):
        def mean(k,n):
            return round(float(g[k]/g[n]),2) if g[n] else None
        rows.append(dict(minutes=h//60,budget=size,pairs=g["pairs"],control_bps=mean("control","pairs"),
                         signals=g["signals"],measured=g["measured"],wins=g["wins"],
                         mean_bps=mean("net","measured"),thin=g["thin"],inverse=g["inverse"],
                         opposite=g["opposite"],rebound_wins=g["rebound_wins"],
                         rebound_bps=mean("rebound","opposite")))
    return dict(counts=dict(counts),rows=rows,execution=False)
