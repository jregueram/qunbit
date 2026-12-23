"""Early, bounded physical consultation for native public paper signals."""
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore, Lock
import logging
import json
import time
from pathlib import Path
from agents.quantum_allocation import assess, AUTONOMOUS_TARGETS, MODEL_NAME
from engines.quantum import belenos_decision, paper_limits
from engines.quantum.physical import digest, bar_hash, Physical
from paper_trading.v2_market import stamp
from contextlib import closing
import sqlite3
from paper_trading.native_cutover_preflight import fingerprint

_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix="native-qpu-offers")
_slots=BoundedSemaphore(12)
_lock=Lock()
_ready={}
_pending=set()


def prepare(epoch,market,side,bars,now,physical=None):
    if side not in ("buy","sell") or not market.startswith(("kraken:","mexc:","gate:")):
        return
    # Match the 32 actual circuit inputs used by assess and native_shadow.
    # The separate cache key still binds the full forecast history.
    bars=bars[-32:]
    expires=bars[-1][0]+330
    opinion=assess(bars,now,AUTONOMOUS_TARGETS)
    if not opinion.get("probabilities") or now>=expires:
        return
    from engines.quantum.native_angles import calibrated,resolvable
    opinion=calibrated(opinion,AUTONOMOUS_TARGETS)
    spec={k:opinion[k] for k in ("energies","probabilities","gamma","beta","last_close_utc")}
    spec.update(hash=bar_hash(market,epoch,bars,autonomous=True),model_version=3,model_name=MODEL_NAME,
                targets_pct=list(AUTONOMOUS_TARGETS))
    if not resolvable(spec):
        return
    if physical is not None and physical.enabled and expires>time.time()+50:
        report=physical.prepare(dict(assets={market:opinion},source=epoch,model_version=3,
            model_name=MODEL_NAME,targets_pct=list(AUTONOMOUS_TARGETS),asof=stamp(now)),{market:bars})
        batch=report["proposal_batch_hash"]
        if batch==digest({market:spec}):
            physical.request(batch,market,side,0,0,speculative=True)
    return digest([market,side,spec]),expires,spec


def ibm_readout(root,market,side,op,now):
    path=root/"qpu-evidence.sqlite3"
    if not path.is_file() or not now<op[1]:
        return []
    key=digest({market:op[2]})
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=0)) as db:
            db.row_factory=sqlite3.Row
            row=db.execute("""SELECT * FROM jobs WHERE input_hash=? AND status='completed'
                AND created<=completed AND completed<=? AND expires=? AND expires>?""",
                (key,now,op[1],now)).fetchone()
        if not row or not row["job_id"] or not row["backend"].startswith("ibm_") or any(
                x in row["backend"].lower() for x in ("simulator","fake","mock","aer")):
            return []
        if digest(json.loads(row["specs"]))!=key or digest([market,side,op[2]])!=op[0]:
            return []
        result=Physical._view(row)
        if result["asset_spec_hashes"].get(market)!=digest(op[2]):
            return []
        value=result["valid_assets"].get(market)
        if value and value["expires"]==op[1]:
            return [dict(provider="IBM Quantum",job_id=row["job_id"],backend=row["backend"],
                         instrument=market,side=side,input_hash=op[0],received=row["completed"],
                         expires=op[1],target_pct=value["target_pct"])]
    except (sqlite3.Error,OSError,KeyError,TypeError,ValueError,AttributeError):
        pass
    return []


def offer(authority,market,side,bars,now,physical=None):
    if not bars or side not in ("buy","sell") or not market.startswith(("kraken:","mexc:","gate:")):
        return
    root=Path(authority.directory).resolve()
    key=(root,authority.epoch_sha,market,side,fingerprint(bars))
    with _lock:
        if key in _pending or key in _ready or not _slots.acquire(False):
            return
        _pending.add(key)
    def run():
        try:
            op=prepare(key[1],market,side,bars,now,physical)
            if op and time.time()<op[1]:
                if time.time()+50<op[1]:
                    belenos_decision.offer(root,op,market,side,time.time(),True)
                with _lock:
                    for k in list(_ready):
                        if _ready[k][1]<=time.time():
                            del _ready[k]
                    if len(_ready)>=512:
                        del _ready[next(iter(_ready))]
                    _ready[key]=op
        except Exception as exc:
            logging.getLogger(__name__).warning("Native QPU offer deferred (%s)",type(exc).__name__)
        finally:
            with _lock:
                _pending.discard(key)
            _slots.release()
    _pool.submit(run)


def returned_market(authority, now, last):
    """Schedule one fresh check, blind to counts, quality and which way the QPU voted.

    A completed job can arrive after rotation has left its market. It grants no
    permission. Only consult() may admit the actual result on a matching order.
    """
    if getattr(authority, "scope", None) != "owner" or not getattr(authority, "operational", False):
        return None
    root=Path(authority.directory).resolve()
    bar=int(now//300)*300
    with _lock:
        active=[(market,op) for (path,epoch,market,side,_),op in _ready.items()
                if path==root and epoch==authority.epoch_sha and side=="buy"
                and op[1]==bar+330]
    if not active:return None
    native={op[0]:(m,op[1]) for m,op in active}
    ibm={digest({m:op[2]}):(m,op[1]) for m,op in active}
    matches=[]
    sources=[
        ("qpu-evidence.sqlite3",ibm,
         """SELECT input_hash,completed,expires FROM jobs
            WHERE status='completed' AND job_id IS NOT NULL AND created<=completed
              AND completed BETWEEN ? AND ? AND expires=?"""),
        ("belenos-live.sqlite3",native,
         """SELECT input_hash,received,expires FROM provider_results
            WHERE job_id IS NOT NULL AND received BETWEEN ? AND ? AND expires=?"""),
        ("belenos-live.sqlite3",native,
         """SELECT input_hash,received,expires FROM results
            WHERE backend='qpu:belenos' AND job_id IS NOT NULL AND received BETWEEN ? AND ? AND expires=?""")]
    for name,index,sql in sources:
        try:
            with closing(sqlite3.connect((root/name).as_uri()+"?mode=ro",uri=True,timeout=0)) as db:
                for k,t,expiry in db.execute(sql,(bar,now,bar+330)):
                    item=index.get(k)
                    if item and item[1]==expiry and last.get(item[0],0)<t:
                        matches.append((t,item[0]))
        except (OSError,sqlite3.Error):
            continue
    if not matches:return None
    try:
        # Never resubmit a ticket, including a refusal or an already closed trade.
        with authority.executor.transaction(write=False) as db:
            for at,market in sorted(matches):
                if not db.execute("""SELECT 1 FROM native_order_tickets WHERE expires>=?
                    AND json_extract(payload,'$.epoch_sha256')=?
                    AND json_extract(payload,'$.issued')>=?
                    AND json_extract(payload,'$.fill.market')=? LIMIT 1""",
                    (bar,authority.epoch_sha,bar,market)).fetchone():
                    return market,at
    except (OSError,sqlite3.Error):
        return None


def consult(authority,market,side,forecast,now,protected):
    if protected:
        return [],dict(status="protected_exit",binding=False)
    if not forecast:
        return [],dict(status="no_forecast",binding=False)
    root=Path(authority.directory).resolve()
    key=(root,authority.epoch_sha,market,side,forecast["bar_sha256"])
    with _lock:
        op=_ready.get(key)
    if not op or now>=op[1]:
        return [],dict(status="no_current_circuit",binding=False)
    rows=paper_limits.readings(root,op,market,side,now)
    rows.extend(ibm_readout(root,market,side,op,now))
    scope=dict(input_hash=op[0],binding=False,expires=op[1])
    if not rows:
        return [],dict(scope,status="no_timely_verified_readout")
    target=100*forecast["allocation_trace"]["effective_target"]
    limit=paper_limits.bound(rows,side)
    conflict=target>limit if side=="buy" else target<limit
    return rows,dict(scope,status="disagree" if conflict else "agree",target_pct=target,
                     physical_bound_pct=limit,providers=[x["provider"] for x in rows],
                     counterfactual_pct=limit if conflict else target)
