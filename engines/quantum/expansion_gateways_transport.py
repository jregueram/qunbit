"""Provider SDK integration. No provider is contacted by prepare() or by importing this module."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import math
from urllib.parse import urlsplit
import tempfile

from engines.quantum.expansion_gateways_catalog import ROUTES, AQUILA, FORTE
from engines.quantum.expansion_gateways_programs import canonical_counts, aquila_measurements

AHS={"aquila-braket","aquila-bloqade"}
TUNA={"tuna-5","tuna-9","tuna-17"}
CLASSIC={"quafu-classic-baihua","quafu-classic-scq-p5"}
FRESNEL={"fresnel-ovh","fresnel-pasqal","fresnel-scaleway","fresnel-azure"}
SUBMIT_ROUTES=AHS|TUNA|CLASSIC|FRESNEL|{"origin-wukong-180","oqc-toshiko","speqtrum","forte-braket","forte-qbraid","forte-azure","tii-qibo","aqt-arnica"}


def setting(name):
    value=os.environ.get(name)
    if not value:
        raise RuntimeError("Falta configuración autorizada para "+name)
    return value


def client_for(route):
    if route in AHS or route=="forte-braket":
        import boto3
        from botocore.config import Config
        return boto3.client("braket",region_name="us-east-1",config=Config(retries={"total_max_attempts":1}))
    if route=="origin-wukong-180":
        from pyqpanda3.qcloud import QCloudService
        return QCloudService(setting("QUNBIT_ORIGIN_API_KEY"))
    if route in TUNA:
        from quantuminspire.api import Api
        return Api()
    if route in CLASSIC:
        from quafu import Task, User
        return Task(user=User(api_token=setting("QUNBIT_QUAFU_CLASSIC_TOKEN")))
    if route=="quafu-sqc":
        from engines.quantum.quafu_sqc import QuafuSQC
        return QuafuSQC()
    if route=="tii-qibo":
        from qibo_client import Client
        endpoint=setting("QUNBIT_TII_QIBO_ENDPOINT")
        u=urlsplit(endpoint)
        if u.scheme!="https" or not u.hostname or not (u.hostname=="tii.ae" or u.hostname.endswith(".tii.ae")) or u.username or u.password or u.query:
            raise ValueError("Endpoint Qibo fuera del dominio de TII.")
        return Client(setting("QIBO_CLIENT_TOKEN"),url=endpoint)
    if route=="iqcc-qolab":
        from iqcc_cloud_client.computers import IQCC_Cloud
        return IQCC_Cloud(setting("QUNBIT_IQCC_BACKEND"),api_token=setting("QUNBIT_IQCC_TOKEN"))
    if route=="speqtrum":
        from qilisdk.speqtrum import SpeQtrum
        return SpeQtrum()
    if route in ("forte-qbraid","openquantum-qbraid"):
        from qbraid.runtime import QbraidProvider
        return QbraidProvider()
    if route=="fresnel-azure":
        from pulser_azure import AzureConnection
        return AzureConnection(resource_id=setting("AZURE_QUANTUM_WORKSPACE_RESOURCE_ID"))
    if route=="forte-azure":
        from azure.quantum import Workspace
        return Workspace(resource_id=setting("AZURE_QUANTUM_WORKSPACE_RESOURCE_ID"))
    if route=="aqt-arnica":
        from qiskit_aqt_provider import AQTProvider
        return AQTProvider().cloud()
    if route=="oqc-toshiko":
        from qcaas_client.client import OQCClient
        client=OQCClient(url="https://cloud.oqc.app",authentication_token=setting("OQC_TOKEN"))
        client.authenticate()
        return client
    if route=="fresnel-pasqal":
        from pulser_pasqal import PasqalCloud
        return PasqalCloud()
    if route=="fresnel-ovh":
        from pulser_pasqal import OVHConnection
        return OVHConnection()
    if route=="fresnel-scaleway":
        from pulser_scaleway import ScalewayProvider
        return ScalewayProvider()
    raise RuntimeError("Se necesita el cliente y la asignación proporcionados por el centro.")


def _public(row, keys):
    def field(key):
        val=row.get(key) if isinstance(row,dict) else getattr(row,key,None)
        if hasattr(val,"value"): val=val.value
        if hasattr(val,"tolist"):val=val.tolist()
        if val is None or isinstance(val,(bool,int,float,str,list,dict)):return val
        return str(val)
    return {k:field(k) for k in keys if field(k) is not None}


def discover(route, client=None):
    """Read-only account catalogue; return operational capabilities, never credentials or raw accounts."""
    if route not in ROUTES:
        raise KeyError(route)
    if route in CLASSIC and client is None:
        from engines.quantum.quafu_classic import catalog
        client=lambda:catalog(setting("QUNBIT_QUAFU_CLASSIC_TOKEN"))
    else:
        client=client if client is not None else client_for(route)
    if route in AHS or route=="forte-braket":
        row=client.get_device(deviceArn=AQUILA if route in AHS else FORTE)
        props=json.loads(row["deviceCapabilities"])
        return {"deviceArn":row["deviceArn"],"status":row["deviceStatus"],"type":row["deviceType"],
                "provider":row["providerName"],"service":props["service"],"paradigm":props["paradigm"]}
    if route=="origin-wukong-180":
        return [{"name":k,"available":v} for k,v in client.backends().items()]
    if route in TUNA:
        return [_public(x,("id","name","identifier","nqubits","is_hardware","enabled","topology","status","gateset","max_number_of_shots"))
                for x in client.get_backend_types() if x.name.casefold()==ROUTES[route]["name"].casefold()]
    if route in CLASSIC:
        from engines.quantum.quafu_classic import catalog
        payload=catalog(setting("QUNBIT_QUAFU_CLASSIC_TOKEN")) if not callable(client) else client()
        return [_public(x,("system_name","status","valid_gates","qubits","system_id")) for x in payload["data"]
                if x.get("system_name","").casefold()==ROUTES[route]["machine"].casefold()]
    if route=="quafu-sqc":return client.readiness()
    if route=="speqtrum":
        return [_public(x,("code","name","type","status","nqubits")) for x in client.list_devices()]
    if route in ("openquantum-qbraid","forte-qbraid"):
        return [_public(x,("id","name","provider_name","num_qubits","simulator")) for x in client.get_devices()
                if ("openquantum:" in str(x.id).lower() if route=="openquantum-qbraid" else "forte" in str(x.id).lower())]
    if route=="forte-azure":
        needle="ionq"
        return [_public(x,("name","provider_id","current_availability","average_queue_time")) for x in client.get_targets()
                if needle in str(x.name).lower()]
    if route in FRESNEL:
        return {name:_public(device,("name","dimensions","max_atom_num","min_atom_distance","max_radial_distance"))
                for name,device in client.fetch_available_devices().items() if "fresnel" in name.casefold()}
    if route=="oqc-toshiko":
        return [_public(x,("id","name","url","status","feature_set")) for x in client.get_qpus()
                if "toshiko" in str(x.get("name","") if isinstance(x,dict) else x.name).casefold()]
    if route=="aqt-arnica":
        return [dict(workspace=ws.id,**_public(resource,("id","name","type","resource_type")))
                for ws in client.fetch_workspaces() for resource in ws.list_backends()]
    if route=="iqcc-qolab":
        data=client.state.get_latest("summary")
        return {"backend":client.backend,"profile":_public(data.data if data else {},("name","nqubits","qubits","available","status"))}
    if route=="tii-qibo":
        client.check_client_server_qibo_versions()
        return {"protocol_compatible":True,"physical_target_requires_operator_confirmation":True}
    raise RuntimeError("La identidad y el perfil se importan desde documentación del centro.")


def _status(value):
    name=getattr(value,"name",getattr(value,"value",value))
    return str(name).split(".")[-1].upper()


def _qi_target(client,route,target,shots):
    device=client.get_backend_type(int(target))
    if (not device.is_hardware or not device.enabled or device.name.casefold()!=ROUTES[route]["name"].casefold()
            or device.nqubits!=int(route.split("-")[1]) or not 0<shots<=device.max_number_of_shots):
        raise ValueError("Backend Tuna o límite de disparos incompatibles.")
    return device


def compile_quantum_inspire(route, prepared, backend_id, client=None):
    """Compile on the *designated* Quantum Inspire backend; may disclose the circuit.
    Caller must obtain disclosure permission. This is separate from local preparation.
    """
    if route not in TUNA:raise ValueError("Se requiere backend Tuna.")
    api=client if client is not None else client_for(route)
    _qi_target(api,route,backend_id,prepared["shots"])
    with tempfile.TemporaryDirectory() as directory:
        path=Path(directory)/"proposal.cq";path.write_text(prepared["payload"]["program"],"utf-8")
        return api.compile_file(file_path=path,backend_type_id=int(backend_id))


def _selected_arn(reservation):
    if reservation["physical_id"]!=AQUILA:raise ValueError("ARN Aquila distinto del reservado.")
    return AQUILA


def submit(route,prepared,reservation,client=None):
    """One SDK create per admission. The durable caller owns recovery on ambiguous failures."""
    if route not in SUBMIT_ROUTES:raise ValueError("Ruta indirecta; usar el trabajador publicado o paquete del centro.")
    c=client if client is not None else client_for(route)
    shots=prepared["shots"]; target=reservation["provider_target"]
    if route in AHS or route=="forte-braket":
        arn=_selected_arn(reservation) if route in AHS else FORTE
        dev=discover(route,c)
        if dev["deviceArn"]!=arn or dev["status"]!="ONLINE" or dev["type"]!="QPU":
            raise ValueError("Aquila no está operativa en este destino.")
        limits=dev["service"]["shotsRange"]
        if not limits[0]<=shots<=limits[1]:raise ValueError("Disparos fuera de la capacidad vigente.")
        if target!=arn:raise ValueError("La pasarela apunta a otra máquina.")
        key=hashlib.sha256(reservation["idempotency_key"].encode("utf-8")).hexdigest()
        out=c.create_quantum_task(action=json.dumps(prepared["payload"],separators=(",",":")),clientToken=key,
            deviceArn=arn,outputS3Bucket=setting("QUNBIT_BRAKET_OUTPUT_BUCKET"),
            outputS3KeyPrefix="qunbit-research/"+key,shots=shots,tags={"qunbit-reservation":key})
        return out["quantumTaskArn"]
    if route in FRESNEL:
        from pulser.backend import QPUBackend
        from engines.quantum.expansion_gateways_programs import pulser_sequence
        available=c.fetch_available_devices()
        marker=target.casefold()
        if target not in available or "fresnel" not in marker or any(x in marker for x in ("can1","ksa","sa1","emu","sim")):
            raise ValueError("La conexión no expone el chip FRESNEL Francia reservado.")
        seq=pulser_sequence(prepared,available[target],physical=True)
        backend=QPUBackend(sequence=seq,connection=c)
        return str(backend.run(job_params=[{"runs":shots}],wait=False).batch_id)
    if route=="speqtrum":
        from engines.quantum.expansion_gateways_programs import qili_functional
        matches=[d for d in discover(route,c) if d.get("code")==target and
                 "digital" in str(d.get("type","")).lower() and "sim" not in str(d.get("type","")).lower()
                 and str(d.get("status","")).lower()=="online" and int(d.get("nqubits",0))>=3]
        if len(matches)!=1:raise ValueError("Hace falta un único chip digital SpeQtrum en línea.")
        functional,readout=qili_functional(prepared["payload"]["program"],shots)
        marker=hashlib.sha256(reservation["idempotency_key"].encode()).hexdigest()
        return str(c.submit(functional,device=target,readout=readout,job_name=marker).id)
    if route=="aqt-arnica":
        from qiskit import qasm2,transpile
        workspace,resource=target.split("/",1)
        ws=c.fetch_workspaces().get_by_id(workspace)
        if ws is None or not any(x.id==resource and "sim" not in str(x).casefold() for x in ws.list_backends()):
            raise ValueError("Recurso AQT físico ausente del workspace.")
        backend=ws.get_backend(resource)
        mapped=transpile(qasm2.loads(prepared["payload"]["program"]),backend,seed_transpiler=19)
        job=backend.run(mapped,shots=shots);job.persist()
        return str(job.job_id())
    if route=="forte-qbraid":
        match=[r for r in discover(route,c) if r.get("id")==target and r.get("simulator") is False]
        if not match:raise ValueError("Forte físico no acreditado por qBraid.")
        dev=c.get_device(target)
        if str(getattr(dev.status(),"name","")).upper()!="ONLINE":raise ValueError("Dispositivo qBraid no disponible.")
        return str(dev.run(prepared["payload"]["program"],shots=shots,
                           tags={"qunbit-reservation":hashlib.sha256(reservation["idempotency_key"].encode()).hexdigest()}).id)
    if route=="forte-azure":
        dev=c.get_targets(name=target)
        if "forte" not in dev.name.lower() or dev.provider_id.lower()!="ionq" or "sim" in dev.name.lower():
            raise ValueError("Se requiere un dispositivo físico IonQ Forte del workspace.")
        return str(dev.submit(circuit=prepared["payload"],shots=shots,name="qunbit-"+reservation["idempotency_key"]).id)
    if route=="tii-qibo":
        from qibo.models import Circuit
        if target.lower() in ("sim","local","numpy") or "simulat" in target.lower():
            raise ValueError("El proyecto TII debe acreditar una QPU física.")
        job=c.run_circuit(Circuit.from_qasm(prepared["payload"]["program"]),device=target,project=reservation["account"],nshots=shots)
        return str(job.pid)
    if route=="origin-wukong-180":
        from pyqpanda3.intermediate_compiler import convert_qasm_string_to_qprog
        if c.backends().get(target) is not True:raise ValueError("Backend Origin no disponible.")
        prog=convert_qasm_string_to_qprog(prepared["payload"]["program"])
        return str(c.backend(target).run([prog],shots).job_id())
    if route in TUNA:
        _qi_target(c,route,target,shots)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"proposal.cq";path.write_text(prepared["payload"]["program"],"utf-8")
            job=c.execute_algorithm(file_path=path,backend_type_id=int(target),num_shots=shots,
                                    store_raw_data=True,persist=False)
            return str(job.job_id)
    if route in CLASSIC:
        from quafu import QuantumCircuit
        if target!=ROUTES[route]["machine"]:raise ValueError("Chip clásico distinto del aprobado.")
        circuit=QuantumCircuit(3);circuit.from_openqasm(prepared["payload"]["program"])
        c.config(backend=target,shots=shots,compile=True)
        return str(c.send(circuit,wait=False).taskid)
    if route=="oqc-toshiko":
        from qcaas_client.client import QPUTask, CompilerConfig, QuantumResultsFormat
        if ":sim:" in target.lower() or not any(x.get("id")==target for x in discover(route,c)):
            raise ValueError("Se necesita Toshiko físico en el catálogo del titular.")
        conf=CompilerConfig(repeats=shots,results_format=QuantumResultsFormat().binary_count())
        task=QPUTask(program=prepared["payload"]["program"],config=conf)
        return str(c.schedule_tasks(task,qpu_id=target)[0].task_id)


def retrieve(route,remote_id,reservation,client=None):
    c=client if client is not None else client_for(route)
    shots=reservation["shots"]
    if route in AHS or route=="forte-braket":
        job=c.get_quantum_task(quantumTaskArn=remote_id)
        if job["quantumTaskArn"]!=remote_id or job["deviceArn"]!=(AQUILA if route in AHS else FORTE):
            raise ValueError("El recibo AWS identifica otra tarea o máquina.")
        if job["status"]!="COMPLETED":return {"status":job["status"].lower()}
        import boto3
        if job["outputS3Bucket"]!=setting("QUNBIT_BRAKET_OUTPUT_BUCKET"):raise ValueError("Bucket de resultados inesperado.")
        key=job["outputS3Directory"].rstrip("/")+"/results.json"
        stream=boto3.client("s3",region_name="us-east-1").get_object(Bucket=job["outputS3Bucket"],Key=key)["Body"]
        try:body=json.loads(stream.read(16*1024*1024+1))
        finally:stream.close()
        if body["taskMetadata"]["id"]!=remote_id or body["taskMetadata"]["deviceId"]!=job["deviceArn"]:
            raise ValueError("Resultado de otro experimento.")
        if route=="forte-braket":
            from collections import Counter
            rows=body["measurements"]
            counts=Counter("".join(map(str,bits)) for bits in rows)
            return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],
                    "counts":canonical_counts(dict(counts),shots,bit_order=reservation["readout_order"])}
        return {"status":"completed","remote_id":remote_id,"device":AQUILA,"raw_measurements":body["measurements"],
                "provider_finished":str(job.get("endedAt","")),"shots":shots}
    if route in FRESNEL:
        from pulser.backend import RemoteResults
        from engines.quantum.expansion_europe_geometry import score_counts
        batch=RemoteResults(remote_id,c)
        status=_status(batch.get_batch_status())
        if status not in ("DONE","COMPLETED"):return {"status":status.lower()}
        rows=list(batch.get_available_results().values())
        if len(rows)!=1:raise ValueError("Se esperaba una sola medición de lote.")
        measured=rows[0];labels=reservation["reference"]["labels"]
        if list(measured.atom_order)!=["q"+str(i) for i in range(len(labels))] or measured.meas_basis!="ground-rydberg":
            raise ValueError("Orden o base atómica del centro incompatibles.")
        counts=dict(measured.bitstring_counts)
        scoring=score_counts(counts,labels,reservation["reference"]["edges"],expected_shots=shots)
        return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],
                "neutral_counts":counts,"feasibility":scoring}
    if route=="speqtrum":
        j=c.get_job(int(remote_id));status=_status(j.status)
        if status!="COMPLETED":return {"status":status.lower()}
        counts=j.result.functional_result.sampling.samples
    elif route=="aqt-arnica":
        workspace,resource=reservation["provider_target"].split("/",1)
        j=c.fetch_workspaces().get_by_id(workspace).get_backend(resource).restore_job(remote_id)
        status=_status(j.status())
        if status!="DONE":return {"status":status.lower()}
        counts=j.result().get_counts()
    elif route=="tii-qibo":
        j=c.get_job(remote_id);status=_status(j.status())
        if status!="SUCCESS":return {"status":status.lower()}
        counts=j.result(verbose=False).frequencies()
    elif route=="forte-qbraid":
        from qbraid.runtime import QbraidJob
        j=QbraidJob(remote_id,device=c.get_device(reservation["provider_target"]))
        status=_status(j.status())
        if status!="COMPLETED":return {"status":status.lower()}
        counts=j.result().data.get_counts()
    elif route=="forte-azure":
        j=c.get_job(remote_id);j.refresh();status=_status(j.details.status)
        if status!="SUCCEEDED":return {"status":status.lower()}
        if j.details.target!=reservation["provider_target"]:raise ValueError("El resultado de Azure pertenece a otro destino.")
        raw=j.get_results()["histogram"];values={}
        for key,val in raw.items():
            ix=int(key)
            if not 0<=ix<8 or not isinstance(val,(int,float)) or not math.isfinite(val) or not 0<=val<=1:
                raise ValueError("Histograma IonQ inválido.")
            values[format(ix,"03b")]=val
        if not math.isclose(sum(values.values()),1,abs_tol=1e-5):raise ValueError("El histograma IonQ no suma uno.")
        return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],"probabilities":values}
    else:counts=None
    if counts is not None:
        return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],
                "counts":canonical_counts(dict(counts),shots,bit_order=reservation["readout_order"])}
    if route=="origin-wukong-180":
        from pyqpanda3.qcloud import QCloudJob
        j=QCloudJob(remote_id);status=_status(j.status())
        if status!="FINISHED":return {"status":status.lower()}
        result=j.result()
        return {"status":"completed","counts":canonical_counts(result.get_counts(),shots,bit_order=reservation["readout_order"]),
                "remote_id":remote_id,"device":reservation["physical_id"]}
    if route in TUNA:
        status=_status(c.get_job_status(job_id=int(remote_id),wait=False))
        if status not in ("COMPLETED","SUCCEEDED"):return {"status":status.lower()}
        rows=c.get_results(job_id=int(remote_id))
        if len(rows)!=1 or rows[0].job_id!=int(remote_id) or rows[0].shots_done!=shots:
            raise ValueError("Resultado incompleto de Quantum Inspire.")
        raw=rows[0].raw_data
        if not isinstance(raw,list):raise ValueError("Faltan los disparos crudos para verificar el histograma.")
        from collections import Counter
        return {"status":"completed","counts":canonical_counts(dict(Counter(raw)),shots,bit_order=reservation["readout_order"]),
                "remote_id":remote_id,"device":reservation["physical_id"]}
    if route in CLASSIC:
        result=c.retrieve(remote_id);status=_status(result.task_status)
        if status!="COMPLETED":return {"status":status.lower()}
        return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],
                "counts":canonical_counts(result.counts,shots,bit_order=reservation["readout_order"])}
    if route=="oqc-toshiko":
        target=reservation["provider_target"];status=_status(c.get_task_status(remote_id,qpu_id=target))
        if status!="COMPLETED":return {"status":status.lower()}
        result=c.get_task_results(remote_id,qpu_id=target).result
        if len(result)==1 and isinstance(next(iter(result.values())),dict):result=next(iter(result.values()))
        return {"status":"completed","remote_id":remote_id,"device":reservation["physical_id"],
                "counts":canonical_counts(result,shots,bit_order=reservation["readout_order"])}
    raise ValueError("Recuperación a través del paquete del centro o del trabajador existente.")


def find_existing(route,key,reservation,client=None):
    """Read-only reconciliation. A missing match is an unresolved submission, never a retry."""
    marker=hashlib.sha256(key.encode("utf-8")).hexdigest()
    if route=="speqtrum":
        c=client if client is not None else client_for(route)
        ids=[str(j.id) for j in c.list_jobs() if j.name==marker]
    elif route in AHS or route=="forte-braket":
        c=client if client is not None else client_for(route)
        args={"filters":[{"name":"deviceArn","operator":"EQUAL","values":[reservation["provider_target"]]}],"maxResults":100}
        ids=[]
        for _ in range(4):
            batch=c.search_quantum_tasks(**args)
            for job in batch["quantumTasks"]:
                arn=job["quantumTaskArn"]
                if c.list_tags_for_resource(resourceArn=arn).get("tags",{}).get("qunbit-reservation")==marker:
                    ids.append(arn)
            if not batch.get("nextToken"):break
            args["nextToken"]=batch["nextToken"]
    else:
        return None
    if len(ids)>1:
        raise ValueError("Hay dos identificadores para la misma reserva. Requiere conciliación.")
    return ids[0] if ids else None
