"""Owner-scoped device opinions on immutable paper proposals; no access to wallet writes."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path
from contextlib import closing

from backend.identity import Denied


def expiry(facts):
    evidence=facts.get("evidence") or {}
    book=evidence.get("book") or {}
    bounds=[float(book[k])+60 for k in ("ask_at","bid_at","received_at") if book.get(k) is not None]
    bounds.extend(v for v in [evidence.get("expires"),*(r.get("expires") for r in facts.get("physical",[]))]
                  if isinstance(v,(int,float)))
    return min(bounds,default=0)


def pretrade_enabled(directory):
    directory = Path(directory)
    return ((directory / "qwen-pretrade.json").exists() or
            directory.resolve() == Path(__file__).resolve().parents[1] / "data" / "qunbit-v02")



def previous_veto(request_id, decision):
    """Retain the engine's earlier reason; no specialist was consulted for this veto."""
    from agents.opportunity_routing import POLICY
    return dict(decision, pretrade_consensus={
        "policy":POLICY,"request_id":request_id,"status":"not_consulted","votes":[],
        "hp_opinion":None,"routing_evidence":None,"prior_authority":decision.get("authority"),
    })


def source_roles(verdict):
    import math
    selected={}
    rows=verdict.get("contributors") if isinstance(verdict,dict) else None
    for item in rows if isinstance(rows,list) else ():
        if not isinstance(item,dict) or type(item.get("id")) is not int:
            continue
        role=item["id"]
        if 1<=role<=40 and item.get("applied") is True:
            def finite(name):
                value=item.get(name)
                return value if type(value) in (int,float) and math.isfinite(value) else None
            selected[role]={"id":role,"data_at":item.get("data_at"),"applied":True,
                            "effect":finite("effect"),"weight_bps":finite("weight_bps"),
                            "veto":item["veto"] if type(item.get("veto")) is bool else None}
    return [selected[role] for role in sorted(selected)]


def proposal_hash(request_id, decision):
    return hashlib.sha256(json.dumps([request_id,decision],sort_keys=True,allow_nan=False,
                                     separators=(",",":")).encode()).hexdigest()


def _optional_devices(directory):
    try:
        roster=json.loads((directory/"qwen-pretrade.json").read_text(encoding="utf-8-sig"))
        owner, devices=roster["owner"],roster["devices"]
        if (isinstance(owner,str) and owner and isinstance(devices,list)
                and all(isinstance(d,str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",d) for d in devices)):
            return owner,sorted(set(devices))
    except (OSError,ValueError,TypeError,KeyError):
        pass
    return None,[]


def await_pretrade(directory, request_id, decision, clock=time.time, *, sleep=time.sleep):
    """Commit the native paper decision with any on-demand evidence already available."""
    from agents import opportunity_routing as routing
    from learning.qwen_rules import record_decision
    import logging
    log=logging.getLogger(__name__)
    directory=Path(directory)

    def store(record):
        try:
            record_decision(directory,request_id,record)
            return True
        except (sqlite3.Error,OSError) as exc:
            log.error("Diario de propuestas paper no disponible: %s",type(exc).__name__)
            return False

    if decision.get("action")!="pass":
        final=previous_veto(request_id,decision)
        store(final)
        return final
    end=expiry(decision)
    digest=proposal_hash(request_id,decision)
    proof=dict(seq=None,status="expired",policy=routing.POLICY,votes=[],hp_opinion=None,started=None,
               finished=None,expires=end,proposal_hash=digest,request_id=request_id,routing_evidence=None)

    def close(action,reason):
        final=dict(decision,action=action,authority="native_paper_routing",reason=reason,pretrade_consensus=proof)
        if store(final):
            return final
        proof.update(status="journal_unavailable",hp_opinion=None)
        return dict(final,action="wait",reason="El diario del HP no pudo acreditar la propuesta.")

    started=clock()
    if not decision["at"]<=started<end:
        return close("wait","La propuesta ha caducado o su fecha es futura.")
    # The unified wallet has a single authority. Its journal must never depend
    # on mobile presence, the roster file, outstanding leases or legacy votes.
    if (decision.get("evidence") or {}).get("route") == "native_epoch_rehearsal":
        owner, devices = None, []
        proof["peer_review"] = "hp_only"
    else:
        owner,devices=_optional_devices(directory)
    required=dict(owner=owner,devices=devices,digest=digest,request_id=request_id,compute_policy=routing.POLICY)
    pending=dict(decision,action="pending",pretrade_required=required)
    if not store(pending):
        proof["status"]="journal_unavailable"
        return dict(decision,action="wait",authority="native_paper_routing",pretrade_consensus=proof,
                    reason="Falta el registro original de la propuesta en el diario del HP.")
    try:
        uri=(directory/"qwen-final.sqlite3").resolve().as_uri()+"?mode=ro"
        with closing(sqlite3.connect(uri,uri=True,timeout=.5)) as db:
            row=db.execute("SELECT rowid FROM decision_history WHERE id=? AND at=? AND body=?",
                           (request_id,decision["at"],json.dumps(pending,ensure_ascii=False))).fetchone()
        if not row:
            proof["status"]="invalid"
            return close("wait","El diario no confirma la propuesta original.")
        proof.update(seq=row[0],started=started)
        try:
            receipt=routing.review(directory,request_id,decision,started,digest)
        except (sqlite3.Error,OSError,TimeoutError,ValueError,TypeError,KeyError,RuntimeError) as exc:
            log.warning("Contexto opcional no disponible: %s",type(exc).__name__)
            receipt=routing.native_only(request_id,decision,started,digest,
                                        "Contexto de especialistas no disponible en este instante.")
        finished=clock()
        proof.update(routing_evidence=receipt,finished=finished)
        if not started<=finished<end:
            return close("wait","La propuesta caducó durante el registro de su autorización.")
        if (not isinstance(receipt,dict) or receipt.get("policy")!=routing.POLICY
                or receipt.get("state")!="ready" or receipt.get("opinion") not in ("PASS","WAIT")):
            proof["status"]="invalid"
            return close("wait","El recibo de la decisión del algoritmo no es válido.")
        opinion=receipt["opinion"]
        proof.update(status="timely",hp_opinion=opinion)
        if opinion=="PASS" and not routing.matches(directory,request_id,proof):
            proof.update(status="invalid",hp_opinion=None)
            return close("wait","La huella del recibo no coincide con la propuesta original.")
        if opinion=="PASS" and decision.get("side")=="buy" and devices:
            from backend.peer_priority119 import earlier
            state,votes=earlier(directory,decision,owner,devices,row[0],finished)
            proof.update(peer_review=state,votes=votes,finished=clock())
            if proof["finished"]>=end:
                proof["status"]="expired"
                return close("wait","Propuesta caducada durante la consulta.")
            if state=="defer":
                return close("wait","Analisis movil solicitado. Revaluar con un libro nuevo.")
            if state=="veto":
                return close("wait","Un dispositivo recomienda esperar con esta vela.")
        if opinion=="PASS" and decision.get("physical") and proof.get("peer_review")=="hp_only":
            from backend.physical_guard import contrast
            pair=contrast(decision,clock())
            if pair:
                base=dict(decision,physical=[],evidence=dict(decision["evidence"]))
                base["evidence"].pop("quantum_review",None)
                control=routing.review(directory,request_id,base,started,proposal_hash(request_id,base),enqueue=False)
                proof["without_physical"]=control
                if control["opinion"]=="PASS" and clock()<min(end,decision["evidence"]["quantum_review"]["expires"]):
                    proof["physical_comparison"]=pair
                return close("wait","El objetivo de compra supera el límite físico verificado. Revaluar con datos nuevos.")
        return close("pass" if opinion=="PASS" else "wait",receipt["reason"])
    except (sqlite3.Error,OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
        log.error("Verificación del recibo paper fallida: %s",type(exc).__name__)
        proof.update(status="unavailable",finished=clock(),hp_opinion=None,error=type(exc).__name__)
        return close("wait","El HP no pudo verificar el recibo de la decisión del algoritmo.")


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS peer_leases(
        seq INTEGER,owner TEXT,device TEXT,lease_key TEXT,expires REAL,opinion TEXT,received REAL,
        PRIMARY KEY(seq,owner,device))""")
    db.execute("""CREATE TABLE IF NOT EXISTS peer_consensus(
        seq INTEGER PRIMARY KEY,started REAL,expires REAL,state TEXT,opinions TEXT,hp_opinion TEXT,finished REAL)""")

    db.execute("""CREATE TABLE IF NOT EXISTS peer_timings(
        seq INTEGER,owner TEXT,device TEXT,issued REAL NOT NULL,completed REAL,inference_ms INTEGER,
        PRIMARY KEY(seq,owner,device))""")
    db.execute("""CREATE TABLE IF NOT EXISTS peer_observations(
        seq INTEGER,owner TEXT,device TEXT,status TEXT NOT NULL,received REAL NOT NULL,inference_ms INTEGER,
        PRIMARY KEY(seq,owner,device))""")
    db.execute("CREATE INDEX IF NOT EXISTS peer_timing_window ON peer_timings(owner,completed)")
    db.execute("""CREATE TABLE IF NOT EXISTS peer_error_codes(
        seq INTEGER,owner TEXT,device TEXT,code TEXT NOT NULL,PRIMARY KEY(seq,owner,device))""")
    db.execute("""CREATE INDEX IF NOT EXISTS last_device_offer
        ON peer_timings(owner,device,issued DESC,seq DESC)""")
    db.execute("""CREATE INDEX IF NOT EXISTS last_device_review
        ON peer_leases(owner,device,received DESC,seq DESC) WHERE opinion IN ('PASS','WAIT')""")


def _last_hp_review(db, tables, owner, now):
    """Latest completed HP review visible in this owner's device panel."""
    committee = None
    if {"peer_consensus", "peer_timings"} <= tables:
        committee = db.execute("""SELECT c.seq,c.started,c.finished,c.hp_opinion,c.state FROM peer_consensus c
            WHERE c.finished BETWEEN c.started AND ? AND c.state IN ('timely','late')
            AND EXISTS(SELECT 1 FROM peer_timings t WHERE t.seq=c.seq AND t.owner=?
                AND t.inference_ms IS NOT NULL AND t.completed<=?)
            ORDER BY c.finished DESC,c.seq DESC LIMIT 1""", (now,owner,now)).fetchone()
    independent = None
    if {"model_reviews", "decision_history"} <= tables:
        independent = db.execute("""SELECT m.seq,m.started,m.finished,m.opinion,m.state FROM model_reviews m
            JOIN decision_history h ON h.rowid=m.seq
            WHERE m.policy='pretrade-independent-v1' AND m.state IN ('timely','late')
            AND m.finished BETWEEN m.started AND ? AND m.opinion IN ('PASS','WAIT')
            AND json_extract(h.body,'$.pretrade_required.compute_policy')='hp-autonomous-v2'
            AND (json_extract(h.body,'$.pretrade_required.owner') IS NULL
                 OR json_extract(h.body,'$.pretrade_required.owner')=?)
            ORDER BY m.finished DESC,m.seq DESC LIMIT 1""", (now,owner)).fetchone()
    if independent and (not committee or independent[2] > committee[2]):
        return independent, False
    return committee, True


def compute_share(directory, owner, now):
    """Elapsed review time intersecting the window, using the HP clock for receipt times."""
    from backend import compute_samples

    window = 300
    cutoff = now - window
    peers = {}
    presence = directory / "qwen-devices.sqlite3"
    if presence.is_file():
        with closing(sqlite3.connect(presence.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='devices'").fetchone():
                for device, model, seen in db.execute("SELECT device,model,last_seen FROM devices WHERE owner=? ORDER BY device", (owner,)):
                    from backend import mobile_capacity
                    capacity=mobile_capacity.get(db,json.dumps([owner,device],separators=(",",":")),now)
                    peers[device] = dict(device=device, capacity=capacity, name=(model or "Android")+" · "+device[-6:],
                                         online=0 <= now-seen <= 90, ms=0, unmeasured=0, last_seen=seen)
    hp = dict(device="server", name="HP · servidor", online=True, ms=0, unmeasured=0, last_seen=now)
    for row in (hp, *peers.values()):
        row["paper"] = compute_samples.empty()
        row["general"] = compute_samples.empty()
    journal = directory / "qwen-final.sqlite3"
    if journal.is_file():
        with closing(sqlite3.connect(journal.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "peer_leases" in tables:
                for device, count in db.execute("""SELECT device,count(*) FROM peer_leases
                    WHERE owner=? AND received>? AND received<=? AND opinion IS NOT NULL GROUP BY device""",
                    (owner,cutoff,now)):
                    if device in peers:
                        peers[device]["unmeasured"] = count
            if "peer_timings" in tables:
                for device, end, ms in db.execute("""SELECT device,completed,inference_ms FROM peer_timings
                    WHERE owner=? AND completed>? AND completed<=? AND inference_ms IS NOT NULL""", (owner, cutoff, now)):
                    if device in peers:
                        peers[device]["unmeasured"] = max(0, peers[device]["unmeasured"]-1)
                        peers[device]["ms"] += min(ms, round((end-cutoff)*1000))
            latest, arbitration = _last_hp_review(db, tables, owner, now)
            if latest:
                seq,start,end,opinion,state = latest
                hp.update(last_ms=round((end-start)*1000), last_at=end, last_seq=seq,
                          last_opinion=opinion, last_state=state)
                if not arbitration:
                    hp["last_ballot_ms"] = hp["last_ms"]
                elif "model_reviews" in tables:
                    ballot = db.execute("""SELECT started,finished FROM model_reviews WHERE seq=?
                        AND policy='pretrade-independent-v1' AND state='timely' AND finished BETWEEN started AND ?""",
                        (seq,start)).fetchone()
                    if ballot:
                        hp["last_ballot_ms"] = round((ballot[1]-ballot[0])*1000)
                        hp["last_arbitration_ms"] = hp["last_ms"]
                        hp["last_ms"] += hp["last_ballot_ms"]
                group = [hp]
                if {"peer_timings", "peer_leases"} <= tables:
                    for device,ms,at,vote in db.execute("""SELECT t.device,t.inference_ms,t.completed,l.opinion
                        FROM peer_timings t JOIN peer_leases l USING(seq,owner,device)
                        WHERE t.seq=? AND t.owner=? AND t.inference_ms IS NOT NULL AND t.completed<=?""",
                        (seq,owner,now)):
                        if device in peers:
                            peers[device].update(last_ms=ms,last_at=at,last_seq=seq,last_opinion=vote)
                            group.append(peers[device])
                group_ms = sum(row["last_ms"] for row in group)
                for row in group:
                    row["last_pct"] = round(row["last_ms"]*100/group_ms,1) if group_ms else None
            hp["ms"] = compute_samples.hp_review_ms(db, tables, owner, cutoff, now)
            compute_samples.paper(db, tables, owner, cutoff, now, hp, peers)
    compute_samples.general(directory, owner, cutoff, now, hp, peers)
    devices = [hp, *peers.values()]
    total = sum(row["ms"] for row in devices)
    for row in devices:
        row["pct"] = round(row["ms"]*100/total, 1) if total else None
    return dict(devices=devices, window_s=window, measured_ms=total, as_of=now)


def lease_token(seed,seq,owner,device):
    return hmac.new(bytes.fromhex(seed),json.dumps([str(seq),owner,device]).encode(),hashlib.sha256).hexdigest()


def note_ready(directory,owner,device,name,now,capacity=None):
    # A missing decision file is normal before the first paper opportunity.
    # Keeping presence separate avoids creating a misleading empty order journal.
    with closing(sqlite3.connect(directory/"qwen-devices.sqlite3",timeout=1)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS devices(owner TEXT,device TEXT,model TEXT,first_seen REAL,last_seen REAL,
                      PRIMARY KEY(owner,device))""")
        db.execute("""INSERT INTO devices VALUES(?,?,?,?,?) ON CONFLICT(owner,device) DO UPDATE SET
                    model=coalesce(excluded.model,devices.model),last_seen=excluded.last_seen
                    WHERE devices.last_seen<=excluded.last_seen-30 OR (excluded.model IS NOT NULL AND devices.model IS NOT excluded.model)""",
                   (owner,device,name,now,now))
        if capacity is not None:
            from backend import mobile_capacity
            mobile_capacity.save(db,json.dumps([owner,device],separators=(",",":")),capacity,now)


def rendered(directory,owner,device,body,now):
    if set(body)!={"action","device_id","receipt_id"} or not isinstance(body.get("receipt_id"),str):
        raise Denied(400,"Acuse de visualización incompleto.")
    receipt=body["receipt_id"]
    match=re.fullmatch(r"(wallet|market|consensus)-([1-9][0-9]{0,17})",receipt)
    if not match:
        raise Denied(400,"Recibo desconocido.")
    kind=match[1]
    file,table={"wallet":("paper_v2.sqlite3","fills"),"market":("paper_v2.sqlite3","market_fills"),
                "consensus":("qwen-final.sqlite3","peer_consensus")}[kind]
    source=directory/file
    devices=directory/"qwen-devices.sqlite3"
    if not source.is_file() or not devices.is_file():raise Denied(404,"Registro pendiente.")
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro",uri=True)) as proof:
        if not proof.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone():
            raise Denied(404,"Recibo desconocido.")
        if not proof.execute(f"SELECT 1 FROM {table} WHERE rowid=?",(int(match[2]),)).fetchone():
            raise Denied(404,"Recibo desconocido.")
    with closing(sqlite3.connect(devices,timeout=1)) as db,db:
        if not db.execute("SELECT 1 FROM devices WHERE owner=? AND device=?",(owner,device)).fetchone():
            raise Denied(404,"Instalación pendiente de alta.")
        db.execute("""CREATE TABLE IF NOT EXISTS widget_receipts(owner TEXT,device TEXT,receipt TEXT,at REAL,
                      PRIMARY KEY(owner,device,receipt))""")
        db.execute("INSERT OR IGNORE INTO widget_receipts VALUES(?,?,?,?)",(owner,device,receipt,now))
    return {"accepted":True}


PEER_ERROR_CODES=frozenset({"context_limit","input_limit","runner_timeout","runner_failure","invalid_output",
                            "device_busy","model_missing","unsupported","local_io"})


def record_observation(db, owner, device, task, status, now, duration, expires, error_code=None):
    prior = db.execute("SELECT status FROM peer_observations WHERE seq=? AND owner=? AND device=?",
                       (task,owner,device)).fetchone()
    if prior:
        if prior[0] != status:
            raise Denied(409,"La reserva ya tiene otra observacion.")
        return {"accepted":True}
    if now > expires + 210:
        raise Denied(409,"La ventana de observacion ha terminado.")
    timing = db.execute("SELECT issued FROM peer_timings WHERE seq=? AND owner=? AND device=?",
                        (task,owner,device)).fetchone()
    if not timing or now < timing[0]:
        raise Denied(409,"No consta la emision de esta reserva.")
    if status=="late" and now<expires and not db.execute(
            "SELECT 1 FROM peer_consensus WHERE seq=?", (task,)).fetchone():
        raise Denied(409,"La reserva sigue abierta.")
    measured = duration if duration is not None and duration <= round((now-timing[0])*1000) else None
    db.execute("INSERT INTO peer_observations VALUES(?,?,?,?,?,?)", (task,owner,device,status,now,measured))
    if error_code:
        db.execute("INSERT INTO peer_error_codes VALUES(?,?,?,?)",(task,owner,device,error_code))
    return {"accepted":True}


def request(directory,owner,body,now,*,public_only=False):
    action=body["action"]
    device=body.get("device_id")
    if not isinstance(device,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",device):
        raise Denied(400,"Dispositivo no válido.")
    if action=="peer_render":return rendered(directory,owner,device,body,now)
    # Legacy clients may still report abstention or errors on a pre-upgrade
    # lease. These diagnostics cannot express an opinion or grant authority.
    if public_only and action not in ("peer_task", "peer_observation"):
        raise Denied(409,"El HP gestiona las órdenes. El equipo solo admite cálculos públicos.")
    keys={"action","device_id"} if action=="peer_task" else {"action","device_id","token","task_id","opinion"}
    if action=="peer_observation":
        keys={"action","device_id","task_id","token","status"}
        if "error_code" in body:
            if (body.get("status")!="error" or not isinstance(body["error_code"],str)
                    or body["error_code"] not in PEER_ERROR_CODES):
                raise Denied(400,"Codigo de error local no valido.")
            keys.add("error_code")
    duration=body.get("inference_ms")
    if action in ("peer_vote","peer_observation") and "inference_ms" in body:
        if type(duration) is not int or not 1<=duration<=300000:
            raise Denied(400,"Duración de análisis no válida.")
        keys.add("inference_ms")
    name=body.get("device_name")
    if action=="peer_task" and "device_name" in body:
        if not isinstance(name,str) or not 1<=len(name)<=100 or not name.isprintable():
            raise Denied(400,"Modelo de dispositivo no válido.")
        keys.add("device_name")
    capacity=None
    if action=="peer_task" and "capacity" in body:
        from backend.mobile_capacity import normalize
        capacity=normalize(body["capacity"])
        keys.add("capacity")
    if set(body)!=keys:
        raise Denied(400,"Solicitud incompleta.")
    if action=="peer_task":
        note_ready(directory,owner,device,name,now,capacity)
        # A heartbeat must not lock or even open the order journal.
        if public_only or (capacity is not None and not capacity["input_token_budget"]):
            return {"task":None}
    path=directory/"qwen-final.sqlite3"
    if not path.is_file():
        if action=="peer_task":return {"task":None}
        raise Denied(404,"Revisión desconocida.")
    with closing(sqlite3.connect(path,timeout=1)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        if action=="peer_task":
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_history'").fetchone():
                return {"task":None}
            for seq,body_json in db.execute("""SELECT rowid,body FROM decision_history h WHERE
                NOT EXISTS(SELECT 1 FROM peer_consensus c WHERE c.seq=h.rowid)
                AND NOT EXISTS(SELECT 1 FROM peer_leases l WHERE l.seq=h.rowid AND l.owner=?
                    AND l.device=? AND l.opinion IS NOT NULL)
                AND NOT EXISTS(SELECT 1 FROM peer_observations o WHERE o.seq=h.rowid AND o.owner=? AND o.device=?)
                ORDER BY rowid DESC LIMIT 32""",(owner,device,owner,device)):
                facts=json.loads(body_json)
                if (facts.get("evidence") or {}).get("route") == "native_epoch_rehearsal":
                    continue
                required=facts.get("pretrade_required")
                if facts.get("pretrade_consensus") or (required and (owner!=required["owner"] or device not in required["devices"])):
                    continue
                until=expiry(facts)
                if not facts.get("evidence") or not facts["at"]<=now<until:continue
                from backend.mobile_review import mobile_prompt
                prompt=mobile_prompt(facts,body_json,until,max_bytes=(min(4000,max(0,capacity["input_token_budget"]-320)) if capacity else 1450))
                if prompt is None:
                    continue
                db.execute("INSERT OR IGNORE INTO peer_leases VALUES(?,?,?,?,?,NULL,NULL)",
                           (seq,owner,device,secrets.token_hex(32),until))
                seed=db.execute("SELECT lease_key FROM peer_leases WHERE seq=? AND owner=? AND device=?",(seq,owner,device)).fetchone()[0]
                db.execute("INSERT OR IGNORE INTO peer_timings(seq,owner,device,issued) VALUES(?,?,?,?)",
                           (seq,owner,device,now))
                token=lease_token(seed,seq,owner,device)
                return {"task":dict(id=str(seq),expires=until,token=token,
                    prompt=prompt,diagnostics_version=1)}
            return {"task":None}
        task,token,opinion=body["task_id"],body["token"],body.get("opinion")
        status=body.get("status")
        if (not isinstance(task,str) or not re.fullmatch(r"[1-9][0-9]{0,17}",task)
                or (action=="peer_observation" and status not in ("abstained","late","error"))
                or (action=="peer_vote" and opinion not in ("PASS","WAIT"))
                or not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{64}",token)):
            raise Denied(400,"Voto no válido.")
        row=db.execute("SELECT lease_key,expires,opinion FROM peer_leases WHERE seq=? AND owner=? AND device=?",(task,owner,device)).fetchone()
        if not row or not hmac.compare_digest(lease_token(row[0],task,owner,device),token):
            raise Denied(403,"La reserva no corresponde al dispositivo.")
        if action=="peer_observation":
            if row[2] is not None:
                raise Denied(409,"Ya se recibi? un dictamen para esta reserva.")
            return record_observation(db,owner,device,task,status,now,duration,row[1],body.get("error_code"))
        if row[2]==opinion:return {"accepted":True}
        if db.execute("SELECT 1 FROM peer_observations WHERE seq=? AND owner=? AND device=?",
                      (task,owner,device)).fetchone():
            raise Denied(409,"Esta reserva ya tiene un resultado de procesamiento.")
        if row[2] is not None:
            raise Denied(409,"La revisión ya se cerró.")
        if now>=row[1] or db.execute("SELECT 1 FROM peer_consensus WHERE seq=?",(task,)).fetchone():
            # A vote crossing the deadline in transit still proves a late attempt.
            if now<=row[1]+210:
                record_observation(db,owner,device,task,"late",now,duration,row[1])
                db.commit()
            raise Denied(409,"La revisión ya se cerró.")
        db.execute("UPDATE peer_leases SET opinion=?,received=? WHERE seq=? AND owner=? AND device=?",(opinion,now,task,owner,device))
        if duration is not None:
            # Android times the native invocation; discard impossible reports without losing a valid vote.
            db.execute("""UPDATE peer_timings SET completed=?,inference_ms=? WHERE seq=? AND owner=? AND device=?
                        AND ?<=round((?-issued)*1000)""", (now,duration,task,owner,device,duration,now))
        return {"accepted":True}


def reconcile(db,infer,clock):
    """Freeze available votes before HP inference; its output remains a prospective comparison."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        if not db.execute("SELECT 1 FROM peer_leases WHERE opinion IS NOT NULL LIMIT 1").fetchone():return False
        now=clock()
        db.execute("UPDATE peer_consensus SET state='interrupted' WHERE state='running' AND started<?",(now-210,))
        # Reserve the recent 90th percentile HP duration plus one review poll.
        durations=sorted(r[0] for r in db.execute("""SELECT finished-started FROM peer_consensus
            WHERE state IN ('timely','late') AND finished>=started ORDER BY seq DESC LIMIT 32"""))
        reserve=(durations[(9*len(durations)-1)//10] if durations else 20.0)+2.0
        pending=False
        for seq,body,until,count,voted in db.execute("""SELECT l.seq,h.body,min(l.expires),count(*),count(l.opinion)
            FROM peer_leases l JOIN decision_history h ON h.rowid=l.seq
            WHERE l.expires>? AND NOT EXISTS(SELECT 1 FROM peer_consensus c WHERE c.seq=l.seq)
            GROUP BY l.seq HAVING count(l.opinion)>0 ORDER BY min(l.expires),l.seq""",(now,)):
            required=json.loads(body).get("pretrade_required")
            if required and required.get("compute_policy") in ("hp-autonomous-v2", "hp-team-10-v1", "hp-specialists-on-demand-v1"):
                continue
            if required:
                actual={d for d, in db.execute("SELECT device FROM peer_leases WHERE seq=? AND owner=? AND opinion IS NOT NULL",
                                               (seq,required["owner"]))}
                has_reviews=db.execute("SELECT 1 FROM sqlite_master WHERE name='model_reviews'").fetchone()
                ballot=db.execute("""SELECT opinion,started,finished FROM model_reviews WHERE seq=?
                    AND state='timely' AND policy='pretrade-independent-v1' AND finished<=?""",(seq,now)).fetchone() if has_reviews else None
                if not ballot:
                    continue
                if actual==set(required["devices"]):
                    break
                pending=True
                continue
            if voted==count or now>=until-reserve:
                break
            pending=True
        else:
            # None asks the review worker to poll again before launching independent inference.
            return None if pending else False
        votes=[dict(device=d,opinion=o or "ABSTAIN",received=at) for d,o,at in db.execute(
            "SELECT device,opinion,received FROM peer_leases WHERE seq=? ORDER BY received,device",(seq,))]
        db.execute("INSERT INTO peer_consensus VALUES(?,?,?,'running',?,NULL,NULL)",(seq,now,until,json.dumps(votes)))
    try:
        inputs=dict(json.loads(body),device_opinions=votes)
        if required:
            inputs.update(review_stage="final_arbitration",hp_vote=ballot[0])
        opinion=infer(inputs)
        if opinion not in ("PASS","WAIT"):raise ValueError("Invalid opinion")
        finished=clock()
        state="timely" if now<=finished<until else "late"
    except Exception:
        opinion,finished,state=None,clock(),"failed"
    with db:
        db.execute("UPDATE peer_consensus SET state=?,hp_opinion=?,finished=? WHERE seq=?",(state,opinion,finished,seq))
    return True
