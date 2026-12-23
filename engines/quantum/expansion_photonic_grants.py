"""Resume operator-issued, zero-overage grants. The absent grant path is read-only."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from .expansion_photonic_transport import ROOT, label


def _family(route):
    if route.startswith("dwave-"): return "ocean"
    if route.startswith("quantinuum-"): return "nexus"
    if route=="qci-dirac3": return "qci"
    if route=="alicebob-boson4": return "felis"
    raise ValueError("No existe canal SDK de centro concedido.")


def _digest(v):
    return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def _binding(route):
    from security.ibm_local import transform
    path=Path(os.environ["LOCALAPPDATA"])/"Qunbit"/("expansion-grant-"+route+".dpapi")
    if not path.is_file():return None
    return json.loads(transform(path.read_bytes(),decrypt=True))


def eligible(route, meta, prepared, b, now):
    if not b or not isinstance(b,dict):return False
    proof=b.get("official_receipt_sha256","")
    if len(proof)!=64 or any(c not in "0123456789abcdef" for c in proof):return False
    record=Path(os.environ["LOCALAPPDATA"])/"Qunbit/expansion-grant-receipts"/(proof+".bin")
    if not record.is_file() or hashlib.sha256(record.read_bytes()).hexdigest()!=proof:return False
    # This is a record of a real, independently reviewed provider grant. Local budget alerts or
    # a promotional balance with chargeable overages do not meet these requirements.
    flags=("no_paid_fallback","provider_enforces_zero_overage","rights_research","disclosure_permitted")
    if not all(b.get(k) is True for k in flags):return False
    if (b.get("route")!=route or b.get("pool")!=meta["pool"] or b.get("unit")!=meta["unit"]
            or not isinstance(b.get("allocation_id"),str) or not b["allocation_id"]
            or not isinstance(b.get("source"),str) or not b["source"].startswith("https://")
            or not isinstance(b.get("official_receipt_sha256"),str) or len(b["official_receipt_sha256"])!=64
            or _digest(prepared["payload"]) not in b.get("permitted_payloads",[])):
        return False
    keys=("verified_at","expires","remaining","units")
    if not all(type(b.get(k)) in (float,int) and math.isfinite(b[k]) for k in keys):return False
    if not (b["verified_at"]<=now<min(b["verified_at"]+900,b["expires"]) and 0<b["units"]<=b["remaining"]):
        return False
    expected_mode="hybrid" if route=="dwave-leap-hybrid" else "emulator" if route.endswith("-emulator") else "physical"
    if b.get("mode")!=expected_mode:return False
    family=_family(route)
    credential={"ocean":"DWAVE_API_TOKEN","qci":"QCI_TOKEN","felis":"FELIS_API_KEY"}.get(family)
    if credential:
        token=os.environ.get(credential)
        if not token or hashlib.sha256(token.encode()).hexdigest()!=b.get("credential_sha256"):return False
    if family=="nexus" and not b.get("project"):return False
    # Certain offerings can create a negative balance by design. An issued exception that
    # contractually forbids overage must have a separate reviewed receipt.
    if family in ("qci","felis") and not b.get("overage_protection_receipt"):return False
    return isinstance(b.get("machine"),str) and bool(b["machine"])


def sdk(req):
    family=_family(req["route"])
    binary=Path(os.environ["LOCALAPPDATA"])/"Qunbit/venvs"/("qpu77-"+family)/"Scripts/python.exe"
    if not binary.is_file():raise OSError("SDK opcional no instalado.")
    cp=subprocess.run([str(binary),"-B","-m","engines.quantum.expansion_photonic_sdk"],cwd=ROOT,
        input=json.dumps(req,allow_nan=False),capture_output=True,text=True,encoding="utf-8",
        errors="replace",timeout=90,check=False)
    if cp.returncode:raise RuntimeError("El SDK no pudo acreditar la operación.")
    return json.loads(cp.stdout)


def admission(route,meta,prepared,directory,now):
    blocked={"authorized":False,"reason":meta["blocker"]}
    try:
        b=_binding(route)
        if not eligible(route,meta,prepared,b,now):return blocked
        report=sdk(dict(route=route,operation="probe",binding=b,prepared=prepared,label="read-only"))
        if report.get("physical_id")!=b["machine"] or report.get("minimum_units",0)>b["units"]:return blocked
        remaining=min(report.get("remaining",b["remaining"]),b["remaining"])
        return dict(authorized=True,zero_cost_ceiling=True,disclosure_permitted=True,rights_research=True,
            expires=b["expires"],allocation_id=b["allocation_id"],pool=b["pool"],unit=b["unit"],
            units=b["units"],remaining=remaining,mode=b["mode"],physical_id=b["machine"])
    except (KeyError,OSError,ValueError,RuntimeError,subprocess.SubprocessError):
        return blocked


def _db(directory):
    file=Path(directory)/"qpu-multiproveedor"/"expansion-specialist-jobs.sqlite3"
    file.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(file,timeout=4)
    db.execute("CREATE TABLE IF NOT EXISTS exchanges(key TEXT PRIMARY KEY,route TEXT NOT NULL,prepared TEXT NOT NULL,"
               "binding TEXT NOT NULL,remote_id TEXT UNIQUE)")
    return db


def submit(route,meta,prepared,reservation):
    b=_binding(route); now=time.time()
    if not eligible(route,meta,prepared,b,now):raise PermissionError(meta["blocker"])
    for name in ("pool","unit","units","allocation_id","mode"):
        if reservation[name]!=b[name]:raise PermissionError("Cambió la asignación reservada.")
    if (reservation["physical_id"]!=b["machine"] or reservation["route"]!=route
            or now>=reservation["deadline"]):raise PermissionError("Reserva vencida o de otra máquina.")
    key=reservation["idempotency_key"]; directory=reservation["directory"]
    # Save only operational metadata needed to retrieve the same job.
    safe={k:b[k] for k in ("route","pool","unit","units","machine","project","region","mode") if k in b}
    with closing(_db(directory)) as db,db:
        db.execute("INSERT INTO exchanges VALUES(?,?,?,?,NULL)",(key,route,json.dumps(prepared),json.dumps(safe)))
    req=dict(route=route,prepared=prepared,binding=safe,operation="submit",key=key,directory=directory,label=label(key))
    remote=sdk(req).get("id")
    if not isinstance(remote,str) or not remote:raise ValueError("Respuesta remota incierta.")
    with closing(_db(directory)) as db,db:
        db.execute("UPDATE exchanges SET remote_id=? WHERE key=?",(remote,key))
    return remote


def _saved(route,res):
    path=Path(res["directory"])/"qpu-multiproveedor"/"expansion-specialist-jobs.sqlite3"
    if not path.is_file():return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        return db.execute("SELECT prepared,binding,remote_id FROM exchanges WHERE key=? AND route=?",
                          (res["idempotency_key"],route)).fetchone()


def reconcile(route,key,res):
    row=_saved(route,res)
    if res["idempotency_key"]!=key or not row:return None
    return row[2]


def retrieve(route,remote,res):
    row=_saved(route,res)
    if not row or not row[2] or row[2]!=remote:raise ValueError("No se reconoce el recibo.")
    return sdk(dict(route=route,id=remote,prepared=json.loads(row[0]),binding=json.loads(row[1]),
                    operation="retrieve",key=res["idempotency_key"],directory=res["directory"],
                    label=label(res["idempotency_key"])))
