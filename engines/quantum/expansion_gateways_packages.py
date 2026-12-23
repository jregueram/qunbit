"""Offline packets for host centres and draft requests. No export contains labels or account credentials."""
import hashlib
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile, ZIP_DEFLATED

from engines.quantum.expansion_gateways_catalog import ROUTES
from engines.quantum.expansion_gateways_programs import canonical_counts,data_hash


def _bytes(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode("ascii")


def export_package(route,prepared,destination):
    row=ROUTES[route]
    if prepared["route"]!=route or prepared["program_sha256"]!=data_hash(prepared["payload"]):
        raise ValueError("La propuesta no corresponde a la ruta.")
    body=_bytes(prepared["payload"])
    manifest={"version":1,"route":route,"source":row["source"],"provider":row["provider"],
              "gateway":row["gateway"],"machine":row["machine"],"format":prepared["format"],
              "program_sha256":hashlib.sha256(body).hexdigest(),"shots":prepared["shots"],
              "scope":"Investigación paper; sólo preparación local.",
              "physical_execution":False,"transfer_consent_required":True,
              "return_contract":{"fields":["provider_id","physical_id","allocation","submitted","provider_finished","received",
                                           "program_sha256","shots_requested","shots_returned","cost","result"],
                                 "resource_identity":"ID de máquina y modo comprobados por el operador, con asignación propia."}}
    dest=Path(destination);dest.parent.mkdir(parents=True,exist_ok=True)
    with NamedTemporaryFile(dir=dest.parent,delete=False) as h:tmp=Path(h.name)
    try:
        with ZipFile(tmp,"w",compression=ZIP_DEFLATED) as out:
            out.writestr("program.json",body);out.writestr("manifest.json",_bytes(manifest))
        os.link(tmp,dest)
    finally:tmp.unlink(missing_ok=True)
    return manifest


def read_package(path):
    with ZipFile(path) as z:
        if sorted(z.namelist())!=["manifest.json","program.json"] or any(i.file_size>2_000_000 for i in z.infolist()):
            raise ValueError("Paquete inválido o tamaño excesivo.")
        manifest=json.loads(z.read("manifest.json"));raw=z.read("program.json")
        if manifest["route"] not in ROUTES or manifest.get("physical_execution") is not False or manifest["program_sha256"]!=hashlib.sha256(raw).hexdigest():
            raise ValueError("La huella o la identidad del paquete no coinciden.")
        return manifest,json.loads(raw)


def validate_centre_receipt(package,receipt,*,physical_id,allocation,known_at):
    m,_=read_package(package)
    if not all(isinstance(receipt.get(k),str) and receipt[k] for k in ("physical_id","provider_id","allocation","program_sha256")):
        raise ValueError("El centro no certificó la identidad y la asignación.")
    if (receipt["physical_id"]!=physical_id or receipt["allocation"]!=allocation or
            receipt["program_sha256"]!=m["program_sha256"] or receipt.get("mode")!="physical"):
        raise ValueError("Identidad, modo, concesión o programa de otro experimento.")
    t=[receipt.get(x) for x in ("submitted","provider_finished","received")]
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in [known_at,*t]) or not known_at<=t[0]<=t[1]<=t[2]:
        raise ValueError("Cronología no verificable.")
    n=receipt.get("shots_returned")
    if type(n) is not int or receipt.get("shots_requested")!=m["shots"] or not 0<n<=m["shots"]:
        raise ValueError("Muestras devueltas incompatibles.")
    if "counts" in receipt.get("result",{}) and m["format"] in ("OpenQASM 2.0","ionq.circuit.v1/QIS","cQASM 3.0"):
        canonical_counts(receipt["result"]["counts"],n,bit_order=receipt["result"].get("readout_order"))
    elif not isinstance(receipt.get("result"),dict) or not receipt["result"]:
        raise ValueError("Falta la medida del centro.")
    return {"receipt_sha256":data_hash(receipt),"provider_id":receipt["provider_id"],"mode":"physical",
            "status":"operator_receipt_imported","independent_confirmation_required":True}
