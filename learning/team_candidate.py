"""Prospective BTC-regime hypothesis for high-fee USDT probes; all arms are shadow."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3

from agents.opportunity_routing import MAX_AGE, _observations, advisory_read, as_epoch, hash_value
from agents.role_checks import SPECS

POLICY = "btc-sell-usdt-fee100-v1"
SCHEMA = """CREATE TABLE IF NOT EXISTS team_forward_candidates(
    signal TEXT PRIMARY KEY, policy TEXT NOT NULL, sealed REAL NOT NULL, plan TEXT NOT NULL,
    digest TEXT NOT NULL) WITHOUT ROWID"""


def register(db):
    import time
    db.execute(SCHEMA)
    db.execute("""CREATE TABLE IF NOT EXISTS team_forward_registrations(
        policy TEXT PRIMARY KEY, activated REAL NOT NULL) WITHOUT ROWID""")
    db.execute("INSERT OR IGNORE INTO team_forward_registrations VALUES(?,?)",(POLICY,time.time()))


def source_signal(directory, cutoff, observation):
    from pathlib import Path
    root = Path(directory)
    if observation:
        with closing(advisory_read(root/"agent-advisory.sqlite3")) as db:
            row = db.execute("""SELECT source_json FROM role_receipts
                WHERE cycle=? AND role=1 AND fingerprint=?""",
                (observation["cycle"],observation["fingerprint"])).fetchone()
        if row:
            mark = decode_source(row[0], cutoff)
            if mark and mark["fingerprint"] == observation["fingerprint"]:
                return mark
    path = root/"agents.sqlite3"
    if not path.is_file():
        return None
    with closing(advisory_read(path)) as db:
        # Only the latest few completed native observations are relevant in the five-minute window.
        rows = db.execute("""SELECT r.output,c.at,r.at FROM reviews r JOIN cycles c ON r.cycle=c.cycle
                             JOIN roles s ON s.id=r.role WHERE r.role=1 AND s.suspended=0
                             ORDER BY r.id DESC LIMIT 8""")
        for raw, cycle_time, review_time in rows:
            if all(as_epoch(timestamp) is not None and as_epoch(timestamp)<=cutoff
                   for timestamp in (cycle_time,review_time)):
                mark = decode_source(raw,cutoff)
                if mark:
                    return mark
    return None


def decode_source(raw, cutoff):
    source = json.loads(raw)
    at = as_epoch(source.get("data_at"))
    signal = (source.get("metrics") or {}).get("signals",{}).get("BTC")
    if source.get("status") == "funcional" and at is not None and cutoff-MAX_AGE <= at <= cutoff and signal in ("buy","sell","hold"):
        return {"btc_signal":signal,"data_at":at,"fingerprint":sha256(raw.encode()).hexdigest()}
    return None


def freeze_plan(db, directory, signal, market, proposed):
    row = db.execute("""SELECT json_extract(entry,'$.quote'),json_extract(facts,'$.entry_gross_cents'),
                 json_extract(facts,'$.reserved_entry_fee_cents'),json_extract(facts,'$.cost_evidence')
                 FROM entry_probes WHERE signal=?""",(signal,)).fetchone()
    from paper_trading.entry_calibration import COST_EVIDENCE
    quote, gross, fee, schedule = row if row else (None,None,None,None)
    high = (quote == "USDT" and schedule == COST_EVIDENCE and type(gross) is int and gross>0
            and type(fee) is int and fee>=0 and 2*fee*10000>=100*gross)
    plan = dict(policy=POLICY,signal=signal,market=market,proposed=proposed,quote=quote,gross_cents=gross,
                entry_fee_cents=fee,high_fee=high,model="PASS",mechanical="PASS",
                fee_only="WAIT" if high else "PASS",observation=None,native=None,same_source=False)
    if not high:
        return plan
    # BTC/CHF is the benchmark asset. A BTC observation is never represented as an altcoin forecast.
    try:
        observations = _observations(directory,{"market":"BTC/CHF","side":"buy","evidence":{"base":"BTC"}},[1],proposed)
    except (OSError,sqlite3.Error,TypeError,ValueError,KeyError):
        observations=[]
    observation=observations[0] if observations else None
    if observation:
        plan["observation"]=observation
        plan["model"]="WAIT" if observation["summary"] == SPECS[1][3][1] else "PASS"
    try:
        native=source_signal(directory,proposed,observation)
    except (OSError,sqlite3.Error,TypeError,ValueError,KeyError):
        native=None
    if native:
        plan["native"]=native
        plan["mechanical"]="WAIT" if native["btc_signal"]=="sell" else "PASS"
        plan["same_source"]=bool(observation and observation["fingerprint"]==native["fingerprint"])
    return plan


def save(db, signal, sealed, plan):
    started=db.execute("SELECT activated FROM team_forward_registrations WHERE policy=?",(POLICY,)).fetchone()
    if not started or plan["proposed"] < started[0]:
        return
    payload=dict(plan,sealed=sealed)
    db.execute("""INSERT OR IGNORE INTO team_forward_candidates VALUES(?,?,?,?,?)""",
               (signal,POLICY,sealed,json.dumps(payload,sort_keys=True),hash_value(payload)))


def load(db, since, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='team_forward_candidates'").fetchone():
        return {}
    result={}
    rows=db.execute("""SELECT c.signal,c.sealed,c.plan,c.digest FROM team_forward_candidates c
        JOIN team_forward_entries a USING(signal) WHERE c.policy=? AND a.sealed=c.sealed
        AND a.proposed>=? AND c.sealed<=?""",(POLICY,since,now))
    for signal,sealed,raw,digest in rows:
        plan=json.loads(raw)
        if plan.get("policy")==POLICY and plan.get("signal")==signal and plan.get("sealed")==sealed and hash_value(plan)==digest:
            result[signal]=plan
    return result


def empty():
    return dict(policy=POLICY,status="awaiting_observations",enrolled=0,high_fee=0,model_receipts=0,
                mechanical_receipts=0,model_abstentions=0,priced=0,matched_source_priced=0,
                activated_at=None,first_sealed=None,native_cents=None,challenger_cents=None,fee_only_cents=None,
                mechanical_cents=None,incremental_vs_native_chf=None,incremental_vs_fee_only_chf=None,
                incremental_vs_mechanical_chf=None,same_source_incremental_chf=None,
                compute_break_even_vs_mechanical_chf=None,positive_compute_cost_can_leave_gain=None,
                after_compute_incremental_chf=None)


def count(result, plan):
    result["enrolled"]+=1
    result["high_fee"]+=plan["high_fee"]
    result["model_receipts"]+=bool(plan["observation"])
    result["mechanical_receipts"]+=bool(plan["native"])
    result["model_abstentions"]+=plan["model"]=="WAIT"
    if result["first_sealed"] is None or plan["sealed"] < result["first_sealed"]:
        result["first_sealed"]=plan["sealed"]


def price(result,plan,net):
    result["status"]="paired_probe_outcomes"
    result["priced"]+=1
    for label, action in (("native","PASS"),("challenger",plan["model"]),("fee_only",plan["fee_only"]),
                          ("mechanical",plan["mechanical"])):
        key=label+"_cents"
        result[key]=(result[key] or 0)+(net if action=="PASS" else 0)
    for label in ("native","fee_only","mechanical"):
        result["incremental_vs_"+label+"_chf"]=(result["challenger_cents"]-result[label+"_cents"])/100
    result["compute_break_even_vs_mechanical_chf"]=result["incremental_vs_mechanical_chf"]
    result["positive_compute_cost_can_leave_gain"]=result["incremental_vs_mechanical_chf"]>0
    if plan["same_source"]:
        result["matched_source_priced"]+=1
        delta=(int(plan["model"]=="PASS")-int(plan["mechanical"]=="PASS"))*net
        cents=round((result["same_source_incremental_chf"] or 0)*100)
        result["same_source_incremental_chf"]=(cents+delta)/100
