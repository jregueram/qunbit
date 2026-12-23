"""Read-only, campaign-scoped activity and factual answers for the owner.

A native epoch is an explicit accounting boundary. Never fall back to the
archived wallet or use conversational memory as evidence of executed orders.
"""
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
from datetime import datetime
from collections import Counter
import json,re,sqlite3,time,unicodedata
from backend.identity import Denied
from paper_trading.native_epoch_execution import NativeEpochExecutor
from paper_trading.native_cutover_preflight import fingerprint
from backend.proposal_activity import routing_evidence

PAGE=15
MODEL="Registro verificable · HP"
def connect(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=1)
def exists(db,name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None
def epoch(db):
    if not exists(db,"native_epoch"):return None
    row=db.execute("SELECT state FROM native_epoch WHERE id=1").fetchone()
    if not row or row[0]!="operational_paper":return None
    return NativeEpochExecutor.epoch(db)
def amount(x,c):
    return format(D(str(x)),".2f").replace(".",",")+" "+c
def local(at):
    return datetime.fromtimestamp(at).astimezone().strftime("%d/%m/%Y %H:%M:%S %z")
def normalize(x):
    return "".join(c for c in unicodedata.normalize("NFKD",x.lower()) if not unicodedata.combining(c))
def factual_question(question):
    q=normalize(question)
    return bool(re.search(r"\b(?:ultima|ultimo|ultimas|ultimos|cuantas|cuantos|cuando|hora|porque|por que|por que no|estado|saldo|patrimonio|posicion|posiciones|cartera|operaciones)\b",q)
       and re.search(r"\b(?:operacion(?:es)?|compr\w*|vend\w*|venta(?:s)?|cartera|saldo|patrimonio|posicion(?:es)?|trading|fill(?:s)?|motor)\b",q)
       and not re.search(r"\b(?:recomienda|deberia|pronostica|predice|estrategia|que compro|que vendo)\b",q))

def checked_fill(raw,digest,ep):
    r=json.loads(raw);f=r["fill"]
    if fingerprint(r)!=digest or r["epoch_sha256"]!=ep or f["currency"] not in ("USD","USDT","EUR") or f["side"] not in ("buy","sell"):
        raise ValueError("native_activity_receipt")
    return r

def decisions(directory,ep,*,request=None,limit=8):
    path=directory/"qwen-final.sqlite3"
    if not path.is_file():return []
    with closing(connect(path)) as db:
        table="decision_history" if exists(db,"decision_history") else "decisions"
        if not exists(db,table):return []
        where="""json_extract(body,'$.native_authorization.account_scope')='owner'
          AND json_extract(body,'$.native_authorization.intent.epoch_sha256')=?"""
        args=[ep]
        if request is not None:where+=" AND id=?";args.append(request)
        rows=db.execute(f"""SELECT rowid,id,at,body FROM {table} WHERE {where}
               ORDER BY rowid DESC LIMIT ?""",(*args,limit*3)).fetchall()
    result=[];seen=set()
    for seq,key,at,raw in rows:
        if key in seen:continue
        d=json.loads(raw);n=d["native_authorization"];f=n["intent"]["fill"]
        if fingerprint(n["intent"])!=n["intent_sha256"] or f["currency"] not in ("USD","USDT","EUR"):continue
        seen.add(key)
        result.append(dict(id=key,at=at,market=f["market"],side=f["side"],action=d.get("action"),
            reason=d.get("reason"),currency=f["currency"],intent_sha256=n["intent_sha256"],
            physical=d.get("physical") or [],quantum_review=(d.get("evidence") or {}).get("quantum_review"),
            proposal_routing=routing_evidence(d),
            protection=(d.get("evidence") or {}).get("position_protection")))
        if len(result)>=limit:break
    return result

def item(directory,ep,row):
    seq,digest,raw=row;r=checked_fill(raw,digest,ep);f=r["fill"];c=f["currency"]
    buy=f["side"]=="buy";market=f["base"]+"/"+c+" en "+{"gate":"Gate","kraken":"Kraken","mexc":"MEXC"}.get(f["venue"],f["venue"])
    actor="Qunbit" if r.get("origin","automatic")=="automatic" else "El titular"
    headline=actor+(" compró " if buy else " vendió ")+market
    gross=D(f["gross"]);fee=D(f["fee"]);net=gross+fee if buy else gross-fee
    summary=("La compra debitó " if buy else "La venta abonó ")+amount(net,c)+", con comisión de "+amount(fee,c)+"."
    detail=summary+" Cantidad: "+f["quantity"]+" "+f["base"]+". Operación paper conciliada; recibo "+r["request_id"]+"."
    out=dict(id="native-"+str(seq),at=r["at"],kind="native_fill",title=headline,headline=headline,
             detail=detail,summary=summary,market=f["market"],side=f["side"],currency=c,
             quantity=f["quantity"],gross=f["gross"],fee=f["fee"],request_id=r["request_id"],
             origin=r.get("origin","automatic"))
    recent=decisions(directory,ep,request=r["request_id"],limit=1)
    if recent and recent[0]["intent_sha256"]==r["intent_sha256"] and recent[0]["action"]=="pass":
        proof=recent[0].get("proposal_routing")
        if proof:out["routing_evidence"]=proof
        protection=recent[0].get("protection")
        if not buy and isinstance(protection,dict) and protection.get("kind")=="native_position_protection_v115":
            explanation={
                "confirmed_net_loss":"Dos valoraciones consecutivas de la posición mostraron una pérdida neta del 3 % o más.",
                "net_profit_retracement":"El beneficio neto alcanzó el 2 % de la posición y después retrocedió al menos a la mitad, aún en positivo."
            }.get(protection.get("trigger"))
            if explanation:
                out["summary"]+=" "+explanation
                out["detail"]+=" "+explanation
                out["exit_trigger"]=protection["trigger"]
    return out

def activity(directory,body):
    directory=Path(directory);p=directory/"paper_v2.sqlite3"
    if not p.is_file():return None
    with closing(connect(p)) as db:
        db.execute("BEGIN")
        active=epoch(db)
        if active is None:return None
        ep,plan=active
        before=body.get("before");args=[]
        where=""
        if before is not None:
            if not (isinstance(before,list) and len(before)==3 and type(before[0]) in (int,float)
                    and 0<=before[0]<=1e12 and before[1]=="native_fill" and type(before[2]) is int and before[2]>0):
                # Old pagination tokens must never leak the archived campaign.
                raise Denied(400,"Página de otra campaña. Actualiza la actividad.")
            where="WHERE (json_extract(receipt,'$.at'),rowid)<(?,?)";args=[before[0],before[2]]
        rows=db.execute("SELECT rowid,digest,receipt FROM native_order_fills "+where+
            " ORDER BY json_extract(receipt,'$.at') DESC,rowid DESC LIMIT ?",(*args,PAGE+1)).fetchall()
        latest=rows[:5] if before is None else []
    items=[item(directory,ep,r) for r in rows[:PAGE]]
    page=dict(campaign_started=plan["at"],campaign_epoch=ep,reference="USD/USDT",items=items,
              next=[items[-1]["at"],"native_fill",rows[PAGE-1][0]] if len(rows)>PAGE else None)
    if before is None:
        page["latest_trades"]=items[:5];page["latest_trade"]=items[0] if items else None
    return page

def snapshot(directory):
    directory=Path(directory);p=directory/"paper_v2.sqlite3"
    if not p.is_file():return None
    with closing(connect(p)) as db:
        db.execute("BEGIN")
        active=epoch(db)
        if active is None:return None
        ep,plan=active
        fills=[]
        for digest,raw in db.execute("SELECT digest,receipt FROM native_order_fills ORDER BY rowid DESC LIMIT 10"):
            r=checked_fill(raw,digest,ep);f=r["fill"]
            fills.append({**f,"at":r["at"],"request_id":r["request_id"],"origin":r.get("origin","automatic")})
        counts=dict(db.execute("SELECT json_extract(receipt,'$.fill.side'),count(*) FROM native_order_fills GROUP BY 1"))
        balances=[dict(venue=v,currency=c,amount=a) for v,c,a in db.execute("SELECT venue,currency,amount FROM native_cash ORDER BY venue,currency")]
        positions=[dict(venue=v,market=m,base=b,currency=c,quantity=str(D(u)/scale))
                   for v,m,b,c,u,scale in db.execute("SELECT * FROM native_positions WHERE units>0")]
        statuses=Counter();reasons=Counter();gate_reasons=Counter();empty_cycles=0
        latest=None
        if exists(db,"native_runtime_cycles"):
            rows=db.execute("SELECT finished,equity_usd,status,body FROM native_runtime_cycles WHERE epoch_sha=? AND finished IS NOT NULL ORDER BY id DESC LIMIT 100",(ep,)).fetchall()
            if rows:
                t,e,s,_=rows[0];latest=dict(at=t,equity_usd=e,status=s)
                for _,_,_,raw in rows:
                    results=json.loads(raw).get("results",[])
                    if not results: empty_cycles+=1
                    for x in results:
                        reason=(x.get("decision") or {}).get("reason") or x.get("reason")
                        if reason: gate_reasons[reason]+=1
                        statuses[x.get("status","unknown")]+=1
                        reasons.update((x.get("screen") or {}).get("lot_blockers",{}))
        halted=bool(db.execute("SELECT halted FROM native_control WHERE id=1").fetchone()[0])
    from learning.native_feedback94 import public_status
    return dict(reference="USD/USDT",scope="current_owner_paper_epoch",epoch=ep,campaign_started=plan["at"],
                latest=latest,counts=counts,latest_trade=fills[0] if fills else None,latest_fills=fills[:3],
                balances=balances,positions=positions,halted=halted,
                recent_gate_reasons=dict(gate_reasons),empty_cycles=empty_cycles,recent_screen_outcomes=dict(statuses),recent_size_reasons=dict(reasons),
                recent=decisions(directory,ep),learning=public_status(directory))

STATUS_LABELS={"native_hold":"mantener","native_forecast_wait":"predicción pendiente",
 "native_no_feasible_order":"tamaño/coste/señal no viable","native_forecast_cost_veto":"coste superior a la ventaja prevista",
 "native_market_unavailable":"mercado no disponible","native_residual_below_minimum":"resto inferior al mínimo",
 "native_authority_wait":"autorización en espera","native_rehearsal_fill":"operación paper ejecutada",
 "native_committee_veto":"veto del comité","native_loss_limit":"límite de pérdida"}
def factual_answer(question,s):
    if not s or not factual_question(question):return None
    c=s["counts"];n=c.get("buy",0)+c.get("sell",0)
    lines=[f"Campaña paper USD/USDT actual: {n} operaciones conciliadas ({c.get('buy',0)} compras y {c.get('sell',0)} ventas)."]
    f=s.get("latest_trade")
    if f:
        lines.append("Última operación: "+("compra" if f["side"]=="buy" else "venta")+" de "+f["base"]+"/"+f["currency"]+
             " en "+f["venue"]+", "+amount(f["gross"],f["currency"])+" brutos, "+local(f["at"])+".")
    else:lines.append("No hay compras ni ventas ejecutadas en esta campaña.")
    latest=s.get("latest")
    if latest and latest["equity_usd"] is not None:
        lines.append("Último patrimonio observado: "+amount(latest["equity_usd"],"USD")+", "+local(latest["at"])+".")
    else:lines.append("El patrimonio actual no dispone de una valoración completa.")
    if s["halted"]:lines.append("La parada de emergencia está activa.")
    if s["positions"]:
        lines.append("Posiciones abiertas: "+", ".join(p["quantity"]+" "+p["base"]+" ("+p["venue"]+")" for p in s["positions"])+".")
    top=sorted(s["recent_screen_outcomes"].items(),key=lambda x:-x[1])[:4]
    if top:lines.append("Últimos 100 ciclos terminados: "+", ".join(f"{n} {STATUS_LABELS.get(k,k)}" for k,n in top)+" evaluaciones. Los filtros siguen activos.")
    if s.get("empty_cycles"):
        lines.append(f"Ciclos sin evaluación de candidatos: {s['empty_cycles']}.")
    labels = {"wide_spread":"diferencia entre compra y venta superior al 1,5 %",
              "entry_thin_bid":"El mejor comprador no cubre el lote disponible para vender",
              "entry_stressed_cost":"La previsión no cubre el doble de los costes de ida y vuelta",
              "entry_noise_stop":"La volatilidad previa alcanza el margen hasta el límite de pérdida",
              "entry_guard_unverified":"Faltan datos verificables de costes, volatilidad o profundidad",
              "entry_exit_depth27":"El mejor precio de venta disponible no cubre el lote completo",
              "entry_loss_stress27":"Una caída típica de cinco minutos agotaría el margen hasta la protección del 3 %",
              "entry_loss_unverified":"No se pudo verificar la liquidación del lote en el escenario de caída",
              "entry_direction_not_confirmed":"la tendencia reciente no confirmó la entrada",
              "entry_venue_cash_below_minimum":"el efectivo de la plataforma no cubre el mínimo con comisión",
              "entry_model_size_below_minimum":"el tamaño recomendado queda por debajo del mínimo con comisión",
              "entry_forecast_below_net_cost":"la previsión no cubría los costes",
              "allocation_unchanged":"el modelo mantuvo la asignación",
              "order_size_limit":"importe superior al 15 % del patrimonio",
              "campaign_asset_limit":"coste acumulado del activo superior al 15 %",
              "asset_limit":"valor de mercado del activo superior al 25 %",
              "campaign_venue_limit":"coste acumulado en la plataforma superior al 35 %"}
    for reason, count in sorted(s.get("recent_gate_reasons", {}).items(), key=lambda item:-item[1]):
        if reason in labels:
            lines.append(f"{labels[reason].capitalize()}: {count} evaluaciones.")
    if s.get("recent_size_reasons"):
        lines.append("Restricciones de tamaño registradas: "+", ".join(f"{k}: {v}" for k,v in sorted(s["recent_size_reasons"].items(),key=lambda x:-x[1])[:3])+".")
    lines.append("Fuente: recibos y ciclos del libro operativo. No se incluyen las operaciones de la campaña archivada.")
    return " ".join(lines)
