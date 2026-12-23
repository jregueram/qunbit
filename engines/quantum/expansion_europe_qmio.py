"""Centre-side Qmio runner for a signed, already budgeted reservation; CLI never obtains rights."""
import argparse
import base64
import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path


def _bytes(obj):
    return json.dumps(obj,ensure_ascii=True,separators=(",",":"),sort_keys=True,allow_nan=False).encode("ascii")


def _save(path,obj):
    with tempfile.NamedTemporaryFile(mode="wb",dir=path.parent,delete=False) as f:
        tmp=Path(f.name)
        try:
            f.write(_bytes(obj));f.flush();os.fsync(f.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def run(prepared,ticket,*,verify,shared_directory,slurm_job_id,partition,compiled_qasm,now=None,service_factory=None):
    """The caller's verifier must use the independently pinned allocation issuer."""
    now=time.time() if now is None else now
    signed=ticket["body"]
    if not callable(verify) or verify(_bytes(signed),ticket.get("signature")) is not True:
        raise ValueError("La reserva de centro carece de firma válida")
    if (type(signed.get("expires")) not in (float,int) or not math.isfinite(signed["expires"]) or now>=signed["expires"]
            or not re.fullmatch(r"[a-f0-9]{32,64}",signed.get("reservation_id",""))
            or not signed.get("allocation_id") or not signed.get("physical_id")
            or signed.get("pool")!="cesga-qmio-award" or signed.get("unit")!="QPU hours"
            or not all(type(signed.get(k)) in (float,int) and math.isfinite(signed[k]) for k in ("units","remaining"))
            or not 0<signed["units"]<=signed["remaining"]
            or signed.get("mode")!="physical" or signed.get("route")!="qmio-cesga" or prepared.get("route")!="qmio-cesga"
            or not all(signed.get(key) is True for key in ("authorized","disclosure_permitted","rights_research","zero_cost_ceiling"))
            or signed.get("max_additional_cost")!={"CHF":0,"EUR":0,"USD":0}
            or any(type(v) not in (float,int) for v in signed["max_additional_cost"].values())
            or not isinstance(compiled_qasm,str) or not compiled_qasm.startswith("OPENQASM 3")
            or signed.get("compiled_sha256")!=hashlib.sha256(compiled_qasm.encode()).hexdigest()
            or not signed.get("calibration_id")
            or signed.get("experiment_sha256")!=hashlib.sha256(_bytes(prepared)).hexdigest()
            or type(signed.get("shots")) is not int or signed["shots"]!=prepared["payload"]["shots"]
            or partition!="qpu" or not str(slurm_job_id).isdigit()):
        raise ValueError("Reserva sin vigencia, cuota, derechos, máquina o partición física verificables")
    # A reservation lives on the allocation's durable shared volume, across all Slurm jobs/nodes.
    if not shared_directory.is_dir():
        raise ValueError("Falta el directorio compartido y persistente de reservas del centro")
    key=signed["reservation_id"]
    lock=shared_directory/(key+".claimed")
    result=shared_directory/(key+".json")
    manifest=dict(reservation_id=key,allocation_id=signed["allocation_id"],physical_id=signed["physical_id"],
                  route=signed["route"],pool=signed["pool"],unit=signed["unit"],reserved_units=signed["units"],
                  calibration_id=signed["calibration_id"],compiled_sha256=signed["compiled_sha256"],experiment_sha256=signed["experiment_sha256"],slurm_job_id=str(slurm_job_id))
    try:
        with lock.open("xb") as f:
            f.write(_bytes(manifest));f.flush();os.fsync(f.fileno())
    except FileExistsError:
        return recover(shared_directory,key)
    _save(result,dict(manifest,state="dispatch_uncertain",started=now))
    if service_factory is None:
        from qmio import QmioRuntimeService
        service_factory=QmioRuntimeService
    service=service_factory()
    with service.backend(name="qpu") as backend:
        raw=backend.run(circuit=compiled_qasm,shots=signed["shots"],optimization=0,res_format="binary_count")
    # Preserve centre-specific raw schema for the authenticated receipt process; no invented QPU job id.
    if not isinstance(raw,(list,dict)):
        raise ValueError("El formato del centro requiere el importador específico")
    body=dict(manifest,state="awaiting_independent_receipt",started=now,returned=time.time(),raw=raw)
    _save(result,body)
    return body


def recover(directory,key):
    if not isinstance(key,str) or not re.fullmatch("[a-f0-9]{32,64}",key):
        raise ValueError("Identificador de reserva no válido")
    result=directory/(key+".json")
    if result.exists():
        return json.loads(result.read_text(encoding="ascii"))
    lock=directory/(key+".claimed")
    if lock.exists():
        return dict(json.loads(lock.read_text(encoding="ascii")),state="dispatch_uncertain")
    return {"state":"unknown"}


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument("action",choices=["run","recover"]);cli.add_argument("file",type=Path)
    args=cli.parse_args()
    shared=Path(os.environ["QUNBIT_CENTRE_SHARED_RESERVATIONS"])
    if args.action=="recover":
        result=recover(shared,str(args.file))
    else:
        # The public key is supplied out-of-band by the centre operator; never read it from the envelope.
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        public=load_pem_public_key(Path(os.environ["QUNBIT_CENTRE_ISSUER_PUBKEY"]).read_bytes())
        if not isinstance(public,Ed25519PublicKey):
            raise ValueError("El centro requiere una clave Ed25519 preautorizada")
        def verify(data,signature):
            public.verify(base64.b64decode(signature,validate=True),data)
            return True
        ticket=json.loads(args.file.read_text(encoding="utf-8"))
        result=run(json.loads(Path("experiment.json").read_text()),ticket,verify=verify,shared_directory=shared,
                   compiled_qasm=Path("compiled.qasm").read_text(encoding="utf-8"),
                   slurm_job_id=os.environ.get("SLURM_JOB_ID",""),partition=os.environ.get("SLURM_JOB_PARTITION",""))
    print(json.dumps({k:v for k,v in result.items() if k!="raw"},ensure_ascii=True))


if __name__=="__main__":
    main()
