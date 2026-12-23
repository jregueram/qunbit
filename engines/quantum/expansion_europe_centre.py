"""Deterministic, offline exchange packages; verify independently attested centre returns."""
import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from engines.quantum.expansion_europe import ROUTES, prepare
from engines.quantum.expansion_europe_digital import canonical_counts
from engines.quantum.expansion_europe_geometry import score_counts


def canonical(obj):
    return json.dumps(obj,ensure_ascii=True,allow_nan=False,sort_keys=True,separators=(",",":")).encode("ascii")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def centre_package(route,case=None):
    prepared=prepare(route,case)
    p=prepared["payload"]
    files={"experiment.json":canonical(prepared)}
    if "qasm" in p:
        files["weekly.qasm"]=p["qasm"].encode("ascii")
    here=Path(__file__).resolve().parent
    if route=="qmio-cesga":
        files["reserved-runner.py"]=(here/"expansion_europe_qmio.py").read_text(encoding="utf-8-sig").encode("utf-8")
        files["compile-qmio.sh"]=b"""#!/usr/bin/env bash
#SBATCH --partition=qpu
#SBATCH --mem=2G
#SBATCH --time=00:10:00
set -euo pipefail
module load qmio-run
python compile-centre.py
"""
        files["compile-centre.py"]=b'''"""Read the current CESGA calibration and compile; this step does not submit a QPU job."""
import json
from pathlib import Path
from qiskit import qasm2, qasm3, transpile
from qmiotools.integrations.qiskitqmio import QmioBackend
circuit=qasm2.loads(Path("weekly.qasm").read_text())
backend=QmioBackend()
compiled=transpile(circuit,backend,optimization_level=2,seed_transpiler=19)
Path("compiled.qasm").write_text(qasm3.dumps(compiled), encoding="utf-8")
print(json.dumps({"slurm_job":__import__("os").environ.get("SLURM_JOB_ID"),"depth":compiled.depth(),
                  "two_qubit":sum(len(op.qubits)==2 for op in compiled.data)}))
'''
    elif route=="ruby-pasqal":
        files["contract.txt"]=("On Irene/TGCC, load the granted Ruby specifications and calibrated traps. "
            "Use expansion_europe_ruby.ruby_sequence(payload,device,layout=layout,physical=True), then "
            "ruby_myqlm_job(sequence,shots). Only the entitled TGCC myQLM gateway can execute on Ruby.").encode()
    elif route=="qgreen-bsc":
        files["contract.txt"]=("QiliSDK analog.Schedule.linear. Validate actual QGreen active qubits, couplers, "
            "coefficient steps and ranges before mapping. The normalized offset is kept on the HP. "
            "Obtain anneal time, calibration and supported dispatch interface from BSC.").encode()
    if route!="qmio-cesga":
        from engines.quantum.expansion_europe_handoff import compiler_files
        files.update(compiler_files(route))
    manifest=dict(version=1,route=route,mode="offline-preparation",machine=ROUTES[route]["machine"],
                  files={name:sha(value) for name,value in files.items()})
    files["manifest.json"]=canonical(manifest)
    buf=io.BytesIO()
    with ZipFile(buf,"w") as z:
        for name in sorted(files):
            entry=ZipInfo(name,date_time=(1980,1,1,0,0,0))
            z.writestr(entry,files[name],compress_type=ZIP_DEFLATED)
    return buf.getvalue()


def verify_package(raw):
    with ZipFile(io.BytesIO(raw)) as z:
        names=z.namelist()
        if len(names)!=len(set(names)) or len(names)>10 or any("/" in s or "\\" in s for s in names):
            raise ValueError("Paquete de centro ambiguo")
        if any(v.file_size>500000 for v in z.infolist()) or "manifest.json" not in names:
            raise ValueError("Tamaño o manifiesto de paquete inválido")
        manifest=json.loads(z.read("manifest.json"))
        if manifest["version"]!=1 or manifest["mode"]!="offline-preparation" or set(names)!={*manifest["files"],"manifest.json"}:
            raise ValueError("El manifiesto no coincide con el paquete")
        for name,expected in manifest["files"].items():
            if sha(z.read(name))!=expected:
                raise ValueError("Huella de paquete no válida")
        exp=json.loads(z.read("experiment.json"))
        if (exp["route"]!=manifest["route"] or exp["hardware_executed"] is not False or
                ROUTES[exp["route"]]["machine"]!=manifest["machine"]):
            raise ValueError("Destino de paquete incompatible")
        return exp


def _time(value):
    return type(value) in (float,int) and math.isfinite(value)


def _patterns(patterns,order):
    """A majority of the three independently prepared basis sentinels must survive readout."""
    for i in range(3):
        raw=patterns.get(str(i),{})
        if type(raw) is not dict or any(type(v) is not int or v<=0 for v in raw.values()):
            raise ValueError("Recuentos inválidos en los estados patrón")
        n=sum(raw.values())
        hist=canonical_counts(raw,order,n)
        correct=hist.get(format(1<<i,'03b'),0)
        if n<32 or correct/n-1.96*math.sqrt(.25/n)<=.5:
            raise ValueError("La calibración de orden de bits no verifica los estados patrón")


def import_centre_receipt(prepared,record,*,ticket,verify):
    """verify(bytes,signature) is a caller-owned independent centre verifier, never an input flag."""
    body=record["body"]
    encoded=canonical(body)
    if not callable(verify) or verify(encoded,record.get("signature")) is not True:
        raise ValueError("Recibo de centro sin autenticación independiente")
    route=prepared["route"]
    for field in ("route","physical_id","allocation_id","reservation_id","remote_id","experiment_sha256"):
        if not isinstance(body.get(field),str) or not body[field] or body[field]!=ticket.get(field):
            raise ValueError("El recibo no corresponde a la reserva y máquina esperadas")
    if (route!=body["route"] or sha(canonical(prepared))!=body["experiment_sha256"] or body.get("mode")!="physical" or
            body.get("machine")!=ROUTES[route]["machine"]):
        raise ValueError("El recibo no acredita la máquina física de esta propuesta")
    if not all(_time(v) for v in [body.get("submitted"),body.get("completed"),ticket.get("received"),ticket.get("deadline")]):
        raise ValueError("Faltan marcas de tiempo de decisión y centro")
    if not body["submitted"]<=body["completed"]<=ticket["received"]:
        raise ValueError("Cronología de centro incoherente")
    requested=ticket["shots_requested"]; returned=body["shots_returned"]
    if type(requested) is not int or type(returned) is not int or not 0<returned<=requested:
        raise ValueError("Disparos solicitados o devueltos incoherentes")
    p=prepared["payload"]
    if p.get("shots",requested)!=requested or not isinstance(body.get("calibration_id"),str) or not body["calibration_id"]:
        raise ValueError("Calibración o presupuesto de muestras incompatible")
    cost=body.get("actual_additional_cost")
    if cost is not None and (not isinstance(cost,dict) or set(cost)!={"CHF","EUR","USD"} or
            any(not _time(v) or v<0 for v in cost.values())):
        raise ValueError("Coste real de centro no verificable")
    started=body.get("started")
    if started is not None and (not _time(started) or not body["submitted"]<=started<=body["completed"]):
        raise ValueError("Inicio físico fuera del intervalo firmado")
    counts=body["counts"]
    if route=="ruby-pasqal":
        if body.get("register_ids")!=p["register_ids"]:
            raise ValueError("El orden de átomos no coincide con el firmado")
        answer=score_counts(counts,p["register_ids"],p["edges"],expected_shots=returned)
    elif route=="qgreen-bsc":
        mapping=p.get("mapping")
        if not mapping or mapping["calibration_id"]!=body["calibration_id"] or mapping["logical_to_physical"]!=body.get("physical_order"):
            raise ValueError("Falta un mapeo QGreen calibrado para la lectura")
        energies={}
        if not isinstance(counts,dict) or not counts or any(type(n) is not int or n<=0 for n in counts.values()) or sum(counts.values())!=returned:
            raise ValueError("El histograma no conserva los disparos del centro")
        for bits,n in counts.items():
            if not isinstance(bits,str) or len(bits)!=p["variables"] or set(bits)-{"0","1"}:
                raise ValueError("Bits de recocido incompatibles")
            z=[1-2*int(c) for c in bits]
            energies[bits]=p["offset"]+p["scale"]*(sum(h*s for h,s in zip(p["h"],z))+
                             sum(j*z[a]*z[b] for a,b,j in p["J"]))
        answer=dict(energies=energies,counts=counts,minimum_energy=min(energies.values()))
    else:
        order=body["printed_logical_bits"]
        _patterns(body.get("basis_patterns",{}),order)
        if route=="qmio-cesga" and (not str(body.get("slurm_job_id","")).isdigit() or body.get("partition")!="qpu"):
            raise ValueError("Falta el trabajo Slurm de la partición física qpu")
        answer=dict(counts=canonical_counts(counts,order,returned))
    return dict(route=route,hardware_executed=True,physical_id=body["physical_id"],machine=body["machine"],
                remote_id=body["remote_id"],reservation_id=body["reservation_id"],allocation_id=body["allocation_id"],
                submitted=body["submitted"],completed=body["completed"],received=ticket["received"],
                timely=ticket["received"]<=ticket["deadline"],started=started,deadline=ticket["deadline"],
                actual_additional_cost=cost,zero_actual_cost_confirmed=cost is not None and all(v==0 for v in cost.values()),
                shots_requested=requested,shots_returned=returned,
                calibration_id=body["calibration_id"],raw_sha256=sha(encoded),measurement=answer)


def main():
    parser=argparse.ArgumentParser(description="Preparar un paquete de investigación para el centro")
    parser.add_argument("route",choices=sorted(ROUTES))
    parser.add_argument("output",type=Path)
    parser.add_argument("--case",type=Path)
    opts=parser.parse_args()
    data=centre_package(opts.route,json.loads(opts.case.read_text(encoding="utf-8")) if opts.case else None)
    verify_package(data)
    with opts.output.open("xb") as f:
        f.write(data)
    print(sha(data),opts.output)


if __name__=="__main__":
    main()
