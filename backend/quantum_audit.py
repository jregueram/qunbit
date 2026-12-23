"""Read-only reconciliation. A physical measurement alone is not an order."""
from collections import Counter
from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3

from backend.verdicts import readonly
from engines.quantum import market_pool as ibm, provider_live, belenos_live, tuna_research93
from engines.quantum.physical import digest
from engines.quantum.team_evidence import model_evidence
from market_replay.qpu_receipt_trace import report as trace_report


def ibm_batches(root, start, now):
    tally = Counter()
    backends = Counter()
    seen = set()
    reserved = 0
    latest = None
    with closing(readonly(root/"qpu-market-pool/market.sqlite3")) as db:
        screen = db.execute("SELECT status,formed FROM screens WHERE formed<=? ORDER BY slot DESC LIMIT 1",(now,)).fetchone()
        for row in db.execute("""SELECT j.*,s.candidates,s.snapshot_hash,s.formed,r.observed_at
              FROM jobs j JOIN screens s USING(slot) LEFT JOIN readout_receipts r USING(tag)
              WHERE j.reserved<=? ORDER BY reserved""",(now,)):
            if now-row["reserved"] < 28*86400:
                reserved += row["used_seconds"] if row["used_seconds"] is not None else ibm.MAX_SECONDS
            if row["state"] != "completed" or not row["received"] or row["received"]>now:
                continue
            try:
                items=json.loads(row["candidates"])
                results=json.loads(row["result"])
                job=row["job_id"]
                backend=row["backend"]
                key=hashlib.sha256(ibm.stable([ibm.PROTOCOL,row["slot"],items]).encode()).hexdigest()
                expected=ibm.classify([x["counts"] for x in results],items)
                if not (job and job not in seen and backend.startswith("ibm_")
                        and not any(tag in backend.lower() for tag in ("simulator","fake","aer_"))
                        and row["formed"]<=row["reserved"]<=row["received"]
                        and row["observed_at"] in (None,row["received"])
                        and key==row["snapshot_hash"] and row["tag"]=="qunbit-market-"+key[:36]
                        and 1<=len(items)<=ibm.MAX_MARKETS and expected==results):
                    raise ValueError("mismatch")
            except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                tally["invalid"]+=1
                continue
            seen.add(job)
            backends[backend]+=1
            tally["jobs"]+=1
            tally["since_epoch"]+=int(row["received"]>=start)
            tally["readouts_with_timestamp"]+=int(row["observed_at"] is not None)
            for item, proof in zip(items,results):
                tally["circuits"]+=1
                tally["shots"]+=sum(proof["counts"].values())
                tally["mode_matches_minimum"]+=int(proof["physical_mode"] in proof["classical_optima"])
                tally["timely"]+=int(item["last_close"]<=item["known"]<=row["formed"]<=row["received"]<item["last_close"]+300)
            latest=dict(job=job,backend=backend,at=row["received"],circuits=len(results),sha256=key)
    return dict(**tally,backends=dict(backends),latest=latest,screen=screen[0] if screen else None,
                budget_seconds=reserved, next_reservation_seconds=ibm.MAX_SECONDS,
                cap_seconds=ibm.ROLLING_CAP, order_authority=False)


def other_hardware(root, start, now):
    providers={}
    with closing(readonly(root/"belenos-live.sqlite3")) as db:
        for name in ("provider_results","results"):
            photonic=name=="results"
            sql=f"""SELECT r.*,o.spec,o.created,o.expires deadline FROM {name} r
                LEFT JOIN opportunities o USING(input_hash) WHERE r.received<=? ORDER BY r.received"""
            for row in db.execute(sql,(now,)):
                provider="Quandela" if photonic else row["provider"]
                tally=providers.setdefault(provider,dict(jobs=0,accepted_in_time=0,shots=0,invalid=0,since_epoch=0))
                try:
                    spec=json.loads(row["spec"])
                    counts=json.loads(row["counts"])
                    prior=json.loads(row["quality"])
                    backend=row["backend"]
                    if photonic:
                        physical=provider_live.uuid_ok(row["job_id"]) and backend=="qpu:belenos"
                        checked=belenos_live.physical_quality(spec,counts,prior["provider_shots"])
                    else:
                        physical=provider_live.job_ok(provider,row["job_id"]) and provider_live.physical_backend(provider,backend)
                        checked=provider_live.quality(spec,counts,provider=provider)
                    if not (physical and digest([row["instrument"],row["side"],spec])==row["input_hash"]
                            and row["created"] <= row["received"] and row["deadline"]==row["expires"]
                            and checked.get("reason")!="invalid_readout"
                            and checked["accepted"] is prior["accepted"] and checked.get("target_pct")==prior.get("target_pct")):
                        raise ValueError("unverified")
                except (TypeError,ValueError,KeyError,IndexError):
                    tally["invalid"]+=1
                    continue
                tally["jobs"]+=1
                tally["since_epoch"]+=int(row["received"]>=start)
                tally["shots"]+=sum(counts.values())
                tally["accepted_in_time"]+=int(checked["accepted"] and row["received"]<row["expires"])
                tally["last"]=row["received"]
    return providers


def synthetic(root, now):
    key=hashlib.sha256(("Tuna-9"+tuna_research93.CIRCUIT+"128").encode()).hexdigest()
    with closing(readonly(root/"qi-independent-research/tuna.sqlite3")) as db:
        row=db.execute("""SELECT job_id,result FROM jobs WHERE key=? AND backend='Tuna-9'
             AND backend_id=6 AND status='completed' AND updated<=?""",(key,now)).fetchone()
        return tuna_research93.checked_receipt(row[0],json.loads(row[1])) if row else None


def legacy(root, now):
    report=trace_report(root,1,now)
    linked=[]
    with closing(readonly(root/"universe-strategy.sqlite3")) as db:
        for proof in report["traces"]:
            if not {"ledger_fill","order_attempt","matching_input"}<=set(proof["stages"]):
                continue
            attempts={e["order"] for e in proof["events"] if e["stage"]=="order_attempt"}
            for event in proof["events"]:
                if event["stage"]!="ledger_fill" or event["order"] not in attempts:
                    continue
                row=db.execute("""SELECT payload FROM physical_decisions WHERE job=? AND market=?
                    AND side=? AND outcome='ejecutada' AND last_at<=?""",
                    (proof["job"],proof["market"],event["side"],now)).fetchone()
                if not row:
                    continue
                data=json.loads(row[0])
                if not (data.get("order_id")==event["order"] and data.get("input_hash")==proof["input_hash"]
                        and data.get("same_input") is True and data.get("accepted") is True):
                    continue
                before,after=data.get("quantity_without_qpu"),data.get("quantity_after_qpu")
                linked.append(dict(job=proof["job"],backend=proof["backend"],market=proof["market"],
                    at=event["at_utc"],side=event["side"],input_sha256=proof["input_hash"],
                    without=before,with_qpu=after,changed=Decimal(before)!=Decimal(after) if before and after else None))
    return dict(counts=report["counts"],linked_orders=linked)


def audit(directory, start, now):
    root=Path(directory)
    out=dict(at=now,epoch_start=start,scope="local_receipt_replay",order_authority=False)
    for name,fn,args in (("ibm_market",ibm_batches,(root,start,now)),("providers",other_hardware,(root,start,now)),
                        ("tuna_test",synthetic,(root,now)),("historical",legacy,(root,now)),
                        ("learning",model_evidence,(root,))):
        try:
            out[name]=fn(*args)
        except (OSError,sqlite3.Error,ArithmeticError,TypeError,ValueError,KeyError,IndexError,AttributeError) as exc:
            out[name]={"unavailable":type(exc).__name__}
    return out
