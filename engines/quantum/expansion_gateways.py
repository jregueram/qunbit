"""Gateway entry points for the shared quantum planner. Preparation never sends a job."""
import json
import math
import re
import time
import sqlite3
from contextlib import closing
from pathlib import Path

from engines.quantum.expansion_gateways_catalog import ROUTES
from engines.quantum.expansion_gateways_programs import aquila, digital, pasqal, data_hash, ionq_gates, braket_gate_ir
from engines.quantum import expansion_gateways_transport as transport

# These translators accept the real frozen three-qubit specification; a route
# still needs explicit enablement, exact-program approval and a zero-cost grant.
for _slug,_row in ROUTES.items():
    if _slug in transport.SUBMIT_ROUTES and _row["family"] in ("digital","tuna"):
        _row.update(market_spec_sizes=[8],market_weekly_only=True)


def prepare(route, case=None):
    row=ROUTES[route]; family=row["family"]
    if family=="ahs":
        result=aquila(case)
    elif family=="neutral":
        result=pasqal(case,row["machine"])
    elif family=="application":
        baseline=digital(case)
        draft={"programme":row["name"],"source":row["source"],"applicant":None,
               "affiliation_and_swiss_eligibility":"Acreditar entidad y vínculo académico, o confirmar por escrito la elegibilidad individual.",
               "project":"Comparar distribuciones semanales de tres cúbits con un vector de estado y con controles de cartera paper.",
               "resources":"Piloto solicitado: 1 circuito de calibración y 1 circuito de estudio, 1024 disparos cada uno. Solicitar al centro su conversión en tiempo.",
               "budget":"Gasto máximo a cargo del solicitante: cero, también tasas y gastos auxiliares.",
               "publication":"Acordar confidencialidad, derechos de reutilización, menciones y publicación antes de entregar coeficientes.",
               "review_before_filing":["titular o representante","convocatoria y plazo actuales","elegibilidad suiza","coste máximo","derechos de los resultados"],
               "application_id":None,"submitted":False}
        result=dict(format="local-research-application/v1",payload={"draft":draft,"circuit":baseline["payload"]},
                    checks={"reference_validated":True,"external_application_submitted":False},
                    reference=baseline["reference"],hardware_executed=False)
    else:
        result=digital(case,"cqasm" if family=="tuna" else "qasm")
    if route in ("forte-azure","forte-quantumbasel"):
        program=result["payload"]["program"]
        result.update(format="ionq.circuit.v1/QIS",payload=ionq_gates(program))
    elif route=="forte-braket":
        result.update(format="braket.ir.openqasm.program.v1",payload=braket_gate_ir(result["payload"]["program"]))
    requested=(case or {}).get("shots",1024 if family not in ("ahs","neutral") else 100)
    if type(requested) is not int or not 1 <= requested <= 1000000:
        raise ValueError("Número de disparos inválido.")
    if family=="ahs" and requested>1000:
        raise ValueError("Aquila admite como máximo 1000 disparos por tarea en el perfil estándar.")
    if route=="quafu-sqc" and requested!=1024:
        raise ValueError("El trabajador SQCLab existente emplea 1024 disparos.")
    purpose=(case or {}).get("intended_use","paper_app")
    if purpose not in ("research_only","paper_app","commercial"):
        raise ValueError("Finalidad desconocida.")
    result["intended_use"]=purpose
    result["shots"]=requested
    result["route"]=route
    result["program_sha256"]=data_hash(result["payload"])
    return result


def discover(route, client=None):
    return transport.discover(route,client)


def _closed(row,reason):
    return dict(authorized=False,zero_cost_ceiling=False,disclosure_permitted=False,
                rights_research=False,expires=0,allocation_id=None,pool=row["pool"],
                unit=row["unit"],remaining=0,units=0,physical_id=None,mode="research",blocker=reason,reason=reason)


def admission(route, prepared, directory, now):
    row=ROUTES[route]
    if route not in transport.SUBMIT_ROUTES:
        return _closed(row,row["blocker"])
    if prepared.get("route")!=route or data_hash(prepared["payload"])!=prepared.get("program_sha256"):
        return _closed(row,"La ruta o la huella del programa ha cambiado.")
    # Only the operator-controlled evidence directory is authoritative. Public/API inputs
    # do not confer access. Grants are scoped to this route, target, account and exact job.
    root=(Path(directory)/"quantum-access").resolve()
    try:
        doc=json.loads((root/(route+".json")).read_bytes())
        def verified_document(field, checksum):
            import hashlib
            ref=doc[field]
            if not isinstance(ref,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,155}",ref):
                raise ValueError("Documento acreditativo inválido.")
            path=(root/ref).resolve()
            if path.parent!=root or hashlib.sha256(path.read_bytes()).hexdigest()!=doc[checksum]:
                raise ValueError("La huella del documento acreditativo no coincide.")
        verified_document("evidence_file","evidence_sha256")
        if (root/("revoke-"+data_hash(doc["allocation_id"])+".json")).exists():
            raise ValueError("El titular ha retirado la concesión.")
        quote=doc["quote"]
        if not all(doc.get(k) is True for k in ("authorized","disclosure_permitted","rights_research","physical_identity_confirmed","owner_confirmed")):
            raise ValueError("Faltan derechos o confirmación consciente del titular.")
        if doc.get("route")!=route or doc["pool"]!=row["pool"] or doc["unit"]!=row["unit"]:
            raise ValueError("La concesión pertenece a otra bolsa o ruta.")
        if quote["program_sha256"]!=prepared["program_sha256"] or quote["shots"]!=prepared["shots"]:
            raise ValueError("La cotización no cubre este circuito y número exacto de disparos.")
        if (type(quote.get("maximum_payable")) not in (int,float) or quote["maximum_payable"]!=0 or
                quote.get("currency") not in ("CHF","USD","EUR") or
                not all(quote.get(k) is True for k in ("covers_task","covers_shots","covers_auxiliaries","hard_cap_without_overage"))):
            raise ValueError("Falta techo cero vinculante para tarea, muestras y servicios auxiliares.")
        if quote.get("provider_debit_units")!=doc["units"] or (row["unit"]=="shots" and doc["units"]!=prepared["shots"]):
            raise ValueError("La reserva no cubre las unidades exactas del trabajo.")
        if doc.get("retain_measurements") is not True or type(doc.get("retention_until")) not in (int,float) or not math.isfinite(doc["retention_until"]) or doc["retention_until"]<=now:
            raise ValueError("Falta derecho vigente de conservación de los resultados.")
        if row["family"]=="tuna" and not (prepared["intended_use"]=="research_only" and doc.get("purpose")=="noncommercial_research"):
            if doc.get("written_commercial_permission") is not True:
                raise ValueError("Quantum Inspire exige permiso escrito para reutilización comercial.")
            verified_document("commercial_evidence_file","commercial_evidence_sha256")
        exp=min(doc["expires"],quote["expires"])
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (exp,now,doc["remaining"],doc["units"])) or exp<=now or not 0<doc["units"]<=doc["remaining"]:
            raise ValueError("Fin de vigencia o saldo insuficiente.")
        phys=doc["physical_id"]
        if not isinstance(phys,str) or not phys or any(w in phys.lower() for w in ("simulator","emulator",":sim:")):
            raise ValueError("Falta un identificador físico confirmado.")
        if row["physical_id"] and phys!=row["physical_id"]:
            raise ValueError("La identidad del chip no coincide con el destino.")
        if not all(isinstance(doc.get(k),str) and doc[k].strip() for k in ("account","allocation_id","provider_target")):
            raise ValueError("Faltan cuenta, destino o identificador de asignación.")
        if doc.get("capabilities_verified") is not True or quote.get("queue_window_verified") is not True:
            raise ValueError("Falta perfil físico vigente o ventana de ejecución.")
        if row["family"]=="tuna" and (doc.get("compiled_program_sha256")!=prepared["program_sha256"]
                or doc.get("quantization_error_accepted") is not True):
            raise ValueError("Compilar para el backend concreto y validar el error del circuito cuantizado.")
        order=doc.get("readout_order")
        if row["family"] not in ("ahs","neutral") and (not isinstance(order,list) or
                len(order)!=3 or any(type(v) is not int for v in order) or sorted(order)!=[0,1,2]):
            raise ValueError("Falta comprobación del orden de bits con estados patrón en esta concesión.")
        return dict(authorized=True,zero_cost_ceiling=True,disclosure_permitted=True,
                    rights_research=True,expires=exp,allocation_id=doc["allocation_id"],
                    pool=row["pool"],unit=row["unit"],remaining=doc["remaining"],units=doc["units"],
                    physical_id=phys,mode="physical",provider_target=doc["provider_target"],
                    account=doc["account"],readout_order=order,retention_until=doc["retention_until"],purpose=prepared["intended_use"],directory=str(Path(directory).resolve()),shots=prepared["shots"])
    except (OSError,KeyError,TypeError,ValueError) as exc:
        return _closed(row,str(exc) if isinstance(exc,ValueError) else row["blocker"])


def _journal(reservation):
    folder=Path(reservation["directory"])/"quantum-gateway-receipts"
    folder.mkdir(parents=True,exist_ok=True)
    return sqlite3.connect(folder/"transport.sqlite3",timeout=5)


def _prepare_recovery(route, prepared, auth, reservation):
    key=reservation["idempotency_key"]
    if not isinstance(key,str) or not re.fullmatch(r"[a-f0-9]{64}",key):
        raise ValueError("La reserva debe incluir la clave SHA-256 del planificador.")
    # Readout order, target and measurement interpretation must survive changed/expired grants.
    context={k:auth[k] for k in ("provider_target","account","shots","readout_order","retention_until","purpose")}
    context["reference"]=prepared["reference"];context["program_sha256"]=prepared["program_sha256"]
    with closing(_journal(reservation)) as db,db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,route TEXT NOT NULL,context TEXT NOT NULL,remote_id TEXT)")
        db.execute("INSERT INTO jobs(id,route,context) VALUES(?,?,?)",
                   (key,route,json.dumps(context,sort_keys=True,ensure_ascii=True,allow_nan=False)))


def _recovery(route,reservation):
    path=Path(reservation["directory"])/"quantum-gateway-receipts"/"transport.sqlite3"
    if not path.is_file():return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("select context,remote_id from jobs where id=? and route=?",
                       (reservation["idempotency_key"],route)).fetchone()
    return None if row is None else (dict(reservation,**json.loads(row[0])),row[1])


def submit(route,prepared,reservation):
    if not reservation.get("directory") or not reservation.get("idempotency_key"):
        raise ValueError("Reserva persistente sin directorio o clave de idempotencia.")
    auth=admission(route,prepared,reservation["directory"],time.time())
    if not auth["authorized"] or any(auth.get(k)!=reservation.get(k) for k in ("pool","allocation_id","physical_id","units")):
        raise ValueError("La reserva o los permisos ya no cubren este trabajo.")
    _prepare_recovery(route,prepared,auth,reservation)
    context,_=_recovery(route,reservation)
    remote=transport.submit(route,prepared,context)
    if not isinstance(remote,str) or not 0<len(remote)<=400 or not remote.isprintable():
        raise ValueError("El proveedor no ha acreditado el identificador de envío.")
    with closing(_journal(reservation)) as db,db:
        db.execute("UPDATE jobs SET remote_id=? WHERE id=? AND remote_id IS NULL",(remote,reservation["idempotency_key"]))
    return remote


def retrieve(route,remote_id,reservation):
    pair=_recovery(route,reservation)
    if not pair or (pair[1] is not None and pair[1]!=remote_id):
        raise ValueError("El ID no corresponde a la reserva registrada.")
    ctx,_=pair
    # A revoked or expired right to retain an output excludes its histogram entirely.
    root=Path(ctx["directory"])/"quantum-access"
    revoke=root/("revoke-"+data_hash(ctx["allocation_id"])+".json")
    if time.time()>=ctx["retention_until"] or revoke.exists():
        return {"status":"failed","provider_id":remote_id,"reason":"result_retention_revoked_or_expired"}
    raw=transport.retrieve(route,remote_id,ctx);status=raw.get("status","")
    if status in ("cancelled","canceled","error","failed","failure","aborted"):
        return {"status":"failed","provider_id":remote_id}
    if status!="completed":return {"status":"submitted"}
    if raw.get("remote_id")!=remote_id or raw.get("device")!=ctx["physical_id"]:
        raise ValueError("El recibo no acredita el dispositivo y el trabajo esperados.")
    nr=ctx["shots"]
    if route in transport.AHS:
        from engines.quantum.expansion_gateways_programs import aquila_measurements
        analysis=aquila_measurements({"measurements":raw["raw_measurements"]},{"reference":ctx["reference"]},nr)
        accepted=analysis["accepted"]
    elif "neutral_counts" in raw:
        analysis={"counts":raw["neutral_counts"],"feasibility":raw["feasibility"],"bit_order":"register_site_order"}
        accepted=sum(raw["neutral_counts"].values())
    elif "probabilities" in raw:
        analysis={"probabilities":raw["probabilities"],"representation":"provider_normalized_probabilities"}
        accepted=None
    else:
        analysis={"counts":raw["counts"],"bit_order":"c2c1c0"};accepted=sum(raw["counts"].values())
    analysis["permitted_use"]=ctx["purpose"]
    return dict(status="completed",provider_id=remote_id,physical_id=ctx["physical_id"],mode=ctx["mode"],
                result=analysis,shots_requested=nr,shots_returned=nr if accepted is not None else None,shots_accepted=accepted,
                provider_finished=raw.get("provider_finished"),cost_chf=None)


def reconcile(route,idempotency_key,reservation):
    if not idempotency_key or reservation.get("idempotency_key")!=idempotency_key:
        return None
    pair=_recovery(route,reservation)
    if not pair:return None
    ctx,saved=pair
    return saved or transport.find_existing(route,idempotency_key,ctx)
