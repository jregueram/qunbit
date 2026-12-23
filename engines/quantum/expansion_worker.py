"""Background coordinator. Exposes cached evidence and never holds an order session."""
from contextlib import closing
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from engines.quantum import expansion_dispatch as ledger
from learning import expansion_study as study

STATE="""CREATE TABLE IF NOT EXISTS market_questions(
 id TEXT PRIMARY KEY,market TEXT,cutoff REAL,deadline REAL,spec TEXT,score REAL,reason TEXT);
CREATE TABLE IF NOT EXISTS expansion_stats(name TEXT PRIMARY KEY,at REAL,body TEXT);
CREATE TABLE IF NOT EXISTS poll_schedule(id TEXT PRIMARY KEY,next_poll REAL);
CREATE TABLE IF NOT EXISTS route_attempts(
 experiment TEXT,route TEXT,checked REAL,next_attempt REAL,state TEXT,
 PRIMARY KEY(experiment,route));

"""
LOG=logging.getLogger(__name__)


def host_resources():
    import os
    import urllib.request
    info=dict(free_ram_mib=None,cpu_threads=os.cpu_count(),loaded_models=[],max_research_workers=1)
    try:
        import psutil
        info["free_ram_mib"]=psutil.virtual_memory().available//1048576
    except ImportError:
        if os.name=="nt":
            import ctypes
            class Memory(ctypes.Structure):
                _fields_=[("length",ctypes.c_uint32),("load",ctypes.c_uint32)]+[(k,ctypes.c_uint64) for k in
                    ("physical","free","page","available_page","virtual","available_virtual","extended")]
            m=Memory();m.length=ctypes.sizeof(m)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):info["free_ram_mib"]=m.free//1048576
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps",timeout=1) as response:
            models=json.loads(response.read(131072)).get("models",[])
        info["loaded_models"]=[dict(name=m.get("name"),context_tokens=m.get("context_length"),
            resident_bytes=m.get("size"),accelerator_bytes=m.get("size_vram")) for m in models[:20]]
    except (OSError,ValueError):pass
    return info


def preflight(directory,routes=None):
    """Portable and SDK test details stay on disk. HTTP reads do no circuit compilation."""
    entries=ledger.catalog()
    with closing(ledger.connect(directory)) as db,db:
        for slug in (routes or entries):
            module,meta=entries[slug]
            try:
                export=module.prepare(slug)
                if export.get("hardware_executed") is not False: raise ValueError("missing local attestation")
                report=dict(ok=True,format=export.get("format"),hash=ledger.digest(export),checks=export.get("checks"),
                            reference=export.get("reference"),entrypoint=meta.get("entrypoint"))
            except Exception as e:
                report=dict(ok=False,reason=type(e).__name__+": "+str(e)[:160])
            db.execute("INSERT OR REPLACE INTO local_checks VALUES(?,?,?)",(slug,time.time(),ledger.encode(report)))


def native_questions(directory,now):
    """Reuse only verified public circuit coefficients, never wallet or order fields."""
    from engines.quantum.free_pool import Proposal, readonly
    from engines.quantum.physical import digest
    from engines.quantum.belenos_live import FILE
    path=Path(directory)/FILE
    if not path.is_file():
        return []
    out=[]
    try:
        with closing(readonly(path)) as src:
            rows=src.execute("""SELECT input_hash,instrument,side,spec,expires FROM opportunities
                WHERE created BETWEEN ? AND ? AND expires>? AND expires<=? ORDER BY created DESC LIMIT 24""",
                (now-330,now,now+30,now+330)).fetchall()
        for key,market,side,raw,end in rows:
            spec=json.loads(raw)
            if (side not in ("buy","sell") or not market.startswith(("kraken:","gate:","mexc:"))
                    or digest([market,side,spec])!=key or spec.get("model_version")!=3):
                continue
            frozen={k:spec[k] for k in ("probabilities","energies","gamma","beta")}
            if any(not isinstance(frozen[k],list) or len(frozen[k])!=8 or
                   not all(ledger.finite(x) for x in frozen[k]) for k in ("energies","probabilities")):
                continue
            if not all(ledger.finite(frozen[k]) for k in ("gamma","beta")):
                continue
            out.append(Proposal(key,market,False,end,frozen))
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,AttributeError):
        return []
    return out


def questions(directory,db,now):
    from engines.quantum.free_pool import proposals
    results=[]
    for proposal in [*proposals(directory,now),*native_questions(directory,now)]:
        spec=proposal.spec
        energies=spec["energies"];probs=spec["probabilities"]
        span=max(energies)-min(energies)
        if span<=1e-12:continue
        opt={i for i,v in enumerate(energies) if abs(v-min(energies))<1e-12}
        modes={i for i,v in enumerate(probs) if abs(v-max(probs))<1e-12}
        disagreement=not bool(opt&modes)
        near=sum((v-min(energies))/span<=.15 for v in energies)
        score=2*int(disagreement)+min(near,4)/4
        why="discrepancia entre modos" if disagreement else ("alternativas próximas" if near>1 else "referencia de circuito")
        key=proposal.key
        db.execute("INSERT OR IGNORE INTO market_questions VALUES(?,?,?,?,?,?,?)",(key,proposal.instrument,now,
            proposal.expires,ledger.encode(spec),score,why))
        results.append((score,proposal))
    return sorted(results,key=lambda r:(-r[0],r[1].key))


def _host_interpreter():
    root=Path(__file__).resolve().parents[2]
    choices=(root/".venv/Scripts/python.exe",root/".venv/bin/python")
    return next((p for p in choices if p.is_file()),None)


def _host_task(operation,directory,now):
    if operation=="study":
        # Research and economics have different SDK dependencies from QPU transport.
        with closing(ledger.connect(directory)) as db,db:
            db.executescript(STATE)
            study.collect(directory,db,now)
        return study.economic(directory,now)
    if operation=="ibm":
        from engines.quantum.market_pool import cycle
        return cycle(directory)
    raise ValueError("unknown host research task")


def _host_call(operation,directory,now):
    python=_host_interpreter()
    if python is None or os.path.normcase(os.path.abspath(python))==os.path.normcase(os.path.abspath(sys.executable)):
        return _host_task(operation,directory,now)
    # Only the existing application interpreter is used, never a provider-supplied executable.
    proc=subprocess.run([str(python),"-B","-m","engines.quantum.expansion_worker",
        "--host-task",operation,"--data",str(Path(directory).resolve()),"--at",str(now)],
        cwd=Path(__file__).resolve().parents[2],capture_output=True,timeout=180 if operation=="ibm" else 60)
    if proc.returncode:
        # Keep raw SDK output private: it may contain account or network details.
        raise RuntimeError("host research subprocess failed: "+str(proc.returncode))
    return json.loads(proc.stdout)


def _health(directory,name,body,now=None):
    now=time.time() if now is None else now
    with closing(ledger.connect(directory)) as db,db:
        db.executescript(STATE)
        db.execute("INSERT OR REPLACE INTO expansion_stats VALUES(?,?,?)",(name,now,ledger.encode(body)))


def step(directory,*,now=None,send=True):
    directory=Path(directory); now=time.time() if now is None else now
    # No SQLite writer is held while a child evaluates history or probes resources.
    try:
        econ=_host_call("study",directory,now)
        _health(directory,"economic",econ,now)
        _health(directory,"study_health",dict(state="ok",at=now),now)
    except Exception as exc:
        _health(directory,"study_health",dict(state="error",error=type(exc).__name__,at=now),now)
        LOG.warning("Research history unavailable (%s)",type(exc).__name__)
    _health(directory,"host",host_resources(),now)
    with closing(ledger.connect(directory)) as db,db:
        db.executescript(STATE)
        ranked=questions(directory,db,now)
        row=db.execute("""SELECT r.id FROM reservations r LEFT JOIN poll_schedule p ON p.id=r.id
            WHERE r.state IN ('submitted','uncertain','dispatching') AND coalesce(p.next_poll,0)<=?
            ORDER BY coalesce(p.next_poll,0),r.created LIMIT 1""",(now,)).fetchone()
        if row and send:
            db.execute("INSERT OR REPLACE INTO poll_schedule VALUES(?,?)",(row[0],now+180))
    if row and send:
        ledger.poll(directory,row[0])
        return "reconciliation"
    if not send or not ranked:return "observed"
    return dispatch_ranked(directory,ranked,now)


def dispatch_ranked(directory,ranked,now,*,max_checks=6):
    """Bound admissions; an unavailable provider cannot monopolize a cycle."""
    catalog=ledger.catalog()
    ordered=sorted(catalog.items(),key=lambda item:(item[1][1].get("priority") or 99,item[0]))
    with closing(ledger.connect(directory)) as db:
        controlled={k:bool(v) for k,v in db.execute("SELECT route,enabled FROM route_controls")}
    checks=0
    pre_send={"pending_access","disabled","expired","quota_reserved","same_hardware_reserved"}
    for score,q in ranked:
        if score<.5 or q.expires<=now:continue
        for route,(_,meta) in ordered:
            if not controlled.get(route,False) or len(q.spec["energies"]) not in meta.get("market_spec_sizes",()):continue
            if meta.get("market_weekly_only") and not q.weekly:continue
            with closing(ledger.connect(directory)) as db:
                if db.execute("SELECT 1 FROM reservations WHERE route=? AND (experiment=? OR created>?)",(route,q.key,now-21600)).fetchone():continue
                if db.execute("SELECT 1 FROM route_attempts WHERE experiment=? AND route=? AND next_attempt>?",(q.key,route,now)).fetchone():continue
                frozen=db.execute("SELECT cutoff,spec,deadline FROM market_questions WHERE id=?",(q.key,)).fetchone()
            if frozen is None or frozen[1]!=ledger.encode(q.spec) or frozen[2]!=q.expires:continue
            if checks>=max_checks:return "shadow"
            checks+=1
            case=dict(spec=q.spec,cutoff=frozen[0],source_hash=q.key)
            try:
                result=ledger.dispatch(directory,route,case,experiment=q.key,deadline=q.expires)
                state=result["state"]
            except Exception:
                # A crash during attach may mean a physical send happened. Never
                # proceed to another submission until that reservation is reconciled.
                with closing(ledger.connect(directory)) as db:
                    reserved=db.execute("SELECT state FROM reservations WHERE experiment=? AND route=?",(q.key,route)).fetchone()
                if reserved:return "reconciliation"
                LOG.warning("Local QPU preparation/admission failed for %s",route)
                state="local_preflight_error"
            with closing(ledger.connect(directory)) as db,db:
                delay=q.expires if state in ("expired","same_hardware_reserved") else min(q.expires,now+300)
                db.execute("INSERT OR REPLACE INTO route_attempts VALUES(?,?,?,?,?)",(q.key,route,now,delay,state))
            if state not in pre_send and state!="local_preflight_error":return state
    return "shadow"



def cycle(directory):
    try:
        outcome=_host_call("ibm",directory,time.time())
        _health(directory,"ibm_cycle_health",dict(state="ok",outcome=outcome,at=time.time()))
    except Exception as exc:
        outcome="ibm_observer_error"
        _health(directory,"ibm_cycle_health",dict(state="error",error=type(exc).__name__,at=time.time()))
        LOG.warning("IBM research unavailable (%s)",type(exc).__name__)
    try:
        result=step(directory)
        _health(directory,"dispatch_health",dict(state="ok",outcome=result,at=time.time()))
    except Exception as exc:
        _health(directory,"dispatch_health",dict(state="error",error=type(exc).__name__,at=time.time()))
        LOG.warning("QPU federation cycle failed (%s)",type(exc).__name__)
    return outcome


def status(directory):
    entries=ledger.catalog()
    info={}; state={}; receipts={}; stats={}; counts={}; qcount=0; late=[]; questions_total=0; attempts={}
    path=Path(directory)/ledger.DB
    if path.is_file():
        with closing(study.read(path)) as db:
            db.row_factory=sqlite3.Row
            for row in db.execute("SELECT * FROM local_checks"):
                info[row["route"]]=dict(at=row["checked"],**json.loads(row["prepared"]))
            state={r[0]:bool(r[1]) for r in db.execute("SELECT route,enabled FROM route_controls")}
            for r in db.execute("""SELECT * FROM reservations ORDER BY created DESC"""):
                if r["route"] in receipts:continue
                value=json.loads(r["receipt"] or "{}")
                receipts[r["route"]]=dict(ledger.view(r),mode=r["mode"],physical_id=r["physical_id"],units=r["units"],
                    unit=r["unit"],allocation=r["allocation_id"],deadline=r["deadline"],cost_chf=value.get("cost_chf"),
                    shots=value.get("shots_accepted"),result=value.get("result"))
            names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "route_attempts" in names:
                for a in db.execute("SELECT route,checked,next_attempt,state FROM route_attempts ORDER BY checked DESC"):
                    attempts.setdefault(a["route"],dict(checked=a["checked"],next_attempt=a["next_attempt"],state=a["state"]))
            if "proposal_archive" in names:
                counts=dict(db.execute("SELECT action,count(*) FROM proposal_archive GROUP BY action"))
                qcount=db.execute("SELECT count(*) FROM (SELECT DISTINCT experiment,market FROM research_inputs)").fetchone()[0]
                late=[dict(r) for r in db.execute("""SELECT market,physical,remote,received,expires FROM research_inputs
                    WHERE received>expires AND source!='IBM-legacy-first-seen' ORDER BY received DESC LIMIT 8""")]
            if "expansion_stats" in names:
                stats={r[0]:json.loads(r[1]) for r in db.execute("SELECT name,body FROM expansion_stats")}
                questions_total=db.execute("SELECT count(*) FROM market_questions").fetchone()[0]
    from engines.quantum.expansion_installed import current
    legacy=current(directory)
    rows=[]
    for slug,(_,meta) in sorted(entries.items(),key=lambda p:(p[1][1].get("priority") or 99,p[0])):
        rows.append(dict(slug=slug,**{k:meta.get(k) for k in ("name","priority","provider","gateway","machine","pool",
            "unit","rights","access","blocker","activation","source","entrypoint")},enabled=state.get(slug,False),
            local=info.get(slug),latest=receipts.get(slug),established=legacy.get(slug),last_check=attempts.get(slug),existing=bool(meta.get("uses_existing_worker"))))
    return dict(routes=rows,archived=counts,priced_research_inputs=qcount,market_questions=questions_total,
                late=late,stats=stats,order_authority=False)

if __name__=="__main__":
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument("--host-task",choices=("study","ibm"),required=True)
    parser.add_argument("--data",type=Path,required=True)
    parser.add_argument("--at",type=float,required=True)
    args=parser.parse_args()
    print(ledger.encode(_host_task(args.host_task,args.data,args.at)),flush=True)
