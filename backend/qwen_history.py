"""Read-only, bounded pages from the owner's Qwen journals."""
import json
import sqlite3
from contextlib import closing

from backend.identity import Denied
from backend.proposal_activity import scope_text, routing_evidence
from learning.qwen_rules import location

# Only these statements are eligible. No request text is part of an SQL identifier.
SOURCES = {
    "decisions": ("decisions","at"),
    "jobs": ("events","started"),
    "incidents": ("events","started"),
    "errors": ("audit_errors","at"),
    "proposals": ("proposals","created"),
    "reviews": ("runs","at"),
    "rules": ("rules","start"),
    "changes": ("rule_changes","at"),
    "publications": ("publication_log","at"),
}
PAGE = 15
STATES = {"testing":"en prueba","active":"activa","retired":"retirada","rejected":"descartada"}
OUTCOMES = {"timely":"respondió a tiempo","late":"respondió demasiado tarde","failed":"falló","expired":"caducó"}


def pretrade_detail(policy):
    """Explain only the pre-execution evidence persisted on this proposal."""
    review = policy.get("pretrade_consensus")
    if not isinstance(review, dict):
        if policy.get("pretrade_required") and policy.get("action") == "pending":
            required = policy["pretrade_required"]
            if required.get("compute_policy") == "hp-specialists-on-demand-v1":
                return "El HP registró la propuesta para aplicar los controles del motor."
            if required.get("compute_policy") == "hp-autonomous-v2":
                return "Se solicitó la revisión del HP. Los dispositivos pueden aportar su análisis."
            return "El motor estaba esperando los análisis del HP y de los dispositivos que exigía la regla vigente en ese momento."
        return ""
    if review.get("policy") == "hp-specialists-on-demand-v1" or routing_evidence(policy):
        status = review.get("status")
        if status == "not_consulted":
            return str(policy.get("reason") or "Un control del motor detuvo la propuesta antes de consultar a los especialistas.")
        if status == "timely" and review.get("hp_opinion") == "PASS":
            return "El motor dio paso a los siguientes controles de ejecución."
        return str(policy.get("reason") or "El motor dejó en espera la propuesta.")
    votes = []
    for vote in review.get("votes") or []:
        if not isinstance(vote, dict):
            continue
        name = vote.get("name") or ("Equipo " + str(vote.get("device") or "")[-6:])
        opinion = {"PASS": "seguir", "WAIT": "esperar"}.get(vote.get("opinion"))
        if opinion:
            votes.append(f"{name} votó por {opinion}")
    result = []
    if votes:
        result.append(". ".join(votes) + ".")
    hp_vote = {"PASS": "seguir", "WAIT": "esperar"}.get(review.get("hp_vote"))
    if hp_vote:
        result.append(f"En su propio análisis, el HP votó por {hp_vote}.")
    if review.get("status") == "timely" and review.get("hp_opinion") in ("PASS", "WAIT"):
        if review.get("policy") == "hp-autonomous-v2":
            result.append("El HP autorizó la propuesta." if review["hp_opinion"] == "PASS"
                          else "El HP decidió esperar.")
        elif review["hp_opinion"] == "WAIT":
            result.append("Tras revisar los votos, el HP decidió esperar.")
        else:
            result.append("Tras revisar los votos, el HP autorizó la propuesta.")
    if policy.get("reason"):
        result.append(str(policy["reason"]))
    return " ".join(result) or "Falta una autorización vigente del HP para esta propuesta."


def describe(kind,r):
    if kind=="decisions":
        d=json.loads(r["body"])
        trade={"buy":"compra","sell":"venta"}.get(d.get("side"),"operación")
        providers=", ".join(dict.fromkeys(p["provider"] for p in d.get("physical",[]) if p.get("provider")))
        prior = pretrade_detail(d)
        if prior:
            return f"{d['market']} · {trade}", prior + (" Aportaron datos físicos " + providers + "." if providers else "")
        return (f"{d['market']} · {trade}", ("El motor decidió esperar antes de ejecutar la propuesta." if d.get("action")=="wait" else "El motor dejó pasar la propuesta para los siguientes controles.")+
                (" Aportaron datos "+providers+"." if providers else " La revisión utilizó los datos del motor."))
    if kind=="errors":
        return ("Revisión interrumpida","El auditor local tuvo un problema de tipo "+r["category"]+". La revisión quedó pendiente.")
    if kind in ("jobs","incidents"):
        return (r["provider"]+" · "+OUTCOMES.get(r["outcome"],"estado sin clasificar"),
                ("Qwen ya revisó la incidencia." if r["reviewed"] else "El auditor registró el resultado.")+
                (f" El trabajo tardó {r['latency']:.0f} segundos." if r["latency"] is not None else ""))
    if kind=="proposals":
        return (r["provider"], "Qwen propuso mantener los envíos actuales." if r["choice"]=="KEEP" else
                f"Qwen propuso enviar solo cuando queden al menos {r['choice']} segundos para recibir el resultado.")
    if kind=="reviews":
        d=json.loads(r["report"])
        return ("Revisión del sistema", f"El total acumulado era de {d.get('incidents_reviewed',0)} incidencias revisadas. "+
                (f"Quedaron {len(d['coverage_gaps'])} fuentes sin comprobar." if d.get("coverage_gaps") else ""))
    if kind=="publications":
        return ("Actualización de la aplicación",r["message"])
    scope = "compras en "+r["choice"] if r["scope"]=="paper" else "envíos a "+r["scope"].partition("/")[2]
    return ("Regla de "+scope, "Su estado "+("pasó a ser " if kind=="changes" else "actual es ")+STATES.get(r["status"],"desconocido")+".")


def page(directory, body, audit_dir=None):
    kind=body.get("kind","decisions")
    offset=body.get("offset",0)
    snapshot=body.get("snapshot")
    if not isinstance(kind,str) or kind not in SOURCES or type(offset) is not int or not 0<=offset<=2**53-1 or (snapshot is not None and (type(snapshot) is not int or not 0<=snapshot<=2**53-1)):
        raise Denied(400,"Página de historial no válida.")
    file=(directory/"qwen-final.sqlite3") if kind=="decisions" else ((audit_dir or location())/"audit.sqlite3")
    result=dict(kind=kind,items=[],total=0,snapshot=0,next_offset=None)
    if not file.is_file():
        return result
    table,stamp=SOURCES[kind]
    with closing(sqlite3.connect(file.resolve().as_uri()+"?mode=ro",uri=True,timeout=2)) as db:
        db.row_factory=sqlite3.Row
        if kind=="decisions" and db.execute("SELECT 1 FROM sqlite_master WHERE name='decision_history'").fetchone():
            table="decision_history"
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
            return result
        db.execute("BEGIN")
        if snapshot is None:
            snapshot=db.execute(f"SELECT coalesce(max(rowid),0) FROM {table}").fetchone()[0]
        condition="rowid<=? AND outcome!='timely'" if kind=="incidents" else "rowid<=?"
        total=db.execute(f"SELECT count(*) FROM {table} WHERE {condition}",(snapshot,)).fetchone()[0]
        rows=db.execute(f"SELECT * FROM {table} WHERE {condition} ORDER BY {stamp} DESC,rowid DESC LIMIT ? OFFSET ?",(snapshot,PAGE,offset))
        for r in rows:
            title,detail=describe(kind,r)
            item=dict(at=r[stamp], title=title, detail=detail)
            if kind=="decisions":
                proof=routing_evidence(json.loads(r["body"]))
                if proof:
                    item["routing_evidence"]=proof
                    item["detail"]+=" "+scope_text(proof)
            result["items"].append(item)
    return dict(result,total=total,snapshot=snapshot,next_offset=offset+PAGE if offset+PAGE<total else None)
