"""Broker lot comparisons in the existing observer, including misses and expirations."""
from collections import Counter, defaultdict
import json

from strategies import market_terms as terms


def schedule(db,epoch,cycle,market,entry):
    # Reuse a scheduled observation for this market where possible. One *additional*
    # sample per venue and horizon per bar, even if other markets are constantly busy.
    z = entry.get("market129")
    if not z or z["version"] != terms.VERSION or z["market"] != market:
        return
    for h in z["horizons"]:
        if h == 300:
            continue
        db.execute("""INSERT OR IGNORE INTO cost_watch(epoch,bar,seconds,arm,market,cycle,due)
                      VALUES(?,?,?,?,?,?,?)""",
                   (epoch,z["bar"],h,"lot:"+z["venue"],market,cycle,entry["at"]+h))


def samples(db,epoch,start,now):
    rows = db.execute("""
        SELECT market,decided,json_extract(entry,'$.market129'),state,measured,
               json_extract(outcome,'$.received'),json_extract(outcome,'$.bids[0]')
        FROM probes WHERE epoch=? AND due>=? AND due<? AND json_type(entry,'$.market129')='object'
        ORDER BY decided,cycle
    """,(epoch,start+300,now+300))
    seen=set()
    for market,at,raw,state,stamp,received,bid in rows:
        z=json.loads(raw)
        key=market,z["bar"]
        if key in seen or market!=z["market"]:
            continue
        seen.add(key)
        yield 300,z,at+300,state,stamp,received,bid
    for market,h,raw,due,state,stamp,received,bid in db.execute("""
        SELECT w.market,w.seconds,json_extract(p.entry,'$.market129'),w.due,w.state,w.measured,
               json_extract(w.outcome,'$.received'),json_extract(w.outcome,'$.top')
        FROM cost_watch w JOIN probes p USING(epoch,market,cycle)
        WHERE w.epoch=? AND w.bar>=? AND p.decided<? AND json_type(p.entry,'$.market129')='object'
    """,(epoch,start,now)):
        z=json.loads(raw)
        if z["market"]==market:
            yield h,z,due,state,stamp,received,bid


def summary(db,epoch,start,now):
    groups=defaultdict(Counter)
    for h,z,due,state,stamp,received,bid in samples(db,epoch,start,now):
        if z["version"]!=terms.VERSION or h not in z["horizons"]:
            continue
        pending=due>now or (state=="pending" and now<=due+30)
        value=None
        if (state=="measured" and bid and received and stamp and
                due<=received<=stamp<=min(now,due+30)):
            value=terms.evaluate(z,json.loads(bid),due,stamp)
        for name in ["all",*z["signals"]]:
            g=groups[z["venue"],h,name]
            if pending:
                g["pending"]+=1
            elif value is None:
                g["missing"]+=1
            else:
                g["n"]+=1
                g["wins"]+=int(value["net"]>0)
                for k in ("bps","stress_bps"):
                    g[k]+=value[k]
    rows=[]
    for (venue,h,name),g in sorted(groups.items()):
        n=g["n"]
        rows.append(dict(venue=venue,minutes=h//60,rule=name,n=n,wins=g["wins"],
                         pending=g["pending"],missing=g["missing"],
                         net=round(float(g["bps"]/n),3) if n else None,
                         stress=round(float(g["stress_bps"]/n),3) if n else None))
    return dict(rows=rows,execution=False,version=terms.VERSION)
