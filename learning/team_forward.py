"""Prospective, costed comparisons on representative 15-minute entry opportunities."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import time

from agents.opportunity_routing import POLICY, advisory_read, hash_value, review

TABLE = """CREATE TABLE IF NOT EXISTS team_forward_entries(
 signal TEXT PRIMARY KEY, proposed REAL NOT NULL, sealed REAL NOT NULL, status TEXT NOT NULL,
 cycle TEXT, scenario TEXT, opinion TEXT, observed_models INTEGER, committee_hash TEXT, policy TEXT NOT NULL
 ) WITHOUT ROWID"""


def freeze(journal, directory, signal, market, proposed, units, gross, fee, selection):
    if not (Path(directory)/"agent-advisory.sqlite3").is_file():
        return
    proposal={"action":"pass","at":proposed,"side":"buy","market":market,"quantity":str(units),
        "evidence":{"route":"extended","gross_chf":str(gross/100),"fee_chf":str(fee/100),
                    "source_roles":selection.get("forward_source_roles",[])}}
    ballot=review(directory,signal,proposal,proposed,hash_value([signal,proposal]),enqueue=False)
    from learning.team_candidate import freeze_plan
    candidate = freeze_plan(journal,directory,signal,market,proposed)
    now=time.time()
    # The ballot must be sealed before any exit can be observed. A fresh quote will price
    # both arms through the existing forward calibration, with identical displayed size.
    if now < proposed or now>=proposed+900:
        return
    journal.execute(TABLE)
    inserted = journal.execute("INSERT OR IGNORE INTO team_forward_entries VALUES(?,?,?,?,?,?,?,?,?,?)",
        (signal,proposed,now,"with_specialist" if ballot["observed"] else "native_only",None,ballot["impact"],ballot["opinion"],
         ballot["observed"],ballot["digest"],POLICY))
    if inserted.rowcount:
        from learning.team_postseal import enroll
        enroll(journal, signal, market, now, proposed+900, ballot, candidate)
        from learning.expansion_study import freeze as freeze_physical
        freeze_physical(journal,directory,signal,market,proposed,now,ballot["opinion"])


def report(directory,now,*,since=0):
    from paper_trading.entry_calibration import COST_EVIDENCE
    path=Path(directory)/"universe-strategy.sqlite3"
    result={"policy":POLICY,"scope":"shadow_representative_buy_15m_optional_role_routing",
            "cohort_opportunities":0,"native_only":0,"with_specialist":0,"waiting_or_unpriced":0,"priced":0,
            "days":0,"kept":0,"missed_winners":0,"avoided_losers":0,
            "baseline_net_chf":0,"committee_net_chf":0,"incremental_chf":0,
            "baseline_mean_bps":None,"committee_mean_bps":None,"by_day":{},
            "status":"awaiting_forward_outcomes"}
    result["price_basis"] = "historical_proposal_book_before_ballot"
    result["since"] = since
    from learning.team_postseal import result as postseal_result, empty as empty_postseal
    result["postseal"] = empty_postseal()
    if not path.is_file():
        return result
    with closing(advisory_read(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='team_forward_entries'").fetchone():
            return result
        db.execute("BEGIN")
        result["postseal"] = postseal_result(db, now, since)
        rows=db.execute("""SELECT a.status,a.opinion,a.proposed,a.sealed,p.exit_at,
            json_extract(p.exit,'$.reserved_pnl_cents'),json_extract(p.exit,'$.reserved_capital_cents'),
            json_extract(p.facts,'$.cost_evidence'),p.reason
            FROM team_forward_entries a JOIN entry_probes p USING(signal)
            WHERE a.policy=? AND p.representative=1 AND a.proposed=p.proposed AND a.sealed<=?
            AND a.sealed>=a.proposed AND a.sealed<p.due AND a.proposed>=? ORDER BY a.sealed""",(POLICY,now,since)).fetchall()
    totals=defaultdict(int)
    sums=[0.,0.]
    by_day={}
    for state,vote,proposed,sealed,exit_at,net,capital,cost,reason in rows:
        if state not in ("with_specialist","native_only"):
            continue
        result[state]+=1
        result["cohort_opportunities"]+=1
        if (exit_at is None or not sealed<exit_at<=now or reason is not None or
                cost!=COST_EVIDENCE or net is None or not capital or capital<=0):
            result["waiting_or_unpriced"]+=1
            continue
        follow=vote=="PASS"
        result["priced"]+=1
        result["kept"]+=int(follow)
        result["missed_winners"]+=int(not follow and net>0)
        result["avoided_losers"]+=int(not follow and net<0)
        day=datetime.fromtimestamp(proposed,timezone.utc).date().isoformat()
        bucket=by_day.setdefault(day,{"n":0,"baseline_cents":0,"committee_cents":0})
        bucket["n"]+=1
        for i,(name,pnl) in enumerate((("baseline",net),("committee",net if follow else 0))):
            bucket[name+"_cents"]+=pnl
            totals[name]+=pnl
            sums[i]+=10000*pnl/capital
    if result["priced"]:
        result.update(status="observed",days=len(by_day),by_day=by_day,
                      baseline_net_chf=totals["baseline"]/100,committee_net_chf=totals["committee"]/100,
                      incremental_chf=(totals["committee"]-totals["baseline"])/100,
                      baseline_mean_bps=round(sums[0]/result["priced"],4),
                      committee_mean_bps=round(sums[1]/result["priced"],4))
    return result
