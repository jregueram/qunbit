"""Read-only ZBook report for the autonomous paper campaign."""
import json
from datetime import datetime
from pathlib import Path
from contextlib import closing
from backend.station import read,snapshot
from backend.causal_receipt import certificate
from engines.quantum.provider_live import quality
from engines.quantum.physical import Physical


def iso(t):
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def report(root):
    status=snapshot(root)
    paper=status["paper"]
    since=paper["epoch_start"]
    result=dict(modo="paper",ciclo=paper["last_cycle"],observado=iso(status["at"]),
                etapa=paper["epoch_sha256"],decisiones=[],lecturas=[],
                filtros=status.get("entry_study"),primera_intervencion=certificate(root,since))
    result["actividad"]=dict(posiciones=paper["ledger"]["positions"],pausa=bool(paper["halted"]),
        ciclos=paper["cycles_sampled"],motivos=paper["observations"],
        ultimo_ciclo=iso(paper["finished"]) if paper.get("finished") else None,
        ultima_ejecucion=None)
    with closing(read(root,"paper_v2.sqlite3")) as db:
        # Do not mix a new fill with an older station snapshot.
        row=db.execute("SELECT receipt,digest FROM native_order_fills ORDER BY rowid DESC LIMIT 1").fetchone()
    if row:
        from paper_trading.native_epoch_execution import fingerprint
        receipt=json.loads(row[0])
        if (receipt.get("epoch_sha256")==paper["epoch_sha256"] and fingerprint(receipt)==row[1]
                and since<=receipt["at"]<=status["at"]):
            fill=receipt["fill"]
            result["actividad"]["ultima_ejecucion"]=dict(fecha=iso(receipt["at"]),mercado=fill["market"],
                lado=fill["side"],cantidad=fill["quantity"],moneda=fill["currency"],
                bruto=fill["gross"],comision=fill["fee"],recibo_sha256=row[1])
    with closing(read(root,"qwen-final.sqlite3")) as db:
        for key,raw in db.execute("select id,body from decisions where at>=? order by at",(since,)):
            d=json.loads(raw)
            auth=d.get("native_authorization") or {}
            if auth.get("intent",{}).get("epoch_sha256")!=paper["epoch_sha256"]:
                continue
            result["decisiones"].append(dict(fecha=iso(d["at"]),mercado=d["market"],
                lado=d["side"],cantidad=d["quantity"],decision=d["action"],
                referencias=len(d.get("physical") or []),
                comparacion=(d.get("pretrade_consensus") or {}).get("physical_comparison")))
    with closing(read(root,"belenos-live.sqlite3")) as db:
        for provider,backend,market,received,expires,spec,counts in db.execute("""
            select r.provider,r.backend,r.instrument,r.received,r.expires,o.spec,r.counts
            from provider_results r join opportunities o using(input_hash) where r.received>=?""",(since,)):
            check=quality(json.loads(spec),json.loads(counts),provider=provider)
            result["lecturas"].append(dict(proveedor=provider,hardware=backend,mercado=market,
                recibido=iso(received),en_plazo=received<expires,calidad=check["reason"]))
    with closing(read(root,"qpu-evidence.sqlite3")) as db:
        import sqlite3
        db.row_factory=sqlite3.Row
        for row in db.execute("select * from jobs where completed>=? and status='completed'",(since,)):
            view=Physical._view(row)
            result["lecturas"].append(dict(proveedor="IBM Quantum",hardware=row["backend"],
                recibido=iso(row["completed"]),en_plazo=row["completed"]<row["expires"],
                motivos={k:v["reason"] for k,v in view.get("market_outcomes",{}).items()},
                mercados_validos=list(view.get("valid_assets",{})),mercados=list(view.get("asset_spec_hashes",{}))))
    return result


if __name__=="__main__":
    print(json.dumps(report(Path("data/qunbit-v02")),ensure_ascii=False,indent=2))