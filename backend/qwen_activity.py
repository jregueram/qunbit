"""Merge Qwen's recorded actions and settled paper orders into one owner activity feed."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from backend.identity import Denied
from backend.qwen_history import SOURCES, describe
from learning.qwen_rules import location

PAGE = 15


def money(cents):
    return format(Decimal(cents)/100, ".2f").replace(".", ",") + " CHF"


def explain(kind, row):
    if kind in ("wallet","market"):
        buying = row["side"] == "buy"
        market = row["market_key"] if kind == "market" else row["asset"]
        venue, _, pair = market.partition(":")
        label = (pair.replace("_","/")+" en "+venue.capitalize()) if pair else market
        title = ("Compra paper ejecutada" if buying else "Venta paper ejecutada")+" · "+label
        actor = "El motor" if kind=="wallet" or row["origin"]=="automatic" else "El titular"
        total = row["gross"] + (row["fee"] if buying else -row["fee"])
        detail = (actor+(" compró por " if buying else " vendió por ")+money(row["gross"])+
                  ". La comisión fue de "+money(row["fee"])+
                  (". Salieron " if buying else ". Entraron ")+money(total)+" de la cartera simulada.")
        if not buying:
            detail=detail.replace(" de la cartera simulada.", " en la cartera simulada.")
        if kind=="market" and row["receipt"]:
            receipt=json.loads(row["receipt"])
            policy=(receipt.get("committee") or {}).get("qwen_final") or {}
            if policy.get("action")=="pass":
                detail+=" Las reglas de Qwen permitieron que el motor siguiera adelante."
                if not policy.get("physical"):
                    detail+=" En esa decisión no intervino ningún resultado cuántico físico."
        return title,detail
    if kind in ("optimizer","codex"):
        title="Análisis de la cartera paper" if kind=="optimizer" else "Revisión programada de Codex"
        if row["finished"] is None:
            return title,"La revisión está en marcha."
        if row["n"] is None:
            return title,"La revisión terminó sin una valoración financiera disponible."
        detail=f"El informe recoge {row['n']} operaciones acumuladas y {row['closed'] or 0} posiciones cerradas."
        if row["fees"] is not None:
            detail+=" Las comisiones acumuladas eran "+format(row["fees"],".2f").replace(".",",")+" CHF."
        if row["failed"]:
            detail+=" Se registró una incidencia durante la revisión."
        return title,detail
    if kind == "consensus":
        votes = json.loads(row["opinions"] or "[]")
        support = sum(v.get("opinion") == "PASS" for v in votes)
        wait = sum(v.get("opinion") == "WAIT" for v in votes)
        outcome = {"PASS": "seguir adelante", "WAIT": "esperar"}.get(row["hp_opinion"])
        status = {
            "running": "El servidor está estudiando la propuesta.",
            "late": "La respuesta llegó después de vencer el precio.",
            "failed": "El servidor no pudo completar la revisión.",
            "interrupted": "La revisión se interrumpió.",
        }.get(row["state"], "")
        detail = f"Opiniones recibidas para esta propuesta: {support} a favor de seguir y {wait} a favor de esperar."
        if outcome:
            detail += f" Al contrastarlas con los datos del motor, Qwen del servidor propuso {outcome}."
        if status:
            detail += " " + status
        return f"Análisis compartido · propuesta {row['seq']}", detail + " Esta evaluación está en pruebas."
    if kind=="opinions":
        state=row["state"]
        text={"running":"Qwen está revisando la propuesta.", "expired":"Los precios habían caducado al empezar.",
              "interrupted":"La revisión se interrumpió.", "failed":"El modelo no pudo responder.",
              "late":"La respuesta llegó cuando el precio ya había caducado.",
              "timely":"La respuesta llegó mientras el precio seguía vigente."}.get(state,"Estado pendiente.")
        if row["opinion"] in ("PASS","WAIT"):
            text += " Su opinión fue "+("seguir adelante." if row["opinion"]=="PASS" else "esperar.")
        return "Segunda opinión de Qwen",text+" Esta comparación sirve para evaluar el modelo."
    return describe(kind,row)


def activity(directory, body, audit_dir=None):
    before=body.get("before")
    sources={k:v for k,v in SOURCES.items() if k!="incidents"}
    sources.update(consensus=("peer_consensus","coalesce(finished,started)"),wallet=("fills","at"),market=("market_fills","at"),opinions=("model_reviews","coalesce(finished,started)"),
                   optimizer=("cycles","coalesce(finished,started)"),codex=("cycles","coalesce(finished,started)"))
    if before is not None and not (
        isinstance(before,list) and len(before)==3 and type(before[0]) in (int,float)
        and 0<=before[0]<=1e12 and isinstance(before[1],str) and before[1] in sources
        and type(before[2]) is int and 0<before[2]<2**63):
        raise Denied(400,"Página de actividad no válida.")
    items=[]
    for filename,kinds in ((directory/"paper_v2.sqlite3",("wallet","market")),
                           (directory/"qwen-final.sqlite3",("decisions","opinions","consensus")),
                           (directory/"autonomous-optimizer.sqlite3",("optimizer",)),
                           (directory.parent.parent/".qunbit"/"automation"/"history.sqlite3",("codex",)),
                           ((audit_dir or location())/"audit.sqlite3",tuple(k for k in SOURCES if k not in ("decisions","incidents")))):
        if not filename.is_file():
            continue
        with closing(sqlite3.connect(filename.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)) as db:
            db.row_factory=sqlite3.Row
            db.execute("BEGIN")
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for kind in kinds:
                table,stamp=sources[kind]
                if kind=="decisions" and "decision_history" in tables:
                    table="decision_history"
                if table not in tables:
                    continue
                params=[]
                where=""
                if before:
                    where=f"WHERE ({stamp},?,rowid)<(?,?,?)"
                    params=[kind,*before]
                financial_cols="""finished,json_extract(report,'$.financial.operations') AS n,
                    json_extract(report,'$.financial.closed_episodes') AS closed,
                    json_extract(report,'$.financial.fees_chf') AS fees"""
                cols={"optimizer":financial_cols+",error AS failed","codex":financial_cols+",json_extract(report,'$.error') AS failed","wallet":"asset,side,gross,fee","market":"market_key,side,gross,fee,origin,receipt"}.get(kind,"*")
                query=f"SELECT rowid AS seq,{stamp} AS moment,{cols} FROM {table} {where} ORDER BY {stamp} DESC,rowid DESC LIMIT ?"
                for row in db.execute(query,(*params,PAGE+1)):
                    title,detail=explain(kind,row)
                    cursor=[row["moment"],kind,row["seq"]]
                    items.append((cursor,dict(id=f"{kind}-{row['seq']}",at=cursor[0],kind=kind,title=title,detail=detail)))
    items.sort(key=lambda pair:pair[0],reverse=True)
    page=dict(items=[r for _,r in items[:PAGE]],next=items[PAGE-1][0] if len(items)>PAGE else None)
    if before is None:
        page["latest_trade"]=next((r for _,r in items if r["kind"] in ("wallet","market")),None)
    return page
