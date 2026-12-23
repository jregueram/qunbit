"""Read-only account of paper scanning. Read in small batches, never hold the order ledger for analysis."""
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from statistics import median
from backend.station import read
from scripts.physical_effect import iso


def measure(root, epoch, first, last):
    events, names, discovered = Counter(), set(), Counter()
    bars, waits, elapsed, refreshed, follow, batches = set(), Counter(), [], 0, 0, Counter()
    repeated, empty, start, end, flat_repeats = 0, 0, None, None, 0
    for lower in range(first, last+1, 20):
        with closing(read(root,"paper_v2.sqlite3")) as db:
            page=db.execute("""SELECT started,finished,status,body FROM native_runtime_cycles
                WHERE epoch_sha=? AND id BETWEEN ? AND ? AND finished IS NOT NULL ORDER BY id""",
                (epoch,lower,min(lower+19,last))).fetchall()
        for t,u,status,raw in page:
            start=t if start is None else start
            end=u
            batches[status]+=1
            elapsed.append(u-t)
            results=json.loads(raw).get("results",[])
            empty+=int(not results)
            for row in results:
                m=row.get("market")
                if m:names.add(m)
                outcome=row.get("reason") or row.get("status") or "unknown"
                events[outcome]+=1
                if "discovery_ratio" in row:discovered[outcome]+=1
                if row.get("depth_source")=="kraken_public_ws_v2_snapshot":refreshed+=1
                if "readout_followup" in row:follow+=1
                if outcome=="native_stale" and m:waits[m.split(":",1)[0]]+=1
                bar=(row.get("forecast") or {}).get("source_at")
                if m and bar is not None:
                    if (m,bar) in bars:
                        repeated+=1
                        flat_repeats+=int(outcome=="allocation_unchanged")
                    bars.add((m,bar))
    return dict(inicio=iso(start) if start else None,fin=iso(end) if end else None,
                ciclos=len(elapsed),estados=dict(batches),sin_mercados=empty,
                mediana_segundos=round(median(elapsed),2) if elapsed else None,
                evaluaciones=sum(events.values()),mercados=len(names),
                resultados=dict(events.most_common()),caducados_por_plaza=dict(waits),
                pares_mercado_vela=len(bars),repeticiones_con_vela=repeated,
                repeticiones_sin_cambio=flat_repeats,seleccion_adicional=dict(discovered),
                libros_kraken_ws=refreshed,revisiones_por_recepcion=follow)


def overlap(root,epoch,readings):
    """Count only finished evaluations with an identified market and candle in the window."""
    output=[]
    for item in readings:
        market=item["market"]
        got,expiry=item["received"],item["expires"]
        with closing(read(root,"paper_v2.sqlite3")) as db:
            rows=db.execute("""SELECT id,started,finished,body FROM native_runtime_cycles
                WHERE epoch_sha=? AND finished BETWEEN ? AND ? ORDER BY id""",(epoch,got,expiry)).fetchall()
        found=[]
        for i,t,end,raw in rows:
            for x in json.loads(raw).get("results",[]):
                if x.get("market")==market:
                    found.append(dict(ciclo=i,empezo_despues=t>=got,
                        misma_vela=(x.get("forecast") or {}).get("source_at")==expiry-330,
                        resultado=x.get("reason") or x.get("status")))
        output.append(dict(mercado=market,hardware=item["hardware"],recibido=iso(got),caducidad=iso(expiry),
                           evaluaciones=found))
    return output


def timings(root,since,until):
    items=[]
    with closing(read(root,"belenos-live.sqlite3")) as db:
        for m,at,e,hw in db.execute("""SELECT instrument,received,expires,backend FROM provider_results
            WHERE received BETWEEN ? AND ? AND received<expires""",(since,until)):
            items.append(dict(market=m,received=at,expires=e,hardware=hw))
    with closing(read(root,"qpu-evidence.sqlite3")) as db:
        for specs,at,e,hw in db.execute("""SELECT specs,completed,expires,backend FROM jobs
            WHERE status='completed' AND completed BETWEEN ? AND ? AND completed<expires""",(since,until)):
            for m in json.loads(specs):
                items.append(dict(market=m,received=at,expires=e,hardware=hw))
    return sorted(items,key=lambda r:r["received"])


def activity(root, first, cut, last):
    from scripts.physical_effect import report
    current=report(root)
    epoch=current["etapa"]
    before=measure(root,epoch,first,cut)
    after=measure(root,epoch,cut+1,last)
    times=timings(root,datetime.fromisoformat(before["inicio"]).timestamp(),datetime.fromisoformat(before["fin"]).timestamp())
    return dict(modo="paper",fecha=current["observado"],etapa=epoch,ultimo_ciclo_antes=cut,
        ultimo_ciclo_incluido=last,antes=before,despues=after,cartera=current["actividad"],
        ventanas_previas=overlap(root,epoch,times),
        alcance="Intervalos de distinta duración y mercado. Vacíos incluyen calentamiento del catálogo. "
        "Las repeticiones incluyen comprobaciones de seguimiento y cambios de liquidez. "
        "La coincidencia de horarios no acredita intervención. Los libros WebSocket pueden incluir valoraciones de inventario.")
