"""Read already measured specialist evidence without putting inference on the paper order path."""
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import time

from agents.role_checks import VERSION, exercise, materialize
from agents.role_inference import assignment

POLICY="hp-specialists-on-demand-v1"
MAX_AGE=300
MAX_ROLES=4


def canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=True,allow_nan=False,separators=(",",":"))


def hash_value(value):
    return sha256(canonical(value).encode()).hexdigest()


def sealed(receipt):
    receipt["digest"]=hash_value(receipt)
    return receipt


def native_only(request_id,decision,now,proposal_hash,reason):
    action="PASS" if decision.get("action")=="pass" else "WAIT"
    return sealed(dict(policy=POLICY,state="ready",request_id=request_id,proposal_hash=proposal_hash,
        applied_at=now,market=decision.get("market"),side=decision.get("side"),opinion=action,
        reason=reason,requested_roles=[],queued_roles=[],participants=[],observed=0,roles_verified=0,
        native_only=True,impact="native_controls"))


def choose_roles(decision):
    e=decision.get("evidence") or {}
    roles=[]
    if decision.get("physical"):
        roles.append(7)
    if e.get("route")=="extended":
        roles.append(17)
    if decision.get("side")=="buy":
        roles.extend((24,13,26))
    else:
        roles.extend((11,13,12,26))
    active=e.get("source_roles")
    if isinstance(active,list):
        allowed={v["id"] if isinstance(v,dict) else v for v in active if
                 (type(v) is int or isinstance(v,dict) and type(v.get("id")) is int and v.get("applied",True))}
        preferred=[r for r in roles if r in allowed]
        ranked=[]
        for v in active:
            if not isinstance(v,dict) or v.get("id") not in allowed:
                continue
            effect,weight=v.get("effect"),v.get("weight_bps")
            if all(type(n) in (int,float) and math.isfinite(n) for n in (effect,weight)):
                score=abs(effect)*weight
                if score>0:
                    ranked.append((score,v["id"]))
        # The registry has already determined applicability to this side and asset.
        # Every applied specialist may lead when its measured effect matters.
        ranked.sort(key=lambda pair:(-pair[0],pair[1]))
        preferred=preferred[:1]+[r for _,r in ranked[:2]]+preferred[1:]
        roles=preferred
    return list(dict.fromkeys(roles))[:MAX_ROLES]


def as_epoch(timestamp):
    if isinstance(timestamp,str):
        stamp=datetime.fromisoformat(timestamp)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    return timestamp if type(timestamp) in (float,int) else None


def advisory_read(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=0)


def _observations(directory, decision, roles, cutoff):
    path=Path(directory)/"agent-advisory.sqlite3"
    if not roles or not path.is_file():
        return []
    found=[]
    from agents.committee import FACT_HORIZONS
    # Scope the optional work to one consistent read with zero lock wait; the
    # calling thread never contacts a provider or waits for the background worker.
    with closing(advisory_read(path)) as db:
        db.row_factory=sqlite3.Row
        db.execute("BEGIN")
        for role in roles:
            r=db.execute("""SELECT r.*,c.options,c.correct,c.expected AS trial_expected,c.choice AS trial_choice,
                          b.durations AS route_performance
                FROM role_receipts r JOIN role_choices c ON c.cycle=r.cycle AND c.role=r.role
                AND c.started=r.started AND c.actual_model=r.actual_model AND c.version=r.check_version
                JOIN cohorts h ON h.cycle=r.cycle AND h.protocol=c.version
                LEFT JOIN batch_attempts b ON b.cycle=c.cycle AND b.model=c.actual_model AND b.started=c.started AND b.state='received'
                WHERE r.role=? AND r.state='completed' AND r.grounding='supported' AND r.check_version=?
                AND r.finished BETWEEN ? AND ? ORDER BY r.finished DESC LIMIT 1""",
                         (role,VERSION,cutoff-3600,cutoff)).fetchone()
            if not r or r["source_status"]!="funcional" or r["requested_model"]!=assignment(role)["model"]:
                continue
            # A cache hit is never an independent pretrade review.
            perf = json.loads(r["route_performance"] or "null") or {}
            route = perf.get("router_v2")
            if perf.get("cache_hit"):
                continue
            if route is not None:
                from agents.model_router_v2 import verified
                if not verified(route,r,r["actual_model"]):
                    continue
            elif r["actual_model"]!=r["requested_model"]:
                continue
            raw=r["source_json"]
            data=json.loads(raw)
            # A shadow comparison, aggregate of several markets or illustrative
            # sizing exercise cannot stand for the exact market on a ticket.
            if data.get("native_specialist") is True or ("review_receipt" in data and role in (1,24)):
                continue
            at=as_epoch(data.get("data_at"))
            horizon=FACT_HORIZONS.get(role,MAX_AGE)
            if at is None or not cutoff-horizon<=at<=r["finished"] or sha256(raw.encode()).hexdigest()!=r["fingerprint"]:
                continue
            test=exercise(role,data,r["fingerprint"])
            selected=r["trial_choice"]
            answer=materialize(test,test["expected"])
            options=json.loads(r["options"])
            if not (r["correct"]==1 and selected==r["trial_expected"]==r["model_choice"]
                    and options.get(selected)==answer==r["summary"]):
                continue
            # A route forecast for BTC cannot describe a different market. Cost
            # exercises labelled illustrative are not an order's observed costs.
            metrics=data.get("metrics") or {}
            if role==24 and metrics.get("source")=="illustrative":
                continue
            scoped={1:"BTC",2:"AAPL",6:"EUR",7:None,10:"EUR",17:metrics.get("asset"),
                    18:"BTC",29:"EUR",30:"EUR",32:"EUR",33:"EUR",34:"EUR",35:"EUR"}
            if role in scoped and role!=7:
                market=str(decision.get("market","")).upper().split(":")[-1].replace("/","").replace("_","")
                asset=scoped[role]
                base=(decision.get("evidence") or {}).get("base")
                matches_asset=(str(base).upper()==str(asset).upper() if base else
                    market in {str(asset).upper()+q for q in ("CHF","EUR","USD","USDT","USDC","BTC","ETH","GBP","JPY")})
                if not asset or not matches_asset:
                    continue
            native=(decision.get("evidence") or {}).get("source_roles") or []
            exact=any(isinstance(v,dict) and v.get("id")==role and v.get("data_at") is not None and
                      as_epoch(v["data_at"])==at and v.get("applied",True) for v in native)
            qualified_veto=exact and (
                role==13 and metrics.get("veto") is True or role==12 and metrics.get("reconciled") is False)
            if role==7:
                # A physical result can only be attributed by its own job and current validity.
                # The ordinary physical gate already binds its live job to this order.
                active={x.get("job_id") for x in decision.get("physical",[]) if isinstance(x,dict) and x.get("job_id")}
                if not active or (metrics.get("allocation") or {}).get("hardware",{}).get("job_id") not in active:
                    continue
            found.append(dict(role=role,model=r["actual_model"],cycle=r["cycle"],fingerprint=r["fingerprint"],
                data_at=data["data_at"],finished=r["finished"],summary=answer,
                skills_supplied=json.loads(r["skills_supplied"]),effect="risk_veto" if qualified_veto else "context"))
    return found


def review(directory,request_id,decision,now,proposal_hash,*,enqueue=True):
    reason="La propuesta pasó los controles del motor."
    if decision.get("action")!="pass":
        return native_only(request_id,decision,now,proposal_hash,decision.get("reason") or "El motor aplazó la propuesta.")
    receipt=native_only(request_id,decision,now,proposal_hash,reason)
    del receipt["digest"]
    roles=choose_roles(decision)
    quantum=(decision.get("evidence") or {}).get("quantum_review") or {}
    if decision.get("physical") and quantum.get("status") in ("agree","disagree"):
        roles=list(dict.fromkeys([7,*roles]))
        receipt["quantum_review"]=dict(quantum)
    cutoff=min(now,decision["at"])
    try:
        completed=_observations(directory,decision,roles,cutoff)
    except (sqlite3.Error,OSError,TypeError,ValueError,KeyError):
        completed=[]
        receipt["advisory_status"]="unavailable"
    participants={}
    for o in completed:
        model=o["model"]
        part=participants.setdefault(model,dict(model=model,kind="reasoning",roles=[],origin="prior_verified_observation",observations=[]))
        part["roles"].append(o["role"])
        part["observations"].append(o)
    done={o["role"] for o in completed}
    receipt.update(requested_roles=roles,queued_roles=[r for r in roles if r not in done and enqueue],
                   participants=list(participants.values()),observed=len(participants),roles_verified=len(done),native_only=not done)
    if any(o["effect"]=="risk_veto" for o in completed):
        receipt.update(opinion="WAIT",impact="specialist_risk_veto",reason="El especialista confirmó un veto con la misma medición de riesgo de esta propuesta.")
    elif done:
        receipt.update(impact="context",reason="El motor mantuvo la propuesta con las observaciones verificadas disponibles.")
    if receipt.get("quantum_review") and receipt["opinion"]=="PASS":
        receipt.update(impact="quantum_context",reason=(
            "El límite físico discrepa del objetivo. El control de compra se evalúa al cerrar el dictamen."
            if quantum["status"]=="disagree" else
            "El objetivo del motor respeta el límite físico recibido antes de autorizar."))
    return sealed(receipt)


def matches(directory,request_id,proof):
    # The caller separately verifies the complete, immutable decision in the authoritative
    # order journal. An unavailable inference database must never invalidate that receipt.
    r=proof.get("routing_evidence") or {}
    return bool(proof.get("policy")==POLICY and r.get("policy")==POLICY and r.get("state")=="ready"
        and r.get("opinion")=="PASS" and r.get("request_id")==request_id and r.get("proposal_hash")==proof.get("proposal_hash")
        and r.get("digest")==hash_value({k:v for k,v in r.items() if k!="digest"}))


def pending_roles(directory,now=None):
    now=time.time() if now is None else now
    root=Path(directory)
    path=root/"qwen-final.sqlite3"
    if not path.is_file():
        return []
    requests={}
    try:
        with closing(advisory_read(path)) as db:
            rows=db.execute("SELECT body FROM (SELECT rowid,body FROM decision_history ORDER BY rowid DESC LIMIT 128)")
            for (raw,) in rows:
                r=(json.loads(raw).get("pretrade_consensus") or {}).get("routing_evidence") or {}
                t=r.get("applied_at",0)
                if r.get("policy")==POLICY and now-MAX_AGE<=t<=now:
                    for role in r.get("queued_roles",[]):
                        if type(role) is int and 1<=role<=40:
                            requests[role]=max(t,requests.get(role,0))
        if requests and (root/"agent-advisory.sqlite3").is_file():
            with closing(advisory_read(root/"agent-advisory.sqlite3")) as db:
                for role,at in list(requests.items()):
                    if db.execute("""SELECT 1 FROM role_receipts WHERE role=? AND finished>=? AND
                            check_version=? AND state='completed' AND grounding='supported' LIMIT 1""",(role,at,VERSION)).fetchone():
                        del requests[role]
    except (sqlite3.Error,OSError,TypeError,ValueError):
        return []
    return sorted(requests,key=lambda role:(-requests[role],role))
