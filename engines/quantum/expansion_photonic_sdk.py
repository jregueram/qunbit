"""Official SDK operations in isolated interpreters. No SDK imports on server startup."""
import csv
from io import StringIO
import json
import math
import os
from pathlib import Path
import sys

from .expansion_photonic_problems import score_weights


def ocean_model(prepared):
    import dimod
    p=prepared["payload"]
    return dimod.BinaryQuadraticModel(dict(enumerate(p["linear"])),{(i,j):v for i,j,v in p["quadratic"]},
                                      p["offset"],dimod.BINARY)


def ocean_mapping(model, sampler):
    from minorminer import find_embedding
    embedding=find_embedding(list(model.quadratic),sampler.edgelist,random_seed=17,tries=8)
    if set(embedding)!=set(model.variables) or any(not chain for chain in embedding.values()):
        raise ValueError("No hay embedding completo.")
    return {int(i):[int(v) for v in chain] for i,chain in embedding.items()}


def ocean_summary(samples, prepared):
    model=ocean_model(prepared)
    rows=[]; reads=0; feasible=0
    has_breaks="chain_break_fraction" in samples.record.dtype.names
    fields=["sample","num_occurrences"]+(["chain_break_fraction"] if has_breaks else [])
    for sample in samples.data(fields=fields):
        x={int(i):int(v) for i,v in sample.sample.items()}
        if set(x)!=set(range(8)) or any(v not in (0,1) for v in x.values()):
            raise ValueError("Lectura binaria inválida.")
        valid=sum(x.values())==3
        n=int(sample.num_occurrences)
        if n<1:raise ValueError("Número de lecturas inválido.")
        energy=float(model.energy(x))
        rows.append(dict(selected=[i for i in range(8) if x[i]],feasible=valid,count=n,
                         hp_energy=energy,regret=energy-prepared["reference"]["optimum"] if valid else None,
                         chain_break_fraction=float(sample.chain_break_fraction) if has_breaks else None))
        reads+=n
        if valid:feasible+=n
    return dict(reads=reads,feasible=feasible,samples=rows)


def ocean(operation, request):
    import dimod
    from dwave.embedding import embed_bqm, unembed_sampleset
    from dwave.system import DWaveSampler, LeapHybridSampler
    grant=request["binding"]; route=request["route"]; public=request["prepared"]; label=request["label"]
    model=ocean_model(public)
    config=dict(token=os.environ["DWAVE_API_TOKEN"],region=grant["region"],solver=grant["machine"],
                config_file=False,http_retry_total=0,http_retry_connect=0,http_retry_read=0)
    hybrid=route=="dwave-leap-hybrid"
    with (LeapHybridSampler(**config) if hybrid else DWaveSampler(**config)) as sampler:
        solver=sampler.solver
        if solver.id!=grant["machine"] or (not hybrid and (not solver.properties.get("category")=="qpu"
                        or "advantage2" not in solver.id.lower())):
            raise ValueError("El solver no pertenece a la familia física acordada.")
        if operation=="probe":
            minimum = (sampler.min_time_limit(model) if hybrid else
                       solver.estimate_qpu_access_time(num_qubits=sum(map(len,ocean_mapping(model,sampler).values())),
                                                       num_reads=public["payload"]["num_reads"])/1e6)
            return dict(physical_id=solver.id,minimum_units=float(minimum))
        if operation=="submit":
            if hybrid:
                ss=sampler.sample(model,time_limit=grant["units"],label=label)
                return {"id":ss.wait_id()}
            mapping=ocean_mapping(model,sampler)
            save_mapping(request,mapping)
            coded=embed_bqm(model,mapping,sampler.adjacency)
            future=solver.sample_bqm(coded,num_reads=public["payload"]["num_reads"],label=label)
            return {"id":future.wait_id()}
        future=sampler.client.retrieve_answer(request["id"])
        future.wait(timeout=2)
        if not future.done():return {"status":"pending"}
        if future.id!=request["id"] or future.solver.id!=solver.id:
            raise ValueError("Resultado Leap de otro solver.")
        ss=future.sampleset
        mapping=None
        if not hybrid:
            mapping={int(i):tuple(v) for i,v in load_mapping(request).items()}
            ss=unembed_sampleset(ss,mapping,model,chain_break_fraction=True)
        data=ocean_summary(ss,public)
        data.update(embedding=mapping,timing=future.timing,solver=solver.id)
        return receipt(request,"hybrid" if hybrid else "physical",data["reads"],data["feasible"],data)


def _state_file(req):
    from hashlib import sha256
    name=sha256(req["key"].encode()).hexdigest()+".json"
    path=Path(req["directory"])/"qpu-multiproveedor"/"expansion-mappings"
    path.mkdir(exist_ok=True,parents=True)
    return path/name


def save_mapping(req, data):
    # Mapping has to be durable before the first physical request can be made.
    path=_state_file(req)
    with path.open("x",encoding="utf8") as f:
        json.dump(data,f,sort_keys=True);f.flush();os.fsync(f.fileno())


def load_mapping(req):
    return json.loads(_state_file(req).read_bytes())


def qci(operation, request):
    from qci_client import QciClient
    client=QciClient(api_token=os.environ["QCI_TOKEN"],url="https://api.qci-prod.com")
    p=request["prepared"]; grant=request["binding"]
    if operation=="probe":
        available=client.get_allocations()["allocations"]["dirac"]
        if type(available) not in (int,float) or not math.isfinite(available) or available < grant["units"]:
            raise PermissionError("Saldo Dirac insuficiente o ilegible.")
        return {"physical_id":"dirac-3","remaining":available}
    if operation=="submit":
        file=client.upload_file(file={"file_name":request["label"],"file_config":p["payload"]["file_config"]})
        body=client.build_job_body(job_type="sample-hamiltonian",job_name=request["label"],job_tags=[request["label"]],
             job_params={"device_type":"dirac-3","relaxation_schedule":1,"sum_constraint":1},
             polynomial_file_id=file["file_id"])
        result=client.submit_job(job_body=body)
        return {"id":result["job_info"]["job_id"] if "job_info" in result else result["job_id"]}
    result=client.get_job_results(job_id=request["id"])
    if result["status"] in ("QUEUED","RUNNING","SUBMITTED"):return {"status":"pending"}
    if result["status"]!="COMPLETED":return {"status":"failed","reason":result["status"]}
    info=result["job_info"]; meta=info.get("job_submission",info)
    if (info.get("job_id")!=request["id"] or meta.get("job_name")!=request["label"]
            or meta.get("job_params",{}).get("device_type")!="dirac-3"):
        raise ValueError("No se pudo acreditar el nombre y destino del trabajo Dirac.")
    scores=[score_weights(p,s) for s in result["results"]["solutions"]]
    return receipt(request,"physical",len(scores),len(scores),{"weights":scores,"unit":"solutions"})


def felis_circuit(prepared):
    from qiskit import QuantumCircuit
    p=prepared["payload"]
    circuit=QuantumCircuit(1,1)
    circuit.initialize(p["prepare"],0)
    circuit.delay(p["delay_ns"],0,unit="ns")
    circuit.measure(0,0)
    return circuit


def felis(operation,request):
    from qiskit import transpile
    from qiskit_alice_bob_provider import AliceBobRemoteProvider
    from qiskit_alice_bob_provider.remote.api import jobs
    provider=AliceBobRemoteProvider(api_key=os.environ["FELIS_API_KEY"],retries=1)
    name=request["binding"]["machine"]
    if name not in {"QPU:1Q:BOSON_4"+x for x in "ABC"}:raise ValueError("Se requiere un chip Boson físico.")
    backend=provider.get_backend(name=name,verbose=False)
    if backend.num_qubits!=1:raise ValueError("El backend no expone un único cúbit.")
    if operation=="probe":return {"physical_id":backend.name}
    if operation=="submit":
        circuit=transpile(felis_circuit(request["prepared"]),backend=backend,optimization_level=0)
        return {"id":backend.run(circuit,shots=64).job_id()}
    info=jobs.get_job(provider.client,request["id"])
    if info.get("id")!=request["id"] or info.get("target")!=backend.name:
        raise ValueError("El recibo Felis no corresponde al chip.")
    text=jobs.download_output(provider.client,request["id"])
    if not text:
        events=info.get("events",[])
        status=events[-1].get("type","") if events else ""
        if "FAIL" in status or "CANCEL" in status:return {"status":"failed","reason":status}
        return {"status":"pending"}
    counts={row[0]:int(row[1]) for row in csv.reader(StringIO(text))}
    if not counts or any(k not in ("0","1") or n<0 for k,n in counts.items()) or sum(counts.values())>64:
        raise ValueError("Histograma Felis inválido.")
    return receipt(request,"physical",sum(counts.values()),sum(counts.values()),{"counts":counts})


def receipt(request,mode,returned,accepted,data):
    n=request["prepared"]["payload"].get("shots",request["prepared"]["payload"].get("num_reads"))
    # Special-purpose optimizers return solutions, without an asserted shot protocol.
    if request["route"]=="qci-dirac3" or mode=="hybrid":
        data["solution_count"]=returned
        n=returned=accepted=None
    return dict(status="completed",mode=mode,provider_id=request["id"],physical_id=request["binding"]["machine"],
                shots_requested=n,shots_returned=returned,shots_accepted=accepted,cost_chf=0,result=data)


def nexus(operation,request):
    import qnexus as qnx
    grant=request["binding"]; route=request["route"]; machine=grant["machine"]
    project=qnx.projects.get(id=grant["project"])
    if str(project.id)!=grant["project"]:raise ValueError("Proyecto Nexus incorrecto.")
    helios=route!="quantinuum-h2"
    if helios and machine not in ("Helios-1","Helios-1E"):raise ValueError("Máquina Nexus inesperada.")
    if not helios and machine not in ("H2-1","H2-2"):raise ValueError("Se requiere H2 físico.")
    mode="emulator" if route.endswith("-emulator") else "physical"
    if (mode=="emulator") != machine.endswith("E"):raise ValueError("Bolsa de emulación incorrecta.")
    if operation=="probe":
        devices=qnx.devices.get_all()
        names={getattr(device,"device_name",None) or getattr(device,"name",None) for device in devices}
        if machine not in names:
            raise PermissionError("La m?quina no aparece en el cat?logo del proyecto Nexus.")
        return {"physical_id":machine}
    if operation=="submit":
        if helios:
            from .expansion_photonic_guppy import bell_calibration
            compiled=qnx.hugr.upload(bell_calibration.compile(),name=request["label"],project=project)
            cost=qnx.hugr.cost(programs=[compiled],n_shots=[64],project=project)
            options={}
            if mode=="emulator":options["emulator_config"]=qnx.models.HeliosEmulatorConfig(
                            n_qubits=2,simulator=qnx.models.StatevectorSimulator())
            cfg=qnx.models.HeliosConfig(system_name=machine,**options)
        else:
            from pytket.qasm import circuit_from_qasm_str
            c=circuit_from_qasm_str(request["prepared"]["payload"]["qasm"])
            compiled=qnx.circuits.upload(circuit=c,name=request["label"],project=project)
            cfg=qnx.models.QuantinuumConfig(device_name=machine)
            cost=qnx.circuits.cost(compiled,64,cfg,project=project)
        if type(cost) not in (int,float) or not math.isfinite(cost) or not 0<=cost<=grant["units"]:
            raise PermissionError("La cotización Nexus supera los créditos gratuitos reservados.")
        ref=qnx.start_execute_job(programs=[compiled],n_shots=[64],backend_config=cfg,project=project,
                                  name=request["label"],max_cost=[float(grant["units"])])
        return {"id":str(ref.id)}
    ref=qnx.jobs.get(id=request["id"])
    if str(ref.id)!=request["id"] or ref.name!=request["label"] or str(ref.project.id)!=grant["project"]:
        raise ValueError("El resultado Nexus no corresponde a este expediente.")
    state=qnx.jobs.status(ref)
    status=str(getattr(state,"status",state)).upper()
    if "COMPLETED" not in status:
        if any(x in status for x in ("ERROR","CANCEL","FAILED")):return {"status":"failed","reason":status}
        return {"status":"pending"}
    result=qnx.jobs.results(ref)[0].download_result()
    if helios:
        raw=result.collated_counts()
        counts={str(k):int(v) for k,v in raw.items()}
    else:
        counts={"".join(map(str,k)):int(v) for k,v in result.get_counts().items()}
    accepted=sum(counts.values())
    if not 0<accepted<=64:raise ValueError("Distribución Nexus incompleta.")
    return receipt(request,mode,accepted,accepted,{"counts":counts,"charged_credits":qnx.jobs.cost(ref)})


def run(req):
    if req["route"].startswith("dwave-"): handler=ocean
    elif req["route"]=="qci-dirac3":handler=qci
    elif req["route"]=="alicebob-boson4":handler=felis
    else:handler=nexus
    return handler(req["operation"],req)


if __name__=="__main__":
    request=json.load(sys.stdin)
    print(json.dumps(run(request),allow_nan=False))
