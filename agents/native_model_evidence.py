"""Dated, native owner-paper evidence for nine analytical roles.

extract runs at the owner, exclusively on bounded read-only snapshots.
calculate needs only the Python standard library. Its packet has no account
IDs, market symbols, secrets, model prompts, wallet values or raw receipts.
"""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import zlib

VERSION = "native-evidence-1"
ROLES = (6,21,28,29,30,31,32,33,34)
CCY = ("USD","USDT")
SOURCES = {
    "btc":"BTC/USD · estudio V3 · liquidación observada a 15 minutos",
    "trend":"USD y USDT · horizontes nativos V95 · cierre a 15 minutos",
    "pairs":"USD y USDT · paired15-v1 · sondas de diez unidades como máximo",
    "ops":"Registro de especialistas · comprobación SQLite e inventario local",
}
CODES = {
    "absent":"Falta el diario de origen.",
    "busy":"No se pudo leer la instantánea en el plazo de consulta.",
    "invalid":"No se pudo verificar la evidencia del origen.",
    "missing":"Faltan observaciones maduras en la ventana.",
    "future":"La medición es posterior al corte.",
    "expired":"La última medición está caducada.",
}


def require(value):
    if not value:
        raise ValueError("invalid_evidence")


def stamp(value):
    if isinstance(value,str):
        date = datetime.fromisoformat(value)
        require(date.tzinfo is not None)
        value = date.timestamp()
    require(type(value) in (float,int) and math.isfinite(value) and value>0)
    return value


def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def ro(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.025)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _btc(root,now):
    from learning import netprob_study as v
    path = root/v.ROOT/v.FILE
    if not path.is_file():
        return dict(error="absent")
    with closing(ro(path)) as db:
        reg = db.execute("SELECT * FROM protocol WHERE id=1").fetchone()
        require(reg and reg["config"]==v.encode(v.PROTOCOL) and reg["registered"]<=now
                and reg["code_hash"]==sha256(Path(v.__file__).read_bytes()).hexdigest())
        # 32 scored forecasts plus the maximum 256 predecessors of each fit.
        rows = db.execute("""SELECT * FROM samples WHERE state='priced' AND observed<=?
            ORDER BY observed DESC LIMIT 288""",(now,)).fetchall()
    if not rows:
        return dict(error="missing")
    if now-rows[0]["observed"] > 7200:
        return dict(error="expired")
    checked = []
    for r in rows:
        require(reg["registered"]<=r["started"] and r["observed"]<=now)
        pred = v.verify(r)
        checked.append((r["outcome_hash"],pred["regime"],r["net_cents"]))
    scores=[]
    for i,r in enumerate(rows[:32]):
        packet,pred = v.sealed(r)
        previous = checked[i+1:i+257]
        if previous:
            require(rows[i+1]["observed"]<packet["received"])
        reproduced = v.scores(packet["compact"],previous)
        require(all(reproduced[k]==pred[k] for k in ("regime","history_sha256","mature_rows"))
                and all(pred["p"][k]==p for k,p in reproduced["p"].items()))
        p = reproduced["p"]
        scores.append([p["ensemble"],p["empirical"],p["online"],int(r["net_cents"]>0)])
    return dict(at=rows[0]["observed"],history_n=len(checked)-1 if len(checked)<257 else 256,
                scores=scores)


def _trend(root,now):
    path = root/"native-horizons-v95.sqlite3"
    if not path.is_file():
        return dict(error="absent")
    with closing(ro(path)) as db:
        # Explicit rowid bound. Never scan the whole horizon journal on a cycle.
        rows = db.execute("""SELECT * FROM (SELECT rowid AS seq,bar,horizon,frozen,target,predicted,
             receipt,realized,observed FROM forecasts ORDER BY rowid DESC LIMIT 3072)
             WHERE horizon=900 AND observed BETWEEN ? AND ? AND realized<>0
             ORDER BY observed DESC,seq DESC LIMIT 40""",(now-7200,now)).fetchall()
    if len(rows)<40:
        return dict(error="missing")
    hits=[]
    for r in rows:
        payload=json.loads(r["receipt"])
        require(payload["quote_currency"] in CCY and payload["authority"] is False
                and payload["kind"]=="mature_label_ridge_research_v95"
                and payload["observed_at"]==r["frozen"] and payload["training_through"]==r["bar"]
                and r["bar"]<=r["frozen"]<r["target"]==r["bar"]+900<=r["observed"]<=now
                and all(math.isfinite(r[k]) for k in ("predicted","realized")))
        hits.append(int(r["predicted"]*r["realized"]>0))
    return dict(at=rows[0]["observed"],recent=sum(hits[:20]),prior=sum(hits[20:]))


def _pairs(root,now):
    from learning import paired15 as p
    from scripts.entry_capture_study import SQL, validate_entry, validate_outcome
    path=root/p.FILE
    if not path.is_file():
        return dict(error="absent")
    # Freeze a one-step policy on a disjoint earlier cohort, including the
    # complete exit grace. No evaluation result can be used in the earlier fit.
    split=now-2400
    query=SQL.split(" ORDER BY ")[0]+" AND p.measured IS NOT NULL ORDER BY p.entered DESC LIMIT 48"
    with closing(ro(path)) as db:
        blocks=[db.execute(query,(end-2400,end-900-p.MAX_LAG)).fetchall()
                for end in (split,now)]
    pack={}
    for label,end,rows in zip(("train","test"),(split,now),blocks):
        states=defaultdict(lambda:[[0,0] for _ in range(3)])
        arms=defaultdict(lambda:[0,0,0,0,0,0,0])
        latest=0.
        for r in rows:
            entry,_=validate_entry(r,0)
            outcome,net=validate_outcome(r,entry,end)
            vals=outcome["pnl"]
            if not all(type(vals[i]) is int for i in (0,1,2,4,5)):
                continue
            require(entry["frozen_at"]<=r["due"]<=r["measured"]<=end)
            latest=max(latest,r["measured"])
            currency=entry["currency"]
            a=arms[currency]
            a[0]+=1
            for k,i in enumerate((0,1,2,4,5),start=1):
                a[k]+=vals[i]
            a[6]+=int(entry["votes"][4]!=entry["votes"][0])
            if entry.get("initial_guard") is True:
                # The bucket uses pre-entry inputs only, with no instrument identity.
                bucket = 2 if entry["momentum"]>entry["hurdle"] else 1 if entry["momentum"]>0 else 0
                state=states[currency][bucket]
                state[0]+=1
                state[1]+=round(net*1000000)
        pack[label]=dict(at=latest,arms=dict(arms),states=dict(states))
    if not pack["test"]["arms"]:
        return dict(error="missing")
    return dict(at=pack["test"]["at"],split=split,**pack)


def _ops(state,now):
    ops=state.get("_native_ops")
    if not ops:
        return dict(error="absent")
    when=stamp(ops["at"])
    if when>now:
        return dict(error="future")
    if now-when>120:
        return dict(error="expired")
    h=ops["health"]
    s=ops["storage"]
    require(h["bytes"]==s["bytes"] and all(type(v) is int and v>=0 for v in
            (h["free"],h["bytes"],s["reviews"],s["cycles"])))
    # Never forward SQLite diagnostics, filenames or identifiers to the node.
    return dict(at=when,ok=h["quick_check"]=="ok",free=h["free"],
                size=h["bytes"],rows=s["reviews"],cycles=s["cycles"])


def _safe(f,*args):
    try:
        return f(*args)
    except sqlite3.OperationalError:
        return dict(error="busy")
    except (OSError,sqlite3.Error,TypeError,KeyError,ValueError,IndexError,ArithmeticError,zlib.error):
        return dict(error="invalid")


def extract(root,state,now):
    """Read a bounded observation snapshot, omitting raw/private material."""
    now=stamp(now)
    native=state.get("native_portfolio") or {}
    if (native.get("reference",state.get("reference"))!="USD" or state.get("mode","paper")!="paper"
            or state.get("live_execution_enabled")):
        return {}
    cutoff=min(now,stamp(state["asof"])) if state.get("asof") else now
    root=Path(root)
    return dict(version=VERSION,now=now,cutoff=cutoff,btc=_safe(_btc,root,cutoff),
                trend=_safe(_trend,root,cutoff),pairs=_safe(_pairs,root,cutoff),ops=_safe(_ops,state,now))

def _q_policy(train,test):
    # A terminal contextual bandit. With no continuation value, the running
    # mean of observed rewards is Q(s, long). Q(s, cash) is zero by definition.
    results={}
    for ccy in CCY:
        old=train["states"].get(ccy)
        new=test["states"].get(ccy)
        if not old or not new:
            continue
        require(len(old)==len(new)==3)
        count=total=long=used=observed=always=0
        for (n,reward),(m,realized) in zip(old,new):
            require(all(type(x) is int for x in (n,reward,m,realized)) and 0<=n<=48 and 0<=m<=48)
            if n<4 or not m:
                continue
            count+=1
            observed+=n
            used+=m
            always+=realized
            if reward>0:
                long+=m
                total+=realized
        if observed>=12 and used>=8:
            results[ccy]=dict(states=count,trained=observed,evaluated=used,long=long,
                              net=total/1e6,always_long=always/1e6,vs_cash=total/1e6,
                              vs_always_long=(total-always)/1e6)
    return results


def _paired_roles(p,emit,missing):
    train,test=p["train"],p["test"]
    require(test["at"]==p["at"] and 0<=train["at"]<=p["split"]<test["at"])
    comparison={}
    for ccy,a in test["arms"].items():
        require(ccy in CCY and len(a)==7 and all(type(x) is int for x in a))
        n,classic,committee,ml,hybrid,cash,changed=a
        require(0<n<=48 and cash==0 and 0<=changed<=n)
        comparison[ccy]=dict(n=n,changed=changed,classic=classic/1e6,committee=committee/1e6,
            classic_ml=ml/1e6,hybrid=hybrid/1e6,cash=0,
            committee_vs_classic=(committee-classic)/1e6,
            ml_vs_classic=(ml-classic)/1e6,hybrid_vs_classic=(hybrid-classic)/1e6,
            hybrid_without_ml=(committee-hybrid)/1e6,
            hybrid_without_committee=(ml-hybrid)/1e6)
    n=sum(c["n"] for c in comparison.values())
    if n<8:
        missing([21,34],"Faltan ocho sondas con resultados coincidentes en las cinco ramas.")
    else:
        changed=sum(c["changed"] for c in comparison.values())
        beats=all(c["hybrid"]>max(c["cash"],c["classic"],c["classic_ml"],c["committee"])
                  for c in comparison.values())
        emit(21,f"En {n} sondas, separar comité y aprendizaje permite medir sus efectos. "
             f"La combinación cambió {changed} decisiones frente al clásico.",
             descendants=3,parent="classic",pairs=n,changed=changed,by_currency=comparison)
        emit(34,f"El híbrido {'superó' if beats else 'no superó'} a todas las referencias "
             f"en las {n} sondas valoradas en conjunto. Sin promoción.",
             beats_references=beats,promotion=False,pairs=n,by_currency=comparison)
    q=_q_policy(train,test)
    if not q:
        missing([33],"Faltan 12 resultados de entrenamiento y 8 de prueba en estados comparables por moneda.")
        return
    # Single-currency headline, never add USD and USDT. USDT is the fixed
    # reference when both denominations have enough observations.
    ccy="USDT" if "USDT" in q else "USD"
    r=q[ccy]
    require(train["at"]>0)
    emit(33,f"Simulación Q de un paso en {ccy}. El control de comprar siempre dio "
         f"{r['always_long']:+.4f} y la política {r['net']:+.4f} en {r['evaluated']} sondas.",
         states=r["states"],mean_long_advantage=r["always_long"]/r["evaluated"],
         unit=ccy,algorithm="one_step_tabular",training_end=iso(train["at"]),
         evaluation_after=iso(p["split"]),by_currency=q)


def _btc_roles(p,emit,missing):
    rows=p["scores"]
    n=len(rows)
    require(1<=n<=32 and all(len(r)==4 and type(r[3]) is int and r[3] in (0,1)
            and all(type(x) in (float,int) and 0<=x<=1 for x in r[:3]) for r in rows))
    ensemble,empirical,online=(sum((r[i]-r[3])**2 for r in rows)/n for i in range(3))
    positive=sum(r[3] for r in rows)
    sample=" Falta una de las dos clases." if positive in (0,n) else ""
    emit(6,f"BTC/USD a 15 minutos. De {n} sondas, {positive} tuvieron beneficio neto. "
         f"Brier de la combinación {ensemble:.5f} frente a {empirical:.5f} del control.{sample}",
         updates=n,evaluated=n,mean_brier=ensemble,empirical_brier=empirical,positive=positive,
         last_sealed_probability=rows[0][0],outcome="net_positive_usd_15m")
    emit(30,f"Brier sobre la misma muestra. Con el modelo incremental solo, {online:.5f}. "
         f"Con la combinación, {ensemble:.5f}.{sample}",
         mean_brier=ensemble,baseline_brier=.25,empirical_brier=empirical,online_brier=online,
         scored=n,positive=positive,better_than_online=ensemble<online)
    if n<2 or p["history_n"]<1:
        missing([32],"Aún no hay otra previsión madura que haya utilizado la primera etiqueta.")
    else:
        require(min(p["history_n"]+1,32)==n and p["history_n"]<=256)
        emit(32,f"El cálculo incremental usó {p['history_n']} etiquetas de resultado neto BTC/USD. "
             f"La última etiqueta usada fue {rows[1][3]}.",
             version=p["history_n"],last_label=rows[1][3],online_probability=rows[0][2],
             empirical_probability=rows[0][1],label_kind="net_positive_usd_15m")


def calculate(packet):
    """Deterministic, portable, aggregate-only analysis. No I/O and no clocks."""
    if not packet:
        return {}
    require(packet["version"]==VERSION and stamp(packet["cutoff"])<=stamp(packet["now"]))
    result={}
    for key,roles in (("btc",(6,30,32)),("pairs",(21,33,34)),("trend",(29,)),("ops",(28,31))):
        section=packet.get(key) or {}
        kind="diagnóstico" if key=="ops" else "simulacion"
        def missing(ids,reason):
            for role in ids:
                result[role]=dict(summary=reason,metrics={},status="sin datos",source=SOURCES[key],
                                  kind=kind,quality=reason,data_at=None,duration_ms=None)
        def emit(role,summary,**metrics):
            if key!="ops":
                metrics.update(shadow_only=True,authority=False)
            quality={"ops":"Medición local del registro.",
                     "btc":"Controles sellados y costes de entrada y salida comprobados.",
                     "trend":"Resultados no planos con hora de observación registrada. Sin atribución de beneficio.",
                     "pairs":"Ventanas vencidas y solapadas. Costes spot sin cambio de divisa ni energía."}[key]
            result[role]=dict(summary=summary,metrics=metrics,status="funcional",source=SOURCES[key],
                              kind=kind,quality=quality,data_at=iso(section["at"]),duration_ms=None)
        if "error" in section:
            missing(roles,CODES.get(section["error"],CODES["invalid"]))
            continue
        try:
            horizon={"btc":7200,"pairs":2400,"trend":7200,"ops":120}[key]
            limit=packet["now"] if key=="ops" else packet["cutoff"]
            age=limit-stamp(section["at"])
            if age<0 or age>horizon:
                missing(roles,CODES["future"] if age<0 else CODES["expired"])
            elif key=="btc":
                _btc_roles(section,emit,missing)
            elif key=="pairs":
                _paired_roles(section,emit,missing)
            elif key=="trend":
                old,latest=section["prior"],section["recent"]
                require(all(type(x) is int and 0<=x<=20 for x in (old,latest)))
                emit(29,f"Dirección a 15 minutos. Aciertos en los últimos 20 desenlaces no planos, "
                     f"{latest}. En los 20 previos, {old}.",recent_hit_rate=latest/20,
                     prior_hit_rate=old/20,review=latest<old,window=20)
            else:
                require(type(section["ok"]) is bool and all(type(section[k]) is int and section[k]>=0
                        for k in ("size","free","rows","cycles")))
                emit(28,"El registro SQLite superó la comprobación local." if section["ok"]
                     else "La comprobación local detectó un problema de integridad.",
                     quick_check="ok" if section["ok"] else "failed",database_bytes=section["size"],
                     disk_free_gib=round(section["free"]/1024**3,2))
                emit(31,f"El registro conserva {section['rows']} evaluaciones locales.",
                     review_rows=section["rows"],cycles=section["cycles"],source_bytes=section["size"])
        except (KeyError,TypeError,IndexError,ValueError,ArithmeticError,OSError):
            missing(roles,CODES["invalid"])
    return result


def opinions(root,state,now):
    return calculate(extract(root,state,now))


def inputs(root,state,now):
    from agents.evidence import Evidence
    return {i:Evidence(o["metrics"],o["kind"],o["source"],o["data_at"],o["quality"])
            for i,o in opinions(root,state,now).items() if o["status"]=="funcional"}

