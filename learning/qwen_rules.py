"""Prospective Qwen rules for the local paper wallet and free QPU workers."""
import json
import os
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path

VENUES = ("gate", "mexc", "kraken")
TRIAL_DAYS = 20
DAY = 86400


def location():
    return Path(os.environ.get("LOCALAPPDATA", ".")) / "Qunbit/qwen-audit"


@lru_cache(maxsize=1)
def _load(path, stamp):
    return json.loads(path.read_bytes())


def active(key, now):
    path = location() / "validated.json"
    try:
        entry = _load(path, path.stat().st_mtime_ns)[key]
        if entry["since"] <= now < entry["until"]:
            return entry["choice"]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def final_decision(market, side, at, quantity, readings, *, eligible_scope=True):
    """Apply the forward-tested venue rule to the exact expanded-market proposal."""
    venue = active("paper", at) if eligible_scope else None
    blocked = side == "buy" and venue is not None and market.partition(":")[0] == venue
    return dict(action="wait" if blocked else "pass", market=market,side=side,quantity=str(quantity),
                at=at,rule=venue,authority="validated_rule",physical=[
                    {k:r[k] for k in ("provider","job_id","backend","target_pct","expires","received","instrument","side","input_hash") if k in r}
                    for r in readings],
                reason="La regla validada aconseja esperar antes de comprar en esta plaza." if blocked else
                       "La cantidad propuesta respeta los límites de los procesadores cuánticos que han respondido a tiempo y supera los controles del motor." if readings else
                       "La propuesta cumple los controles de la cartera simulada. Las reglas vigentes permiten seguir con la revisión del precio.")


def record_decision(directory, key, decision):
    path=Path(directory)/"qwen-final.sqlite3"
    with closing(sqlite3.connect(path,timeout=1)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS decisions(id TEXT PRIMARY KEY,at REAL NOT NULL,body TEXT NOT NULL)""")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decision_history'").fetchone():
            db.execute("CREATE TABLE IF NOT EXISTS decision_history(id TEXT,at REAL NOT NULL,body TEXT NOT NULL,UNIQUE(id,at,body))")
            db.execute("INSERT OR IGNORE INTO decision_history SELECT id,at,body FROM decisions")
        db.execute("INSERT OR IGNORE INTO decision_history VALUES(?,?,?)",(key,decision["at"],json.dumps(decision,ensure_ascii=False)))
        from paper_trading.opportunity_recovery import can_set_decision
        raw=json.dumps(decision,ensure_ascii=False)
        if can_set_decision(db,key,decision,raw):
            db.execute("INSERT OR REPLACE INTO decisions VALUES(?,?,?)",(key,decision["at"],raw))


def margin(route, provider, now):
    value = active(route + "/" + provider, now)
    return int(value) if value in ("60", "120", "180", "240") else 0


def verdict(days, quantum):
    # One fixed test on the first twenty complete exposure days per candidate.
    first = sorted(days)[:TRIAL_DAYS]
    if len(first) < TRIAL_DAYS:
        return "testing"
    values = [days[d] for d in first]
    if quantum and any(lost for _, lost in values):
        return "rejected"
    return "active" if sum(x > 0 for x, _ in values) >= 18 and sum(x for x, _ in values) > 0 else "rejected"


def review(db, data, now, propose):
    from paper_trading.entry_calibration import COST_EVIDENCE
    db.execute("""CREATE TABLE IF NOT EXISTS rules(id INTEGER PRIMARY KEY, scope TEXT, choice TEXT,
        start REAL, status TEXT, activated REAL, UNIQUE(scope,choice))""")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS rule_changes(at REAL,scope TEXT,choice TEXT,status TEXT);
        CREATE TRIGGER IF NOT EXISTS qwen_rule_created AFTER INSERT ON rules BEGIN
            INSERT INTO rule_changes VALUES(NEW.start,NEW.scope,NEW.choice,NEW.status);
        END;
        CREATE TRIGGER IF NOT EXISTS qwen_rule_changed AFTER UPDATE OF status ON rules
          WHEN OLD.status IS NOT NEW.status BEGIN
            INSERT INTO rule_changes VALUES(unixepoch(),NEW.scope,NEW.choice,NEW.status);
        END;
    """)
    with closing(sqlite3.connect((data/"universe-strategy.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as src:
        probes = src.execute("""SELECT market,proposed,pnl FROM entry_probes WHERE representative=1 AND
            exit_at<=? AND pnl IS NOT NULL AND json_extract(facts,'$.cost_evidence')=? ORDER BY proposed""",(now,COST_EVIDENCE)).fetchall()
    history = defaultdict(list)
    for market, at, pnl in probes:
        history[market.partition(":")[0]].append((at,pnl))
    if history and not db.execute("SELECT 1 FROM rules WHERE scope='paper' AND status IN ('testing','active')").fetchone():
        used = {r[0] for r in db.execute("SELECT choice FROM rules WHERE scope='paper'")}
        options = [v for v in VENUES if history[v] and v not in used]
        if options:
            choice = propose({v:[len(history[v]),sum(p for _,p in history[v])] for v in options}, options)
            if choice in options:
                db.execute("INSERT INTO rules(scope,choice,start,status) VALUES('paper',?,?,'testing')",(choice,now))
    for route, provider, choice, start in db.execute("SELECT route,provider,choice,min(created) FROM proposals WHERE choice!='KEEP' GROUP BY route,provider,choice"):
        db.execute("INSERT OR IGNORE INTO rules(scope,choice,start,status) VALUES(?,?,?,'testing')",(route+"/"+provider,choice,start))
    snapshot = {}
    for rid,scope,choice,start,status,since in db.execute("SELECT * FROM rules WHERE status IN ('testing','active') ORDER BY id").fetchall():
        qpu = scope != "paper"
        if qpu:
            route,provider=scope.split("/",1)
            rows = [(at, -1 if outcome=="timely" else 1, int(outcome=="timely")) for at,outcome in db.execute(
                "SELECT started,outcome FROM events WHERE route=? AND provider=? AND budget<? AND started>?",(route,provider,int(choice),start))]
        else:
            rows = [(at,-pnl,0) for at,pnl in history[choice] if at>start]
        days = defaultdict(lambda:[0,0])
        for at,delta,loss in rows:
            if int(at//DAY)<int(now//DAY):
                days[int(at//DAY)][0]+=delta
                days[int(at//DAY)][1]+=loss
        if status=="testing":
            status=verdict(days,qpu)
            if status=="active" and db.execute("SELECT 1 FROM rules WHERE scope=? AND status='active'",(scope,)).fetchone():
                status="rejected"
            if status!="testing":
                since=now
                db.execute("UPDATE rules SET status=?,activated=? WHERE id=?",(status,since,rid))
        if status=="active":
            later=[delta for at,delta,_ in rows if at>since]
            if now>=since+7*DAY or (later and sum(later)<0):
                db.execute("UPDATE rules SET status='retired' WHERE id=?",(rid,))
            else:
                snapshot[scope]=dict(choice=choice,since=since,until=min(since+7*DAY,now+3600))
    db.commit()
    target=location()/"validated.json"
    tmp=target.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot),encoding="utf-8")
    tmp.replace(target)
    # Renewing the same rule lease does not require another publication.
    release_key=json.dumps({scope: [entry["choice"],entry["since"]] for scope,entry in snapshot.items()},sort_keys=True)
    db.execute("CREATE TABLE IF NOT EXISTS release_state(id INTEGER PRIMARY KEY, policy TEXT NOT NULL)")
    prior=db.execute("SELECT policy FROM release_state WHERE id=1").fetchone()
    if (prior and prior[0]!=release_key) or (not prior and snapshot):
        from backend.qwen_panel import request_release
        request_release()
    with db:
        db.execute("INSERT OR REPLACE INTO release_state VALUES(1,?)",(release_key,))
