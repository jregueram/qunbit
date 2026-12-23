"""One logical weekly QAOA circuit and centre-specific compilation. Imports are lazy."""
from cmath import exp
import hashlib
import math

from engines.quantum.ibm_provider import phase_angles, phase_masks
from engines.quantum.tournament import probabilities


def _canonical_ops(spec):
    ops=[["h",i] for i in range(3)]
    for (target,_,control),angle in zip(phase_masks(3),phase_angles(spec),strict=True):
        ops.append(["rz",target,float(angle)])
        if control is not None:
            ops.append(["cx",control,target])
    return ops+[["rx",i,2*spec["beta"]] for i in range(3)]


def _ideal(ops):
    state=[1+0j]+[0j]*7
    for gate,i,*args in ops:
        bit=1<<i
        if gate=="cx":
            target=1<<args[0]
            for k in range(8):
                if k&bit and not k&target:
                    state[k],state[k|target]=state[k|target],state[k]
            continue
        for k in range(8):
            if k&bit:
                continue
            a,b=state[k],state[k|bit]
            if gate=="h":
                state[k],state[k|bit]=(a+b)/math.sqrt(2),(a-b)/math.sqrt(2)
            elif gate=="rz":
                state[k],state[k|bit]=exp(-.5j*args[0])*a,exp(.5j*args[0])*b
            else:
                c,s=math.cos(args[0]/2),-1j*math.sin(args[0]/2)
                state[k],state[k|bit]=c*a+s*b,s*a+c*b
    return [abs(a)**2 for a in state]


def _qasm(ops):
    lines=["OPENQASM 2.0;",'include "qelib1.inc";',"qreg q[3];","creg c[3];"]
    for gate,i,*rest in ops:
        if gate=="cx":
            lines.append(f"cx q[{i}],q[{rest[0]}];")
        elif gate=="h":
            lines.append(f"h q[{i}];")
        else:
            lines.append(f"{gate}({rest[0]:.17g}) q[{i}];")
    return "\n".join(lines+[f"measure q[{i}] -> c[{i}];" for i in range(3)])+"\n"


def prepare_digital(route,case):
    case={} if case is None else case
    spec=case.get("spec",case)
    if not spec:
        spec=dict(energies=[.1,-.5,.3,.7,.11,.3,-.2,.6],beta=.3,gamma=.7)
    energy=spec["energies"]
    if len(energy)!=8 or any(type(v) not in (int,float) or not math.isfinite(v)
                              for v in [*energy,spec["beta"],spec["gamma"]]):
        raise ValueError("Se requieren ocho energías y dos ángulos finitos")
    ideal=probabilities(energy,3,spec["gamma"],spec["beta"])
    expected=spec.get("probabilities",ideal)
    if (len(expected)!=8 or any(type(v) not in (float,int) or not math.isfinite(v) for v in expected)
            or any(abs(a-b)>1e-10 for a,b in zip(ideal,expected))):
        raise ValueError("La referencia contradice el circuito semanal")
    ops=_canonical_ops(spec)
    output=_ideal(ops)
    residual=max(abs(a-b) for a,b in zip(output,expected))
    if residual>1e-10:
        raise ValueError("Se alteró la distribución semanal")
    qasm=_qasm(ops)
    default_shots=128
    shots=case.get("shots",default_shots)
    if type(shots) is not int or not 1<=shots<=(200 if route=="piast-aqt" else 4096):
        raise ValueError("Disparos fuera de los límites del ensayo")
    return dict(format="openqasm2-weekly-three-bit-v1",
                payload=dict(qasm=qasm,operations=ops,shots=shots,logical_width=3,
                             logical_measurements=[0,1,2],qasm_sha256=hashlib.sha256(qasm.encode("ascii")).hexdigest()),
                checks=dict(cpu_ideal_residual=residual,two_qubit_logical=sum(v[0]=="cx" for v in ops),
                            device_compilation_verified=False,physical_calibration_verified=False),
                reference=dict(probabilities=ideal,optimal_masks=[i for i,e in enumerate(energy) if e==min(energy)],
                               logical_bit_order="mask = c0 + 2*c1 + 4*c2"),
                hardware_executed=False)


def qibo_circuit(payload, *, measure=True):
    from qibo import Circuit, gates
    out=Circuit(3)
    for gate,i,*rest in payload["operations"]:
        if gate=="cx":
            out.add(gates.CNOT(i,rest[0]))
        elif gate=="h":
            out.add(gates.H(i))
        elif gate=="rz":
            out.add(gates.RZ(i,theta=rest[0]))
        elif gate=="rx":
            out.add(gates.RX(i,theta=rest[0]))
        else:
            raise ValueError("Puerta no admitida por el traductor Qibo")
    if measure:
        out.add(gates.M(0,1,2))
    return out


def canonical_counts(raw,printed_logical_bits,shots):
    if not isinstance(printed_logical_bits,(list,tuple)) or any(type(v) is not int for v in printed_logical_bits) or sorted(printed_logical_bits)!=[0,1,2] or type(shots) is not int or shots<=0 or not isinstance(raw,dict):
        raise ValueError("Faltan tres bits calibrados y el número de disparos")
    counts={}
    for bits,num in raw.items():
        if (not isinstance(bits,str) or len(bits)!=3 or set(bits)-{"0","1"} or
                type(num) is not int or num<=0):
            raise ValueError("Lectura física o de prueba no válida")
        mask=sum(int(b)<<i for b,i in zip(bits,printed_logical_bits))
        counts[format(mask,"03b")]=num
    if sum(counts.values())!=shots:
        raise ValueError("El histograma no conserva los disparos")
    return counts


def compile_target(payload,backend,*,iqm_star=False):
    from qiskit import qasm2,transpile
    q=qasm2.loads(payload["qasm"])
    compiled=(backend.transpile(q) if iqm_star else
              transpile(q,backend=backend,optimization_level=1,seed_transpiler=19))
    measured={}
    by_kind={}
    for instruction in compiled.data:
        gate=instruction.operation.name
        if gate=="measure":
            c=compiled.find_bit(instruction.clbits[0]).index
            if c in measured:
                raise ValueError("Medición clásica duplicada")
            measured[c]=compiled.find_bit(instruction.qubits[0]).index
        if len(instruction.qubits)==2:
            by_kind[gate]=by_kind.get(gate,0)+1
    if set(measured)!={0,1,2} or len(set(measured.values()))!=3:
        raise ValueError("La compilación no conserva las salidas lógicas")
    return compiled,dict(depth=compiled.depth(),two_qubit=sum(by_kind.values()),two_qubit_by_gate=by_kind,
                         coupling_layout=measured,moves=by_kind.get("move",0),swaps=by_kind.get("swap",0))


def compile_bsc_snapshot(prepared,calibration,now):
    """Compile only on the active BSC subgraph from the named, dated chip."""
    from qiskit import qasm2,transpile
    from qiskit.transpiler import CouplingMap
    machine={"qblue-bsc":"QBlue","qred-bsc":"QRed"}[prepared["route"]]
    if (calibration.get("machine")!=machine or not calibration.get("id") or
            not calibration["observed"]<=now<calibration["expires"]):
        raise ValueError("La calibración corresponde a otro chip o está caducada")
    active=calibration["active_qubits"]
    if (len(active)<3 or len(set(active))!=len(active) or
            any(type(v) is not int or v<0 for v in active)):
        raise ValueError("Faltan cúbits utilizables")
    indexed={v:i for i,v in enumerate(active)}
    physical_edges=calibration["couplers"]
    if not physical_edges or any(a not in indexed or b not in indexed or a==b for a,b in physical_edges):
        raise ValueError("Acoplador exterior al subgrafo de calibración")
    coupling=CouplingMap()
    for i in range(len(active)):
        coupling.add_physical_qubit(i)
    for a,b in physical_edges:
        coupling.add_edge(indexed[a],indexed[b])
    compiled=transpile(qasm2.loads(prepared["payload"]["qasm"]),basis_gates=calibration["basis_gates"],
                       coupling_map=coupling,optimization_level=1,seed_transpiler=19)
    measured={}; counts={}
    for item in compiled.data:
        name=item.operation.name
        if name=="measure":
            measured[str(compiled.find_bit(item.clbits[0]).index)]=active[compiled.find_bit(item.qubits[0]).index]
        elif len(item.qubits)==2:
            counts[name]=counts.get(name,0)+1
    if set(measured)!={"0","1","2"}:
        raise ValueError("El trazado del chip pierde bits lógicos")
    return compiled,dict(machine=machine,calibration_id=calibration["id"],readout_to_physical=measured,
                         depth=compiled.depth(),two_qubit=sum(counts.values()),two_qubit_by_gate=counts)


def discover_backend(route,grant,*,service=None):
    """Resolve only a specific entitled resource. This function never submits or picks least-busy."""
    if not isinstance(grant,dict) or not all(isinstance(grant.get(k),str) and grant[k]
                                            for k in ("resource","allocation_id","physical_id")):
        raise ValueError("Se requiere la identidad concreta del recurso concedido por el centro")
    resource=grant["resource"]
    if route=="basq-ibm":
        if resource!="ibm_basquecountry" or not grant.get("instance"):
            raise ValueError("Se requiere la instancia BasQ y el backend exacto")
        if service is None:
            from qiskit_ibm_runtime import QiskitRuntimeService
            service=QiskitRuntimeService(channel="ibm_quantum_platform",instance=grant["instance"])
        return service.backend(resource,instance=grant["instance"])
    if route=="qmio-cesga":
        if resource!="qpu":
            raise ValueError("Se requiere la partición física qpu")
        if service is None:
            from qmio import QmioRuntimeService
            service=QmioRuntimeService()
        return service.backend(name="qpu")
    if route=="vlq-iqm":
        if not grant.get("lexis_project"):
            raise ValueError("Se requiere un identificador de proyecto LEXIS")
        if service is None:
            from qheappe_client import QProvider
            service=QProvider(lexis_project=grant["lexis_project"])
        return service.get_backend(lexis_resource=resource)
    if route=="euro-q-exa":
        if service is None:
            import os
            from mqss.qiskit_adapter import MQSSQiskitAdapter
            service=MQSSQiskitAdapter(token=os.environ["MQSS_TOKEN"])
        return service.get_backend(resource)
    if route=="piast-aqt":
        if service is None:
            raise ValueError("El centro debe proporcionar la pasarela acreditada para PIAST-Q")
        return service.get_backend(resource)
    raise ValueError("Esta ruta necesita la plataforma calibrada suministrada por su centro")
