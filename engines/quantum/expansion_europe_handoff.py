"""Write self-contained, centre-side compilation tools with no network side effects by default."""
import inspect
from engines.quantum.expansion_europe_digital import qibo_circuit, compile_bsc_snapshot, discover_backend, compile_target
from engines.quantum.expansion_europe_geometry import induced_graph
from engines.quantum.expansion_europe_ising import qili_schedule
from engines.quantum.expansion_europe_ruby import ruby_sequence, ruby_myqlm_job


def compiler_files(route):
    prolog='''"""Prepare/compile only. This program never submits a quantum job."""
import argparse,json,math,time
from itertools import combinations
from pathlib import Path
'''
    if route=="qgreen-bsc":
        functions=[qili_schedule]
        action='''
args=argparse.ArgumentParser()
args.add_argument("--duration",type=float,required=True)
args.add_argument("--dt",type=float,required=True)
opts=args.parse_args()
p=json.loads(Path("experiment.json").read_text())["payload"]
schedule=qili_schedule(p,total_time=opts.duration,dt=opts.dt)
print(json.dumps({"mode":"compiled","qubits":schedule.nqubits,"duration":schedule.T,"dt":schedule.dt}))
'''
    elif route=="ruby-pasqal":
        functions=[induced_graph,ruby_sequence,ruby_myqlm_job]
        action='''
args=argparse.ArgumentParser()
args.add_argument("--device-json",type=Path,required=True,help="Current device spec from the authenticated TGCC allocation")
args.add_argument("--layout",required=True,help="Calibrated layout identifier supplied by the centre")
opts=args.parse_args()
from pulser.devices import Device
device=Device.from_abstract_repr(opts.device_json.read_text())
layout=device.calibrated_register_layouts[opts.layout]
p=json.loads(Path("experiment.json").read_text())["payload"]
seq=ruby_sequence(p,device,layout=layout,physical=True)
Path("compiled-pulser.json").write_text(seq.to_abstract_repr())
job=ruby_myqlm_job(seq,p["shots"])
print(json.dumps({"mode":"compiled","device":device.name,"duration_ns":seq.get_duration(),"job_class":type(job).__name__}))
'''
    elif route in ("qblue-bsc","qred-bsc"):
        functions=[qibo_circuit,compile_bsc_snapshot]
        action='''
args=argparse.ArgumentParser()
args.add_argument("--calibration",type=Path,required=True,help="Dated subgraph, native basis and site calibration")
opts=args.parse_args();exp=json.loads(Path("experiment.json").read_text())
from qiskit import qasm2
initial=qibo_circuit(exp["payload"])
chip,metadata=compile_bsc_snapshot(exp,json.loads(opts.calibration.read_text()),time.time())
Path("compiled.qasm").write_text(qasm2.dumps(chip))
print(json.dumps(dict(mode="compiled",qibo_qubits=initial.nqubits,**metadata)))
'''
    else:
        functions=[discover_backend,compile_target]
        action='''
args=argparse.ArgumentParser()
args.add_argument("--grant-metadata",type=Path,required=True,help="Nonsecret centre-assigned identifiers")
opts=args.parse_args()
exp=json.loads(Path("experiment.json").read_text())
grant=json.loads(opts.grant_metadata.read_text())
if exp["route"]=="piast-aqt":
    # PSNC must supply its authenticated resource object. The family target validates IR only.
    from qiskit_aqt_provider import AQTProvider
    backend=AQTProvider().offline.ideal()
    target_mode="offline_AQT_family"
else:
    backend=discover_backend(exp["route"],grant)
    target_mode="allocated_target_compile"
compiled,stats=compile_target(exp["payload"],backend,iqm_star=exp["route"]=="vlq-iqm")
print(json.dumps(dict(mode=target_mode,**stats)))
'''
    return {"compile-centre.py":(prolog+"\n\n".join(inspect.getsource(f) for f in functions)+action).encode("utf-8")}
