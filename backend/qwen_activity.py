"""Merge Qwen's recorded actions and settled paper orders into one owner activity feed."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from datetime import datetime
from backend.identity import Denied
from backend.activity_outcomes import amend_page
import time
from backend.proposal_activity import proposal_from, review_text, scope_text, routing_evidence
from backend.qwen_history import SOURCES, describe, pretrade_detail
from learning.qwen_rules import location

PAGE = 15


def money(cents):
    return format(Decimal(cents)/100, ".2f").replace(".", ",") + " CHF"


def explain(kind, row):
    if kind in ("wallet","market"):
        buying = row["side"] == "buy"
        market = row["market_key"] if kind == "market" else row["asset"]
        venue, _, pair = market.partition(":")
        label = (pair.replace("_","/")+" en "+venue.capitalize()) if pair else market+" en Kraken" if kind=="wallet" else market
        title = ("Compra paper ejecutada" if buying else "Venta paper ejecutada")+" · "+label
        actor = "El motor" if kind=="wallet" or row["origin"]=="automatic" else "El titular"
        total = row["gross"] + (row["fee"] if buying else -row["fee"])
        detail = (actor+(" compró por " if buying else " vendió por ")+money(row["gross"])+
                  ". La comisión fue de "+money(row["fee"])+
                  (". Salieron " if buying else ". Entraron ")+money(total)+" de la cartera simulada.")
        if not buying:
            detail=detail.replace(" de la cartera simulada.", " en la cartera simulada.")
        if "receipt" in row.keys() and row["receipt"]:
            receipt=json.loads(row["receipt"])
            policy=(receipt.get("committee") or {}).get("qwen_final") or {}
            limits = receipt.get("campaign_limits") or (receipt.get("committee") or {}).get("campaign_limits")
            if buying and limits and isinstance(limits.get("permitted_cents"), int):
                detail += (" Antes de comprar, quedaban " + money(limits["permitted_cents"])
                           + " disponibles para esta orden al contar el efectivo y lo ya invertido"
                           + " en el activo y en la plataforma. Ese máximo incluye la comisión.")
            if policy.get("action")=="pass":
                detail += " " + (pretrade_detail(policy) or "Los controles del HP permitieron que el motor siguiera adelante.")
                providers = list(dict.fromkeys(r["provider"] for r in policy.get("physical") or []
                                                if isinstance(r, dict) and r.get("provider")))
                if providers:
                    detail += " Para esta orden se tuvo en cuenta la medición de " + ", ".join(providers) + "."
                elif not policy.get("physical"):
                    detail+=" En esa decisión no intervino ningún resultado cuántico físico."
        elif kind=="wallet":
            detail+=" Este recibo no acredita si intervino una QPU."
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
        abstained=sum(v.get("opinion")=="ABSTAIN" for v in votes)
        if abstained:
            detail+=f" Sin respuesta dentro del margen del servidor: {abstained}."
        if outcome:
            detail += f" Al contrastarlas con los datos del motor, el servidor propuso {outcome}."
        if status:
            detail += " " + status
        if "pretrade" in row.keys() and row["pretrade"]:
            context = " Esta revisión forma parte de la autorización previa a la orden."
        else:
            context = " Esta evaluación está en pruebas."
        return f"Análisis compartido · propuesta {row['seq']}", detail + context
    if kind=="opinions":
        return review_text(row)
    return describe(kind,row)


def display_market(market, receipt=None):
    venue, separator, symbol = market.partition(":")
    if not separator:
        return market
    receipt = receipt or {}
    asset, quote = receipt.get("asset"), receipt.get("quote_currency")
    if asset and quote and str(asset).upper() != market.upper():
        symbol = str(asset) if "/" in str(asset) else f"{asset}/{quote}"
    else:
        symbol = symbol.replace("_", "/")
        if "/" not in symbol:
            for suffix in ("USDT", "USDC", "CHF", "EUR", "USD"):
                if symbol.endswith(suffix) and len(symbol)>len(suffix):
                    symbol = symbol[:-len(suffix)]+"/"+suffix
                    break
    venue_name = {"mexc":"MEXC", "gate":"Gate", "kraken":"Kraken"}.get(venue,venue)
    return f"{symbol} en {venue_name}"


def plain_activity(kind, row, title, detail):
    if kind in ("wallet","market"):
        purchase = row["side"]=="buy"
        receipt = json.loads(row["receipt"]) if "receipt" in row.keys() and row["receipt"] else {}
        market = row["market_key"] if kind=="market" else row["asset"]
        subject = "Qunbit" if kind=="wallet" or row["origin"]=="automatic" else "Tu orden"
        name = display_market(market,receipt)
        if subject=="Tu orden":
            headline = ("Tu compra de " if purchase else "Tu venta de ")+name
        else:
            headline = ("Qunbit compró " if purchase else "Qunbit vendió ")+name
        fee=money(row["fee"])
        if purchase:
            summary=f"La compra costó {money(row['gross']+row['fee'])} de la cartera simulada, con la comisión de {fee} incluida."
        else:
            summary=f"En la cartera simulada entraron {money(row['gross']-row['fee'])} después de descontar {fee} de comisión."
        decision=(receipt.get("committee") or {}).get("qwen_final") or {}
        auth=decision.get("pretrade_consensus") or {}
        if auth.get("status")=="timely" and auth.get("hp_opinion")=="PASS":
            summary+=" El HP dio el visto bueno mientras el precio seguía vigente."
        return headline,summary
    if kind=="decisions":
        d=json.loads(row["body"]); a=d.get("action")
        side={"buy":"compra","sell":"venta"}.get(d.get("side"),"operación")
        market=display_market(d["market"])
        review=d.get("pretrade_consensus") or {}
        if a=="pending":
            return f"El HP está revisando una posible {side} de {market}", "Todavía está valorando si seguir adelante."
        if a=="wait":
            message = ("El precio dejó de estar vigente antes de cerrar la revisión." if review.get("status")=="expired"
                       else "La propuesta quedó en espera.")
            return f"Quedó en espera la {side} de {market}", message
        if a=="pass":
            return f"La propuesta de {side} de {market} pasó la revisión", "El motor todavía tiene que comprobar el precio antes de completar la operación."
    if kind=="opinions":
        return review_text(row)
    if kind=="consensus":
        hint={"PASS":"El HP recomendó seguir adelante.","WAIT":"El HP recomendó esperar."}.get(row["hp_opinion"])
        return "El equipo contrastó sus opiniones" if row["finished"] else "El equipo está revisando la propuesta", (
            hint or ("La revisión sigue en curso." if row["state"]=="running" else "La revisión terminó sin una conclusión a tiempo."))
    if kind in ("optimizer","codex"):
        headline="Revisión de la cartera simulada" if kind=="optimizer" else "Revisión de Codex"
        if row["finished"] is None: return headline,"Está en marcha."
        if row["n"] is None: return headline,"Terminó sin una valoración de la cartera."
        n=row["n"]; closed=row["closed"]
        summary=f"El informe recoge {n} "+("operación" if n==1 else "operaciones")
        if closed is not None:
            summary+=f" y {closed} "+("posición cerrada" if closed==1 else "posiciones cerradas")
        return headline,summary+"."+(" Hubo un problema durante la revisión." if row["failed"] else "")
    return title,detail


def activity(directory, body, audit_dir=None):
    from backend.native_activity98 import activity as native_activity
    current=native_activity(directory,body)
    if current is not None:return current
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
    outcome_sources={}
    started=None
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
            if "wallet" in kinds and "funding" in tables:
                genesis=db.execute("SELECT at FROM funding WHERE id='genesis'").fetchone()
                if genesis:
                    started=datetime.fromisoformat(genesis[0]).timestamp()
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
                if started is not None and kind in ("wallet","market","optimizer","codex","decisions","opinions","consensus"):
                    where+=(" AND " if where else "WHERE ")+f"{stamp}>=?"
                    params.append(started)
                financial_cols="""finished,json_extract(report,'$.financial.operations') AS n,
                    json_extract(report,'$.financial.closed_episodes') AS closed,
                    json_extract(report,'$.financial.fees_chf') AS fees"""
                cols={"optimizer":financial_cols+",error AS failed","codex":financial_cols+",json_extract(report,'$.error') AS failed","wallet":"asset,side,gross,fee","market":"market_key,side,gross,fee,origin,receipt"}.get(kind,"*")
                if kind in ("opinions","consensus") and "decision_history" in tables:
                    # Match the final receipt to the same request, exact proposal time and immutable sequence.
                    cols += f""", {table}.seq AS proposal_seq,
                        coalesce((SELECT f.body FROM decision_history AS h JOIN decision_history AS f
                            ON f.id=h.id AND f.at=h.at WHERE h.rowid={table}.seq
                            AND json_extract(f.body,'$.pretrade_consensus.seq')={table}.seq
                            ORDER BY f.rowid DESC LIMIT 1),
                            (SELECT h.body FROM decision_history AS h WHERE h.rowid={table}.seq)) AS proposal_body"""
                if kind == "consensus" and "decision_history" in tables:
                    cols += """,EXISTS(SELECT 1 FROM decision_history h WHERE h.rowid=peer_consensus.seq
                              AND json_type(h.body,'$.pretrade_required')='object') AS pretrade"""
                if kind=="wallet" and (directory/"qwen-final.sqlite3").is_file() and any(
                    col[1]=="cycle" for col in db.execute("PRAGMA table_info(fills)")
                ):
                    db.execute("ATTACH DATABASE ? AS reviews",((directory/"qwen-final.sqlite3").resolve().as_uri()+"?mode=ro",))
                    if db.execute("SELECT 1 FROM reviews.sqlite_master WHERE type='table' AND name='decisions'").fetchone():
                        cols += """,(SELECT json_object('committee',json_object('qwen_final',json(d.body)),
                            'campaign_limits',json_extract(d.body,'$.evidence.campaign_limits'))
                            FROM reviews.decisions d WHERE d.id='core/'||fills.asset||'/'||fills.cycle||'/'||fills.side
                            AND d.at=fills.at) AS receipt"""
                query=f"SELECT rowid AS seq,{stamp} AS moment,{cols} FROM {table} {where} ORDER BY {stamp} DESC,rowid DESC LIMIT ?"
                for row in db.execute(query,(*params,PAGE+1)):
                    title,detail=explain(kind,row)
                    headline,summary=plain_activity(kind,row,title,detail)
                    cursor=[row["moment"],kind,row["seq"]]
                    item=dict(id=f"{kind}-{row['seq']}",at=cursor[0],kind=kind,title=title,detail=detail,headline=headline,summary=summary)
                    facts=proposal_from(kind,row)
                    if kind in ("decisions","opinions") and (facts.get("action") in ("pass","pending") or (facts.get("action") == "wait" and facts.get("pretrade_consensus"))):
                        grant = facts.get("pretrade_consensus") or {}
                        key = grant.get("request_id") or (row["id"] if kind == "decisions" else None)
                        outcome_sources[item["id"]] = (key, facts, row["seq"])
                    proof=routing_evidence(facts)
                    if proof:
                        item["routing_evidence"]=proof
                        item["detail"]+=" "+scope_text(proof)
                        if kind=="decisions" and not proof["participants"] and proof["passed_controls"]:
                            item["summary"]=scope_text(proof)
                    if kind=="opinions":
                        seq=row["proposal_seq"] if "proposal_seq" in row.keys() else row["seq"]
                        item["proposal_seq"]=seq
                        item["review_policy"]=row["policy"] if "policy" in row.keys() else None
                        if facts.get("market"):
                            item["headline"]+=" · "+display_market(facts["market"])
                        if (facts.get("pretrade_consensus") or {}).get("status")=="expired":
                            item["summary"]+=" La vigencia terminó sin autorización."
                        if not proof:
                            item["detail"]+=" El registro no identifica modelos participantes."
                    items.append((cursor,item))
    items.sort(key=lambda pair:pair[0],reverse=True)
    page=dict(campaign_started=started,items=[r for _,r in items[:PAGE]],next=items[PAGE-1][0] if len(items)>PAGE else None)
    if before is None:
        trades = [r for _, r in items if r["kind"] in ("wallet", "market")][:5]
        page["latest_trades"] = trades
        page["latest_trade"] = next(iter(trades), None)
    return amend_page(directory,page,outcome_sources,time.time())
