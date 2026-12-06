"""Attributable model reviews of sampled, committed 40-agent cycles on the HP."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import time

from agents.role_checks import VERSION, exercise, materialize
from agents.role_inference import assignment, BY_ROLE, encode, evidence_packet, infer
from engines.inference.resource_manager import ComputeBusy

FILE = "agent-advisory.sqlite3"
BATCH = 8
LOG = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_attempts(id INTEGER PRIMARY KEY,cycle TEXT,model TEXT,roles TEXT,
  started REAL,finished REAL,state TEXT,detail TEXT,durations TEXT);
CREATE TABLE IF NOT EXISTS role_choices(cycle TEXT,role INTEGER,started REAL,version TEXT,question TEXT,
  options TEXT,actual_model TEXT,choice TEXT,expected TEXT,correct INTEGER,skills TEXT,
  PRIMARY KEY(cycle,role,started));
CREATE TABLE IF NOT EXISTS chat_requests(role INTEGER PRIMARY KEY,seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS learning_requests(fingerprint TEXT PRIMARY KEY,seen REAL NOT NULL,cycle TEXT);
CREATE TABLE IF NOT EXISTS cohorts(seq INTEGER PRIMARY KEY,cycle TEXT UNIQUE NOT NULL,
  source_at TEXT NOT NULL, captured REAL NOT NULL);
CREATE TABLE IF NOT EXISTS role_receipts(
  cycle TEXT NOT NULL, role INTEGER NOT NULL, fingerprint TEXT NOT NULL, source_json TEXT NOT NULL,
  source_at TEXT NOT NULL, source_status TEXT NOT NULL, requested_model TEXT NOT NULL, actual_model TEXT,
  state TEXT NOT NULL, summary TEXT, started REAL, finished REAL, attempts INTEGER NOT NULL DEFAULT 0,
  next_try REAL NOT NULL DEFAULT 0, error TEXT, skills_supplied TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY(cycle,role));
CREATE INDEX IF NOT EXISTS roles_next ON role_receipts(cycle,state,next_try,role);
CREATE INDEX IF NOT EXISTS roles_last ON role_receipts(role,finished DESC);
CREATE TABLE IF NOT EXISTS vector_runs(cycle TEXT,model TEXT,dim INTEGER NOT NULL,n INTEGER NOT NULL,
  finished REAL NOT NULL, PRIMARY KEY(cycle,model));
CREATE TABLE IF NOT EXISTS evidence_vectors(cycle TEXT,role INTEGER,model TEXT,vector BLOB NOT NULL,
  nearest_role INTEGER,nearest_cycle TEXT,similarity REAL,
  PRIMARY KEY(cycle,role,model));
CREATE TABLE IF NOT EXISTS study_inputs(study TEXT,cycle TEXT,role INTEGER,fingerprint TEXT NOT NULL,
  PRIMARY KEY(study,cycle,role));
CREATE TABLE IF NOT EXISTS retrieval_hits(cycle TEXT,role INTEGER,model TEXT,score REAL NOT NULL,
  PRIMARY KEY(cycle,role,model));
"""


def read(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)


def connect(directory):
    db=sqlite3.connect(Path(directory)/FILE,timeout=5)
    db.row_factory=sqlite3.Row
    db.executescript(SCHEMA)
    # Schema changes and protocol handover are safe across restarts or multiple readers.
    with db:
        db.execute("BEGIN IMMEDIATE")
        old={r[1] for r in db.execute("PRAGMA table_info(cohorts)")}
        if "protocol" not in old:
            db.execute("ALTER TABLE cohorts ADD COLUMN protocol TEXT")
        if "purpose" not in old:
            db.execute("ALTER TABLE cohorts ADD COLUMN purpose TEXT")
            db.execute("UPDATE cohorts SET purpose='bootstrap' WHERE protocol=?",(VERSION,))
        old={r[1] for r in db.execute("PRAGMA table_info(role_receipts)")}
        for col in ("check_version","model_choice","grounding","grounding_reason"):
            if col not in old:
                db.execute("ALTER TABLE role_receipts ADD COLUMN "+col+" TEXT")
        from agents.role_grounding import check as historical_check
        for role,cycle,raw,summary in db.execute("""SELECT role,cycle,source_json,summary FROM role_receipts
                WHERE check_version IS NULL AND grounding IS NULL AND state='completed' AND summary IS NOT NULL LIMIT 80""").fetchall():
            observation=historical_check(role,json.loads(raw),summary)
            db.execute("UPDATE role_receipts SET grounding=?,grounding_reason=? WHERE cycle=? AND role=?",
                       (observation["state"],observation["reason"],cycle,role))
        db.execute("""UPDATE role_receipts SET state='superseded' WHERE state IN ('pending','retrying')
                      AND cycle IN (SELECT cycle FROM cohorts WHERE protocol IS NULL)""")
    return db


def request_chat_roles(directory,question):
    """An explicit specialist request queues only public role IDs. Chat contents stay private."""
    import re
    import unicodedata
    from agents.catalog import CATALOG
    def plain(s):
        return "".join(c for c in unicodedata.normalize("NFKD",s.casefold()) if not unicodedata.combining(c))
    q=plain(question)
    if not re.search(r"\b(?:agentes?|roles?|rol|especialistas?|preguntale a|consulta a|que opina|que dice)\b",q):
        return []
    found=[int(n) for n in re.findall(r"\b(?:agente|rol|especialista)\s*(?:n[º°. ]*)?(\d{1,2})\b",q)]
    found.extend(i for i,(name,_,_) in enumerate(CATALOG,1) if plain(name) in q)
    found=list(dict.fromkeys(i for i in found if i in BY_ROLE))[:3]
    path=Path(directory)/FILE
    if not found or not path.is_file():
        return found
    try:
        with closing(sqlite3.connect(path,timeout=0)) as db,db:
            at=time.time()
            db.executemany("""INSERT INTO chat_requests(role,seen) VALUES(?,?) ON CONFLICT(role)
                DO UPDATE SET seen=excluded.seen""",[(i,at) for i in found])
    except (sqlite3.Error,OSError):
        # The chat reply takes priority if an optional ledger is busy or still initializing.
        pass
    return found


def recent_chat(directory,now):
    path=Path(directory)/FILE
    if not path.is_file():
        return []
    try:
        with closing(read(path)) as db:
            return [r[0] for r in db.execute("""SELECT c.role FROM chat_requests c WHERE c.seen BETWEEN ? AND ?
                AND NOT EXISTS(SELECT 1 FROM role_receipts r WHERE r.role=c.role AND r.grounding='supported'
                AND r.check_version=? AND r.finished>=c.seen) ORDER BY c.seen DESC,c.role""",(now-300,now,VERSION))]
    except sqlite3.OperationalError:
        return []


def demand_roles(directory,now):
    from agents.opportunity_routing import pending_roles
    requested=list(pending_roles(directory,now))+recent_chat(directory,now)
    return tuple(dict.fromkeys(role for role in requested if type(role) is int and role in BY_ROLE))


def request_learning(directory,evidence):
    # Only new, measured counts of closed outcomes/labels create background demand.
    fin=evidence.get("financial") or {}
    exp=evidence.get("experiments") or {}
    phys=(evidence.get("quantum") or {}).get("physical_learning") or {}
    if fin.get("status")!="measured":
        return
    anchor={k:fin.get(k) for k in ("closed_episodes","daily_returns_count","realized_pnl_chf")}
    anchor.update(trials=exp.get("trials"),outcomes=exp.get("outcomes"),
                  trained_samples=phys.get("trained_samples"),qpu_receipts=phys.get("receipts"))
    if not any(v is not None for v in anchor.values()):
        return
    fingerprint=hashlib.sha256(encode(anchor).encode()).hexdigest()
    with closing(connect(directory)) as db,db:
        db.execute("INSERT OR IGNORE INTO learning_requests VALUES(?,?,NULL)",(fingerprint,time.time()))


def snapshot(directory,now,opportunity=()):
    """Freeze a retained source cycle. Retried roles always see the same original bytes."""
    path=Path(directory)/"agents.sqlite3"
    if not path.is_file():
        return None
    with closing(connect(directory)) as work:
        last=work.execute("SELECT seq,cycle,captured FROM cohorts WHERE protocol=? ORDER BY seq DESC LIMIT 1",(VERSION,)).fetchone()
        purpose="bootstrap"
        wanted=set(BY_ROLE)
        requests=[]
        if last:
            first=work.execute("SELECT cycle FROM cohorts WHERE protocol=? AND purpose='bootstrap' ORDER BY seq LIMIT 1",
                               (VERSION,)).fetchone()
            if first and work.execute("""SELECT 1 FROM role_receipts WHERE cycle=? AND state IN
                ('pending','running','retrying') LIMIT 1""",(first[0],)).fetchone():
                return first[0]
            requests=[r[0] for r in work.execute("SELECT fingerprint FROM learning_requests WHERE cycle IS NULL")]
            # Coalesce waiting learning receipts; market requests keep their original journal time.
            wanted=set(opportunity)
            if requests:
                wanted.update((6,30,32))
            already={r[0] for r in work.execute("""SELECT DISTINCT r.role FROM role_receipts r JOIN cohorts c USING(cycle)
                WHERE c.protocol=? AND r.state IN ('pending','running','retrying')""",(VERSION,))}
            wanted-=already
            if not wanted:
                return last["cycle"]
            purpose=("learning" if requests and wanted.intersection({6,30,32}) else
                     "chat" if wanted.issubset(set(recent_chat(directory,now))) else "opportunity")
        with closing(read(path)) as source:
            source.execute("BEGIN")
            row=source.execute("""SELECT seq,cycle,at FROM cycles WHERE seq>? AND
                cycle NOT GLOB '*[^0-9]*' AND cycle<>'' AND EXISTS
                (SELECT 1 FROM reviews WHERE reviews.cycle=cycles.cycle)
                ORDER BY seq DESC LIMIT 1""",(last["seq"] if last else 0,)).fetchone()
            if not row:
                return last["cycle"] if last else None
            seq,cycle,at=row
            rows=source.execute("""SELECT r.role,r.output FROM reviews r JOIN roles s ON r.role=s.id
                WHERE r.cycle=? AND s.suspended=0 ORDER BY r.role""",(cycle,)).fetchall()
        rows=[row for row in rows if row[0] in wanted]
        if not rows:
            return last["cycle"] if last else None
        with work:
            added=work.execute("INSERT OR IGNORE INTO cohorts(seq,cycle,source_at,captured,protocol,purpose) VALUES(?,?,?,?,?,?)",
                               (seq,cycle,at,now,VERSION,purpose)).rowcount
            if added:
                work.executemany("""INSERT INTO role_receipts
                    (cycle,role,fingerprint,source_json,source_at,source_status,requested_model,state)
                    VALUES(?,?,?,?,?,?,?,'pending')""",[(cycle,role,hashlib.sha256(raw.encode()).hexdigest(),
                    raw,at,json.loads(raw)["status"],assignment(role)["model"]) for role,raw in rows])
                if requests and purpose=="learning":
                    work.executemany("UPDATE learning_requests SET cycle=? WHERE fingerprint=? AND cycle IS NULL",
                                     [(cycle,key) for key in requests])
                # Retain recent demand and all source receipts referenced by a study.
                for key, in work.execute("SELECT cycle FROM cohorts ORDER BY seq DESC LIMIT -1 OFFSET 256").fetchall():
                    # Preserve permanently the archived input for studies which cite it.
                    if work.execute("SELECT 1 FROM cohorts WHERE cycle=? AND purpose='bootstrap'",(key,)).fetchone() or work.execute(
                            "SELECT 1 FROM study_inputs WHERE cycle=? LIMIT 1",(key,)).fetchone() or work.execute(
                            "SELECT 1 FROM role_receipts WHERE cycle=? AND state IN ('running','retrying','pending') LIMIT 1",(key,)).fetchone():
                        continue
                    for table in ("batch_attempts","role_choices","retrieval_hits","evidence_vectors","vector_runs","role_receipts","cohorts"):
                        work.execute("DELETE FROM "+table+" WHERE cycle=?",(key,))
        return cycle


def urgent(directory, now):
    path=Path(directory)/"qwen-final.sqlite3"
    if not path.is_file():
        return False
    with closing(read(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='decisions'").fetchone():
            return False
        from backend.qwen_peer import expiry
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows=db.execute("""SELECT id,at,body FROM (SELECT rowid,id,at,body FROM decisions ORDER BY rowid DESC LIMIT 80)
            WHERE at BETWEEN ? AND ? AND json_extract(body,'$.action')='pending'
            AND json_type(body,'$.pretrade_required')='object'
            AND json_type(body,'$.pretrade_consensus') IS NULL""",(now-60,now)).fetchall()
        for key,at,raw in rows:
            facts=json.loads(raw)
            if (facts["pretrade_required"].get("compute_policy") in ("hp-team-10-v1","hp-specialists-on-demand-v1") or
                expiry(facts)<=now):
                continue
            if {"decision_history","model_reviews"}<=tables and (
                    facts["pretrade_required"].get("compute_policy")=="hp-autonomous-v2"):
                ballot=db.execute("""SELECT m.state FROM decision_history h JOIN model_reviews m ON m.seq=h.rowid
                    WHERE h.id=? AND h.at=? AND h.body=?""",(key,at,raw)).fetchone()
                if ballot and ballot[0]!="running":
                    continue
            return True
        return False



PUBLIC_FIELDS=("role,cycle,fingerprint,requested_model,actual_model,state,summary,source_at,source_status,"
               "started,finished,skills_supplied,check_version,model_choice,grounding,grounding_reason,"
               "json_extract(source_json,'$.data_at') AS data_at,json_extract(source_json,'$.quality') AS source_quality")


def public_receipt(row):
    fields=("role","cycle","fingerprint","requested_model","actual_model","state","summary","source_at",
            "source_status","started","finished","check_version","model_choice","grounding","grounding_reason","data_at","source_quality")
    result={key:row[key] for key in fields}
    result["skills_supplied"]=json.loads(row["skills_supplied"])
    return result


def context(directory, *, now=None, cutoff=None, limit=4, roles=None, max_data_age=None):
    now=time.time() if now is None else now
    bound=min(cutoff,now) if cutoff is not None else now
    path=Path(directory)/FILE
    if not path.is_file() or not 1<=limit<=40:
        return []
    try:
        with closing(read(path)) as db:
            db.row_factory=sqlite3.Row
            allowed=tuple(sorted(set(roles) & BY_ROLE.keys())) if roles is not None else ()
            if roles is not None and not allowed:
                return []
            restriction=(" AND role IN ("+",".join("?" for _ in allowed)+")") if allowed else ""
            rows=db.execute("SELECT "+PUBLIC_FIELDS+" FROM role_receipts WHERE state='completed' AND grounding='supported' AND check_version IS NOT NULL "
                            "AND finished BETWEEN ? AND ?"+restriction+" ORDER BY finished DESC,role LIMIT 240",
                            (bound-3600,bound,*allowed))
            seen=set()
            notes=[]
            for row in rows:
                role=row["role"]
                if role in seen or (roles is not None and role not in roles):
                    continue
                at=datetime.fromisoformat(row["source_at"]).timestamp()
                if not bound-3600<=at<=row["finished"]<=bound:
                    continue
                if max_data_age is not None:
                    try:
                        measured=datetime.fromisoformat(row["data_at"] or "")
                    except (TypeError,ValueError):
                        continue
                    if measured.tzinfo is None or not 0<=bound-measured.timestamp()<=max_data_age:
                        continue
                notes.append(public_receipt(row))
                seen.add(role)
                if len(notes)==limit:
                    break
            return notes
    except (sqlite3.Error, ValueError):
        return []


def status(directory):
    roles={role:dict(assigned_model=assignment(role)["model"],specialist=key,state="pending",
                     latest_source_cycle=None,receipt=None, error=None)
           for role,key in sorted(BY_ROLE.items())}
    for role,item in roles.items():
        profile=assignment(role)
        item.update(mandate=profile["mandate"],assignment_reason=profile["reason"],vectors=[])
    result={"roles":roles,"vectors":[],"mode":"initial_verification_then_on_demand"}
    path=Path(directory)/FILE
    if not path.is_file():
        return result
    try:
        with closing(read(path)) as db:
            db.row_factory=sqlite3.Row
            cohort=db.execute("SELECT cycle FROM cohorts WHERE protocol=? ORDER BY seq DESC LIMIT 1",(VERSION,)).fetchone()
            if not cohort:
                return result
            for row in db.execute("""SELECT r.role,r.state,r.error,r.cycle FROM role_receipts r JOIN cohorts c USING(cycle)
                WHERE c.protocol=? AND c.seq=(SELECT max(c2.seq) FROM role_receipts r2 JOIN cohorts c2 USING(cycle)
                WHERE r2.role=r.role AND c2.protocol=?)""",(VERSION,VERSION)):
                roles[row["role"]].update(state=row["state"],error=row["error"],latest_source_cycle=row["cycle"])
            for role,setting in roles.items():
                row=db.execute("SELECT "+PUBLIC_FIELDS+" FROM role_receipts "
                               "WHERE role=? AND state='completed' AND check_version IS NOT NULL AND grounding='supported' ORDER BY finished DESC LIMIT 1",(role,)).fetchone()
                if row:
                    setting["receipt"]=public_receipt(row)
                past=db.execute("SELECT actual_model,grounding,grounding_reason,finished,cycle FROM role_receipts "
                                "WHERE role=? AND state='completed' AND check_version IS NULL ORDER BY finished DESC LIMIT 1",
                                (role,)).fetchone()
                if past:
                    setting["historical"]=dict(past)
            for entry in db.execute("""SELECT e.role,e.model,e.cycle,v.dim,v.finished,e.nearest_role,
                e.nearest_cycle,e.similarity FROM evidence_vectors e JOIN vector_runs v USING(cycle,model)
                WHERE v.finished=(SELECT max(v2.finished) FROM vector_runs v2 JOIN evidence_vectors e2
                ON (e2.cycle,e2.model)=(v2.cycle,v2.model) WHERE e2.role=e.role AND e2.model=e.model)
                ORDER BY e.role,e.model"""):
                roles[entry["role"]]["vectors"].append(dict(entry))
            result["vectors"]=[dict(r) for r in db.execute(
                """SELECT v.cycle,v.model,v.dim,v.n,v.finished FROM vector_runs v WHERE v.finished=(SELECT max(w.finished) FROM vector_runs w WHERE w.model=v.model) ORDER BY model""")]
    except sqlite3.OperationalError as exc:
        result["error"]=type(exc).__name__
    return result


def skill_context(directory,role):
    try:
        from agents.role_skills import guidance
    except ModuleNotFoundError as exc:
        if exc.name!="agents.role_skills":
            raise
        return [],[]
    result=guidance(directory,role)
    return result.get("eligible",[]),result.get("instructions",[])


def step(directory, *, now=None, generate=infer, priority=urgent, stopping=None):
    """One bounded claim, no model call in a trading or HTTP request thread."""
    now=time.time() if now is None else now
    opportunity=demand_roles(directory,now)
    cycle=snapshot(directory,now,opportunity)
    if not cycle:
        return "no_evidence"
    if priority(directory,now):
        return "pretrade_priority"
    with closing(connect(directory)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Request deadline is 420 s. An abandoned process can never permanently strand a role.
            db.execute("""UPDATE role_receipts SET state='retrying',error='Interrupted',next_try=?
                WHERE state='running' AND started<?""",(now,now-480))
            due=db.execute("""SELECT r.role,r.cycle,r.requested_model,r.attempts,r.error,c.seq,c.purpose FROM role_receipts r
                JOIN cohorts c USING(cycle) WHERE c.protocol=? AND state IN ('pending','retrying') AND next_try<=?""",
                (VERSION,now)).fetchall()
            first=min(due,key=lambda r:(r["role"] not in opportunity,r["purpose"]!="bootstrap",
                      r["seq"],r["attempts"],r["role"]),default=None)
            if not first:
                return "idle"
            cycle,model=first["cycle"],first["requested_model"]
            # Retry only the mistaken analyst after a real choice. An empty model
            # envelope may be repaired for all affected roles in one weight load.
            isolate=first["error"]=="IncorrectSelection" or first["attempts"]>=3
            capacity=1 if isolate else BATCH
            rows=db.execute("""SELECT * FROM role_receipts WHERE cycle=? AND requested_model=?
                AND state IN ('pending','retrying') AND next_try<=? ORDER BY attempts,role LIMIT ?""",
                (cycle,model,now,capacity)).fetchall()
            db.executemany("""UPDATE role_receipts SET state='running',started=?,attempts=attempts+1
                WHERE cycle=? AND role=?""",[(now,cycle,row["role"]) for row in rows])
        try:
            with closing(read(Path(directory)/"agents.sqlite3")) as src:
                off={role for role, in src.execute("SELECT id FROM roles WHERE suspended=1")}
            active=[r for r in rows if r["role"] not in off]
            with db:
                db.executemany("""UPDATE role_receipts SET state='suspended' WHERE cycle=? AND role=?""",
                               [(cycle,r["role"]) for r in rows if r["role"] in off])
            if not active:
                return "suspended"
            packets=[]
            exercises={}
            supplied={}
            for row in active:
                sample=exercise(row["role"],json.loads(row["source_json"]),row["fingerprint"])
                if row["attempts"]:
                    # A failed selection gets a fresh presentation of the SAME evidence,
                    # independently from other roles, without revealing the expected answer.
                    options=sample["choices"]
                    letters=list(options)
                    offset=row["attempts"]%len(letters)
                    remap={key:letters[(i+offset)%len(letters)] for i,key in enumerate(letters)}
                    from agents.role_retry import question as retry_question
                    sample={**sample,"question":retry_question(row["role"],sample),
                            "choices":{remap[key]:val for key,val in options.items()},"expected":remap[sample["expected"]]}
                elif len(active)==1 and row["role"]==37:
                    from agents.role_queue import applicable
                    if applicable(37,sample["choices"],sample["evidence"]):
                        from agents.role_retry import question as retry_question
                        sample=dict(sample,question=retry_question(37,sample))
                exercises[row["role"]]=sample
                packet={key:sample[key] for key in ("question","evidence","choices")}
                packet.update(id=row["role"],role=assignment(row["role"])["name"])
                names,instructions=skill_context(directory,row["role"])
                if instructions:
                    packet["guidance"]=instructions
                supplied[row["role"]]=names
                packets.append(packet)
            if generate is infer:
                def yield_to():
                    try:
                        return bool(stopping and stopping()) or priority(directory,time.time())
                    except sqlite3.OperationalError:
                        return False
                answers=generate(active,packets,model,yield_to=yield_to)
            else:
                answers=generate(active,packets,model)
            finished=time.time()
            with db:
                db.execute("BEGIN IMMEDIATE")
                passed=0
                for row in active:
                    role=row["role"]
                    sample=exercises[role]
                    selected=answers[role]
                    try:
                        conclusion=materialize(sample,selected)
                    except ValueError:
                        conclusion=None
                    performance=getattr(answers,"performance",None) or {}
                    if performance.get("selection_mode")=="queue-booleans-v1":
                        from agents.role_queue import matches_evidence
                        if not matches_evidence(performance["semantic_readings"][str(role)],sample["evidence"]):
                            conclusion=None
                    ok=conclusion is not None
                    db.execute("INSERT OR IGNORE INTO role_choices VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (cycle,role,now,VERSION,sample["question"] + ("\n" + performance["semantic_prompt"] if performance.get("selection_mode")=="queue-booleans-v1" else ""),encode(sample["choices"]),
                                model,selected,sample["expected"],int(ok),encode(supplied[role])))
                    db.execute("""UPDATE role_receipts SET state=?,actual_model=?,summary=?,finished=?,
                        error=?,next_try=?,skills_supplied=?,check_version=?,model_choice=?,grounding=?,
                        grounding_reason=? WHERE cycle=? AND role=? AND state='running' AND started=?""",
                        ("completed" if ok else "retrying",model,conclusion,finished if ok else None,
                         None if ok else "IncorrectSelection",0 if ok else finished+min(300,10*row["attempts"]+10),
                         encode(supplied[role]),VERSION,selected,"supported" if ok else "contradicted",
                         "Conclusión verificada con las métricas del ciclo." if ok else "La elección contradice la evidencia.",
                         cycle,role,now))
                    passed+=int(ok)
                db.execute("INSERT INTO batch_attempts(cycle,model,roles,started,finished,state,detail,durations) VALUES(?,?,?,?,?,?,?,?)",
                           (cycle,model,encode([r["role"] for r in active]),now,finished,"received",
                            f"{passed}/{len(active)}",encode(getattr(answers,"performance",None))))
            return "completed"
        except Exception as exc:
            busy=isinstance(exc,ComputeBusy)
            delay=3 if busy else min(300,10*(2**min(5,first["attempts"])))
            with db:
                db.execute("INSERT INTO batch_attempts(cycle,model,roles,started,finished,state,detail) VALUES(?,?,?,?,?,?,?)",
                           (cycle,model,encode([r["role"] for r in rows]),now,time.time(),
                            "yielded" if busy and time.time()-now>1 else "busy" if busy else "error",type(exc).__name__))
                db.executemany("""UPDATE role_receipts SET state='retrying',error=?,next_try=?,
                    attempts=attempts-? WHERE cycle=? AND role=? AND state='running' AND started=?""",
                    [(type(exc).__name__,time.time()+delay,int(busy),cycle,row["role"],now) for row in rows])
            if not busy:
                LOG.warning("Advisory batch %s %s failed: %s",cycle,model,exc)
            return "busy" if busy else "retrying"


def recover_previous_worker(directory,now):
    """Called only after acquisition of the exclusive writer lease for this worker."""
    if not (Path(directory)/FILE).is_file():
        return 0
    with closing(connect(directory)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        rows=db.execute("""SELECT r.cycle,r.role,r.requested_model,r.started,c.protocol
            FROM role_receipts r JOIN cohorts c USING(cycle) WHERE r.state='running'""").fetchall()
        groups={}
        for row in rows:
            key=(row["cycle"],row["requested_model"],row["started"])
            groups.setdefault(key,[]).append(row["role"])
            active=row["protocol"]==VERSION
            db.execute("""UPDATE role_receipts SET state=?,error='Interrupted', next_try=?,attempts=max(0,attempts-1)
                WHERE cycle=? AND role=? AND state='running'""",
                ("retrying" if active else "superseded",now,row["cycle"],row["role"]))
        for (cycle,model,started),roles in groups.items():
            db.execute("""INSERT INTO batch_attempts(cycle,model,roles,started,finished,state,detail)
                VALUES(?,?,?,?,?,'interrupted',?)""",(cycle,model,encode(roles),started,now,
                "Previous worker exited; reconciliation time recorded, no model output received."))
        return len(rows)


def worker(directory,stop):
    # One background owner across restarts and maintenance commands.
    from backend.authority import exclusive
    while not stop.is_set():
        try:
            with exclusive(Path(directory)/"role-advisory-worker"):
                recover_previous_worker(directory,time.time())
                _run(directory,stop)
                return
        except RuntimeError:
            stop.wait(5)


def _run(directory,stop):
    from agents.role_vectors import index_one
    while not stop.is_set():
        try:
            result=step(directory,stopping=stop.is_set)
            if result in ("idle","completed") and not stop.is_set() and not urgent(directory,time.time()):
                indexed=index_one(directory,yield_to=lambda:stop.is_set() or urgent(directory,time.time()))
                if indexed=="completed":
                    result=indexed
        except ComputeBusy:
            result="busy"
        except Exception:
            LOG.exception("Agent advisory worker could not progress")
            result="retrying"
        stop.wait(2 if result=="completed" else (5 if result in ("busy","pretrade_priority","retrying") else 20))
