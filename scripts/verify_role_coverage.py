"""Reconcile a cohort's evidence, actual model choices, vector indexes and committee independently."""
import argparse
from array import array
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import sys

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agents.analysts import FUNCTIONS
from agents.catalog import CATALOG
from agents.role_checks import VERSION, exercise, materialize
from agents.role_inference import assignment
from engines.inference.ollama_local import MODELS

VECTOR_DIMS={MODELS['memory']:1024,MODELS['embedding']:768}


def read_only(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return db


def vector_report(db, cycle, roles):
    records=[]
    for model,dim in VECTOR_DIMS.items():
        run=db.execute("SELECT dim,n,finished FROM vector_runs WHERE cycle=? AND model=?",(cycle,model)).fetchone()
        vectors=db.execute("SELECT role,vector FROM evidence_vectors WHERE cycle=? AND model=?",(cycle,model)).fetchall()
        seen=set()
        for role,blob in vectors:
            if not isinstance(blob,bytes) or len(blob)!=4*dim:
                raise ValueError(f"Dimensión vectorial incorrecta para {model}, rol {role}")
            values=array("f",blob)
            if not all(map(math.isfinite,values)) or not any(values):
                raise ValueError(f"Vector inválido para {model}, rol {role}")
            seen.add(role)
        if run and (run["dim"]!=dim or run["n"]!=len(seen)):
            raise ValueError("El índice vectorial no concuerda con sus filas: "+model)
        records.append(dict(model=model,dimension=run["dim"] if run else None,expected_dimension=dim,
                            rows=len(seen),complete=bool(run and seen==roles),finished=run["finished"] if run else None))
    return records


def proposal_routing_report(directory):
    """Review the most recent persisted application, independently of cohort coverage."""
    result={"policy":"hp-specialists-on-demand-v1","latest_application":None}
    path=directory/"qwen-final.sqlite3"
    if not path.is_file():return result
    with closing(read_only(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_history'").fetchone():
            return result
        rows=db.execute("""SELECT id,at,body FROM decision_history
                          WHERE json_type(body,'$.pretrade_consensus.routing_evidence')='object'
                          ORDER BY rowid DESC LIMIT 1""").fetchall()
    if not rows:return result
    row=rows[0]
    facts=json.loads(row["body"])
    receipt=facts["pretrade_consensus"]["routing_evidence"]
    if receipt.get("policy")!=result["policy"]:
        return result
    from agents.opportunity_routing import hash_value
    fingerprint=receipt.get("digest")
    if fingerprint != hash_value({k:v for k,v in receipt.items() if k!="digest"}):
        raise ValueError("La asignación por propuesta carece de una huella válida")
    if receipt.get("request_id") and receipt["request_id"]!=row["id"]:
        raise ValueError("La asignación se refiere a otra propuesta")
    parts=receipt.get("participants",[])
    models={p["model"] for p in parts}
    if receipt.get("observed")!=len(models):
        raise ValueError("El número de modelos atribuibles no coincide con los participantes")
    result["latest_application"]={"request_id":row["id"],"proposal_at":row["at"],"digest":fingerprint,
                                 "state":receipt.get("state"),"observed":len(models),"models":sorted(models),
                                 "requested_roles":receipt.get("requested_roles"),"queued_roles":receipt.get("queued_roles"),
                                 "opinion":receipt.get("opinion")}
    return result


def checked_queue_attempt(entry, options, sample, documented):
    from agents.role_queue import PROMPT, matches_evidence, translate

    question = entry["question"]
    marked = any(question == form + "\n" + PROMPT for form in documented)
    try:
        batch = json.loads(entry["batch_performance"] or "null") or {}
        actual = batch.get("selection_mode") == "queue-booleans-v1"
        if actual != marked:
            raise ValueError("La presentación semántica no coincide con su recibo")
        if not actual:
            return None
        raw = json.loads(batch["raw_selection"])
        if set(raw) != {"37"} or batch["semantic_prompt"] != PROMPT:
            raise ValueError("El modelo no devolvió el formato de cola documentado")
        observation = raw["37"]
        saved = batch["semantic_readings"]
        if (set(observation) != {"hay_id", "hay_trabajos"}
                or any(type(v) is not bool for v in observation.values())
                or json.dumps(saved,sort_keys=True) != json.dumps(raw,sort_keys=True)
                or translate(options,observation) != entry["choice"]):
            raise ValueError("El dictamen de la cola difiere de la salida real de Ollama")
        return bool(matches_evidence(observation,sample["evidence"]))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Falta una salida verificable del modelo de la cola") from exc


def checked_role(row, entries, original):
    role=row["role"]
    raw=row["source_json"].encode("utf-8")
    source=json.loads(raw)
    if sha256(raw).hexdigest()!=row["fingerprint"] or row["source_status"]!=source["status"]:
        raise ValueError(f"La huella de la observación del rol {role} no coincide")
    if original and original["output"].encode("utf-8")!=raw:
        raise ValueError(f"La observación conservada del rol {role} no coincide")
    assigned=assignment(role)["model"]
    sample=exercise(role,source,row["fingerprint"])
    if row["requested_model"]!=assigned:
        raise ValueError(f"Asignación de modelo incorrecta para {role}")
    from agents.role_retry import accepted_questions as documented_questions
    accepted_questions = documented_questions(role, sample)
    choices = sample["choices"]
    expected_text = materialize(sample, sample["expected"])
    latest=None
    for entry in entries:
        options = json.loads(entry["options"])
        selected = entry["choice"]
        if (not isinstance(options, dict) or set(options)!=set(choices)
                or not all(isinstance(option, str) for option in options.values())
                or sorted(options.values())!=sorted(choices.values())):
            raise ValueError(f"Las opciones guardadas del rol {role} contradicen su fuente")
        # Recompute the correct displayed letter from the original observation and meaning.
        expected_letter = next(key for key, text in options.items() if text==expected_text)
        grounded = checked_queue_attempt(entry,options,sample,accepted_questions) if role==37 else None
        correct = selected==expected_letter and grounded is not False
        if (entry["actual_model"]!=assigned or (grounded is None and entry["question"] not in accepted_questions)
                or selected not in options or entry["expected"]!=expected_letter or entry["correct"]!=int(correct)):
            raise ValueError(f"El intento guardado del rol {role} contradice su fuente")
        if entry["started"]==row["started"]:
            latest=entry
    if row["state"]!="completed":
        if row["grounding"]=="contradicted" and latest and (latest["correct"] or row["model_choice"]!=latest["choice"]):
            raise ValueError(f"Reintento incorrectamente conciliado para el rol {role}")
        return None
    if (row["actual_model"]!=assigned or row["check_version"]!=VERSION or row["grounding"]!="supported"
            or latest is None or latest["correct"]!=1 or latest["choice"]!=row["model_choice"]
            or row["summary"]!=expected_text or json.loads(row["skills_supplied"])!=json.loads(latest["skills"])
            or row["finished"] is None or row["started"] is None or row["finished"]<row["started"]):
        raise ValueError(f"No está verificado el resultado atribuido al rol {role}")
    return dict(role=role,name=CATALOG[role-1][0],model=assigned,choice=row["model_choice"],
                source_status=row["source_status"],fingerprint=row["fingerprint"],finished=row["finished"],
                skills_supplied=json.loads(row["skills_supplied"]))


def audit(directory, cycle=None):
    path=directory/"agent-advisory.sqlite3"
    roles=set(FUNCTIONS)
    if roles!=set(range(1,len(CATALOG)+1)):raise ValueError("El catálogo y los analizadores difieren")
    base=dict(state="waiting",protocol=VERSION,verified=0,required=len(roles),embeddings=[],proposal_routing=proposal_routing_report(directory))
    if not path.exists():return base
    with closing(read_only(path)) as db:
        if "protocol" not in {r["name"] for r in db.execute("PRAGMA table_info(cohorts)")}:
            return dict(base,reason="Aún no hay cohortes con el protocolo de comprobación")
        clause="AND c.cycle=?" if cycle is not None else ""
        args=(VERSION,VERSION,cycle) if cycle is not None else (VERSION,VERSION)
        row=db.execute("""SELECT c.cycle FROM cohorts c LEFT JOIN role_receipts r ON r.cycle=c.cycle
                       AND r.state='completed' AND r.check_version=? AND r.grounding='supported'
                       WHERE c.protocol=? """+clause+" GROUP BY c.seq,c.cycle ORDER BY count(r.role) DESC,c.seq DESC LIMIT 1",args).fetchone()
        if not row:return dict(base,reason="Sin cohorte del protocolo para esta solicitud")
        cycle=row["cycle"]
        receipts=db.execute("SELECT * FROM role_receipts WHERE cycle=? ORDER BY role",(cycle,)).fetchall()
        choices={}
        for e in db.execute("""SELECT c.*,b.durations AS batch_performance FROM role_choices c
            LEFT JOIN batch_attempts b ON b.cycle=c.cycle AND b.model=c.actual_model AND b.started=c.started
                AND b.state='received'
            WHERE c.cycle=? AND c.version=? ORDER BY c.started""",(cycle,VERSION)):
            choices.setdefault(e["role"],[]).append(e)
        vectors=vector_report(db,cycle,roles)
    checked=[]
    with closing(read_only(directory/"agents.sqlite3")) as reg:
        active={r[0] for r in reg.execute("SELECT id FROM roles WHERE suspended=0")}
        for receipt in receipts:
            role=receipt["role"]
            if role not in roles:raise ValueError(f"Rol desconocido: {role}")
            original=reg.execute("SELECT output FROM reviews WHERE cycle=? AND role=?",(cycle,role)).fetchone()
            result=checked_role(receipt,choices.get(role,()),original)
            if result:checked.append(result)
    ids={r["role"] for r in checked}
    return dict(base,state="verified" if ids==roles==active and all(v["complete"] for v in vectors) else "partial",cycle=cycle,verified=len(ids),
                pending=sorted(roles-ids),suspended=sorted(roles-active),roles=checked,
                generation_models=sorted({r["model"] for r in checked}),embeddings=vectors,
                incorrect_choices=sum(not r["correct"] for rows in choices.values() for r in rows))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,default=Path("data/qunbit-v02"))
    parser.add_argument("--cycle")
    parser.add_argument("--detail",action="store_true")
    args=parser.parse_args()
    report=audit(args.data,args.cycle)
    if not args.detail:report.pop("roles",None)
    print(json.dumps(report,ensure_ascii=True))
    raise SystemExit(0 if report["state"]=="verified" else 1)
