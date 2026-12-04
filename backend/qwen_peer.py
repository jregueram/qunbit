"""Owner-scoped device opinions on immutable paper proposals; no access to wallet writes."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import closing

from backend.identity import Denied


def expiry(facts):
    evidence=facts.get("evidence") or {}
    book=evidence.get("book") or {}
    bounds=[float(book[k])+60 for k in ("ask_at","bid_at","received_at") if book.get(k) is not None]
    bounds.extend(v for v in [evidence.get("expires"),*(r.get("expires") for r in facts.get("physical",[]))]
                  if isinstance(v,(int,float)))
    return min(bounds,default=0)


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS peer_leases(
        seq INTEGER,owner TEXT,device TEXT,lease_key TEXT,expires REAL,opinion TEXT,received REAL,
        PRIMARY KEY(seq,owner,device))""")
    db.execute("""CREATE TABLE IF NOT EXISTS peer_consensus(
        seq INTEGER PRIMARY KEY,started REAL,expires REAL,state TEXT,opinions TEXT,hp_opinion TEXT,finished REAL)""")


def lease_token(seed,seq,owner,device):
    return hmac.new(bytes.fromhex(seed),json.dumps([str(seq),owner,device]).encode(),hashlib.sha256).hexdigest()


def note_ready(directory,owner,device,name,now):
    # A missing decision file is normal before the first paper opportunity.
    # Keeping presence separate avoids creating a misleading empty order journal.
    with closing(sqlite3.connect(directory/"qwen-devices.sqlite3",timeout=1)) as db,db:
        db.execute("""CREATE TABLE IF NOT EXISTS devices(owner TEXT,device TEXT,model TEXT,first_seen REAL,last_seen REAL,
                      PRIMARY KEY(owner,device))""")
        db.execute("""INSERT INTO devices VALUES(?,?,?,?,?) ON CONFLICT(owner,device) DO UPDATE SET
                    model=coalesce(excluded.model,devices.model),last_seen=excluded.last_seen
                    WHERE devices.last_seen<=excluded.last_seen-30 OR (excluded.model IS NOT NULL AND devices.model IS NOT excluded.model)""",
                   (owner,device,name,now,now))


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


def request(directory,owner,body,now):
    action=body["action"]
    device=body.get("device_id")
    if not isinstance(device,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}",device):
        raise Denied(400,"Dispositivo no válido.")
    if action=="peer_render":return rendered(directory,owner,device,body,now)
    keys={"action","device_id"} if action=="peer_task" else {"action","device_id","token","task_id","opinion"}
    name=body.get("device_name")
    if action=="peer_task" and "device_name" in body:
        if not isinstance(name,str) or not 1<=len(name)<=100 or not name.isprintable():
            raise Denied(400,"Modelo de dispositivo no válido.")
        keys.add("device_name")
    if set(body)!=keys:
        raise Denied(400,"Solicitud incompleta.")
    if action=="peer_task":note_ready(directory,owner,device,name,now)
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
                    AND l.device=? AND l.opinion IS NOT NULL) ORDER BY rowid DESC LIMIT 32""",(owner,device)):
                facts=json.loads(body_json)
                until=expiry(facts)
                if not facts.get("evidence") or not facts["at"]<=now<until:continue
                db.execute("INSERT OR IGNORE INTO peer_leases VALUES(?,?,?,?,?,NULL,NULL)",
                           (seq,owner,device,secrets.token_hex(32),until))
                seed=db.execute("SELECT lease_key FROM peer_leases WHERE seq=? AND owner=? AND device=?",(seq,owner,device)).fetchone()[0]
                token=lease_token(seed,seq,owner,device)
                return {"task":dict(id=str(seq),expires=until,token=token,
                    prompt="Revisa esta propuesta paper. Responde solo PASS para mantenerla o WAIT para aplazarla. Datos: "+body_json)}
            return {"task":None}
        task,token,opinion=body["task_id"],body["token"],body["opinion"]
        if not isinstance(task,str) or not re.fullmatch(r"[1-9][0-9]{0,17}",task) or opinion not in ("PASS","WAIT") or not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{64}",token):
            raise Denied(400,"Voto no válido.")
        row=db.execute("SELECT lease_key,expires,opinion FROM peer_leases WHERE seq=? AND owner=? AND device=?",(task,owner,device)).fetchone()
        if not row or not hmac.compare_digest(lease_token(row[0],task,owner,device),token):
            raise Denied(403,"La reserva no corresponde al dispositivo.")
        if row[2]==opinion:return {"accepted":True}
        if row[2] is not None or now>=row[1] or db.execute("SELECT 1 FROM peer_consensus WHERE seq=?",(task,)).fetchone():
            raise Denied(409,"La revisión ya se cerró.")
        db.execute("UPDATE peer_leases SET opinion=?,received=? WHERE seq=? AND owner=? AND device=?",(opinion,now,task,owner,device))
        return {"accepted":True}


def reconcile(db,infer,clock):
    """Freeze available votes before HP inference; its output remains a prospective comparison."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        if not db.execute("SELECT 1 FROM peer_leases WHERE opinion IS NOT NULL LIMIT 1").fetchone():return False
        now=clock()
        db.execute("UPDATE peer_consensus SET state='interrupted' WHERE state='running' AND started<?",(now-210,))
        row=db.execute("""SELECT l.seq,h.body,l.expires FROM peer_leases l JOIN decision_history h ON h.rowid=l.seq
           WHERE l.opinion IS NOT NULL AND l.expires>? AND NOT EXISTS(SELECT 1 FROM peer_consensus c WHERE c.seq=l.seq)
           ORDER BY l.expires LIMIT 1""",(now,)).fetchone()
        if not row:return False
        seq,body,until=row
        votes=[dict(opinion=o,received=at) for o,at in db.execute(
            "SELECT opinion,received FROM peer_leases WHERE seq=? AND opinion IS NOT NULL AND received<=? ORDER BY received,device",(seq,now))]
        db.execute("INSERT INTO peer_consensus VALUES(?,?,?,'running',?,NULL,NULL)",(seq,now,until,json.dumps(votes)))
    try:
        opinion=infer(dict(json.loads(body),device_opinions=votes))
        if opinion not in ("PASS","WAIT"):raise ValueError("Invalid opinion")
        finished=clock()
        state="timely" if now<=finished<until else "late"
    except Exception:
        opinion,finished,state=None,clock(),"failed"
    with db:
        db.execute("UPDATE peer_consensus SET state=?,hp_opinion=?,finished=? WHERE seq=?",(state,opinion,finished,seq))
    return True
