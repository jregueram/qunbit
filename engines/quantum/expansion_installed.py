"""Expose the established workers and their independent hardware receipts in the federation."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from engines.quantum.expansion_europe_digital import prepare_digital

ROUTES={}
def route(slug,name,provider,gateway,machine,pool,unit,access,rights,activation,entry,src):
    ROUTES[slug]=dict(name=name,priority=0,provider=provider,gateway=gateway,machine=machine,pool=pool,
        unit=unit,access=access,rights=rights,blocker="Cada envío exige identidad y saldo gratuitos vigentes.",
        activation=activation,entrypoint=entry,source=src,uses_existing_worker=True)
route("ibm-open","IBM Open","IBM","IBM Quantum Platform","backend de la instancia Open","ibm-open-plan","seconds",
      "Instancia Open configurada","Estudio de mercado en sombra bajo la instancia del titular.",
      "El trabajador IBM consulta la cuota y protege la reserva de las órdenes paper.",
      "engines.quantum.ibm_provider.IBMOpen","https://quantum.cloud.ibm.com/docs/en/guides/plans-overview")
for name in ("garnet","emerald"):
    route("iqm-"+name,"IQM "+name.capitalize(),"IQM","Resonance",name,"iqm-starter","shots",
        "Starter configurado, máquina seleccionada por el titular","Uso del programa Starter según la cuenta dedicada.",
        "Elegir la máquina accesible en QUNBIT_IQM_BACKEND y confirmar el plan Starter sin saldo pagado.",
        "engines.quantum.iqm_free.IQMFree","https://www.meetiqm.com/products/iqm-resonance")
for vendor in ("Rigetti","IQM","IonQ","AQT"):
    route("openquantum-"+vendor.lower(),"Open Quantum · "+vendor,vendor,"Open Quantum","UUID resuelto por catálogo Spark",
        "openquantum-spark","credits","Cuenta Spark dedicada; selección dinámica","Public Compute publica circuito y resultados.",
        "Consultar clase física online y cotización Standard sin recargo; enlazar UUID a la máquina antes de atribuir uso.",
        "engines.quantum.open_quantum.OpenQuantum","https://www.openquantum.com/")
def prepare(route,case=None):
    if route not in ROUTES:raise KeyError(route)
    result=prepare_digital(route,case)
    result["checks"]["existing_entrypoint"]=ROUTES[route]["entrypoint"]
    return result

def admission(route,prepared,directory,now):
    return {"reason":"Despacho delegado al trabajador existente y a su diario de cuota."}

def current(directory):
    directory=Path(directory); rows={}
    from engines.quantum.market_pool import market_pool_status
    last=market_pool_status(directory).get("latest")
    if last:
        shots=sum(sum(x["counts"].values()) for x in last.get("comparisons",[]))
        rows["ibm-open"]=dict(remote_id=last["job_id"],physical_id=last["backend"],state=last["state"],
            received=last["received_at"],shots=shots,units=last["used_seconds"],unit="seconds",
            source="qpu-market-pool/market.sqlite3",cost_chf=0 if last["state"]=="completed" else None)
    try:status=json.loads((directory/"quantum-free-pool-status.json").read_bytes())
    except (OSError,ValueError):return rows
    for record in status.get("providers",[]):
        name=record.get("provider"); hardware=record.get("backend");job=record.get("job_id")
        if not job or not hardware:continue
        slug=("iqm-"+hardware if name=="IQM Resonance" and hardware in ("garnet","emerald") else
              "quandela-belenos" if name=="Quandela Cloud" and hardware=="qpu:belenos" else None)
        if not slug:continue
        ts=record.get("received_at")
        rows[slug]=dict(remote_id=job,physical_id=hardware,state=record.get("state"),
            received=datetime.fromisoformat(ts).timestamp() if ts else None,shots=record.get("shots"),
            source="quantum-free-pool-status.json",cost_chf=None)
    return rows
