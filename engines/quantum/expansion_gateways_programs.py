"""Hardware-specific preparation; no accounts, network calls or paper-wallet state."""
import hashlib
import json
import math
from collections import Counter
from itertools import combinations



def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _spec(case):
    from engines.quantum.ibm_provider import build_circuit
    from qiskit.quantum_info import Statevector

    if case is None or (isinstance(case,dict) and set(case)<= {"intended_use","shots"}):
        spec = {"energies": [0.0, 0.3, -0.1, 0.5, -0.6, 0.7, -0.2, 0.8],
                "beta": math.pi / 8, "gamma": 0.6}
        state = build_circuit(spec).remove_final_measurements(inplace=False)
        return dict(spec, probabilities=Statevector.from_instruction(state).probabilities().tolist())
    if not isinstance(case, dict):
        raise ValueError("Se espera una propuesta con tres cúbits.")
    spec = case.get("spec", case.get("weekly", case.get("digital", case)))
    if not isinstance(spec, dict) or not all(k in spec for k in ("energies","probabilities","beta","gamma")):
        raise ValueError("Falta la propuesta semanal digital con sus ocho probabilidades.")
    return spec


def digital(case, target="qasm"):
    from engines.quantum.portable import weekly_qasm
    from qiskit import QuantumCircuit
    from qiskit.quantum_info import Statevector
    spec = _spec(case)
    encoded, circuit = weekly_qasm(spec)
    qasm = encoded.decode("ascii")
    reference = {"probabilities_c2c1c0": list(spec["probabilities"]), "logical_qubits": 3,
                 "source_qasm_sha256": sha(qasm), "classical_order": "c2c1c0"}
    checks = {"weekly_ideal_equivalence": True, "logical_depth": circuit.depth(),
              "logical_two_qubit_ops": int(circuit.count_ops().get("cx", 0))}
    if target != "cqasm":
        fmt = "OpenQASM 2.0"
        return {"format": fmt, "payload": {"program": qasm},
                "reference": reference, "checks": checks, "hardware_executed": False}
    bare = circuit.remove_final_measurements(inplace=False)
    native = bare
    rounded = QuantumCircuit(3)
    lines = ["version 3.0", "qubit[3] q", "bit[3] b"]
    for item in native.data:
        name = item.operation.name
        wires = [native.find_bit(q).index for q in item.qubits]
        if name == "cx":
            lines.append(f"CNOT q[{wires[0]}], q[{wires[1]}]")
            rounded.cx(*wires)
        elif name in ("u","u3"):
            theta,phi,lam=map(float,item.operation.params)
            # U3 = Rz(phi) Ry(theta) Rz(lambda) up to a global phase; apply rightmost first.
            for rotation,value in (("rz",lam),("ry",theta),("rz",phi)):
                angle=round(value/(math.pi/36))*(math.pi/36)
                if abs(angle)<1e-14:
                    continue
                lines.append(f"{rotation.capitalize()}({angle:.16f}) q[{wires[0]}]")
                getattr(rounded,rotation)(angle,wires[0])
        elif name=="barrier":
            continue
        else:
            raise ValueError("Puerta no admitida por Tuna.")
    lines.extend(f"b[{i}] = measure q[{i}]" for i in range(3))
    observed = Statevector.from_instruction(rounded).probabilities().tolist()
    tv = sum(abs(a-b) for a,b in zip(observed,spec["probabilities"],strict=True))/2
    checks.update(quantized_rotation_step_rad=math.pi/36, total_variation_after_quantization=tv,
                  compiler_target_pending=True, quantized_distribution=observed)
    return {"format":"cQASM 3.0","payload":{"program":"\n".join(lines)+"\n"},
            "checks":checks,"reference":reference,"hardware_executed":False}


def _field(times, values):
    return {"time_series":{"times":times,"values":values},"pattern":"uniform"}


def aquila(case):
    from engines.quantum.expansion_europe_geometry import graph_case
    graph = graph_case(case)
    points = graph["positions_um"]
    x = [float(p[0]) for p in points]
    y = [float(p[1]) for p in points]
    if not 2 <= len(points) <= 256 or not all(math.isfinite(v) for v in x+y):
        raise ValueError("Registro Aquila inválido.")
    if max(x)-min(x)>75 or max(y)-min(y)>76:
        raise ValueError("El registro excede el área Aquila de 75 × 76 micras.")
    sites_um = [[a-min(x), b-min(y)] for a,b in zip(x,y,strict=True)]
    if any(abs(v*100-round(v*100))>1e-6 for pair in sites_um for v in pair):
        raise ValueError("Coordenada fuera de la rejilla Aquila de 10 nm.")
    for a,b in combinations(sites_um,2):
        dy=abs(a[1]-b[1])
        if math.dist(a,b)<4-1e-9 or 1e-9<dy<4-1e-9:
            raise ValueError("Separación radial o entre filas inferior a 4 micras.")
    # A hardware blockade is a soft interaction. Tune Ω to the requested graph radius.
    c6=5.42e-24
    radius=float(graph["interaction_radius_um"])
    rabi=round((c6/(radius*1e-6)**6)/400)*400
    if not 400 <= rabi <= 15_800_000:
        raise ValueError("El radio del grafo exigiría una amplitud no admitida por Aquila.")
    actual_radius=(c6/rabi)**(1/6)*1e6
    edges={tuple(sorted(e)) for e in graph["edges"]}
    induced={(i,j) for i,j in combinations(range(len(points)),2) if math.dist(points[i],points[j])<=actual_radius}
    if edges!=induced:
        raise ValueError("La cuantización del pulso cambia las aristas de bloqueo.")
    duration=3e-6
    drive={"amplitude":_field([0,1e-6,2e-6,duration],[0,rabi,rabi,0]),
           "phase":_field([0,duration],[0,0]),
           "detuning":_field([0,duration],[-32_000_000,32_000_000])}
    ir={"braketSchemaHeader":{"name":"braket.ir.ahs.program","version":"1"},
        "setup":{"ahs_register":{"sites":[[round(v*1e-6,12) for v in row] for row in sites_um],"filling":[1]*len(points)}},
        "hamiltonian":{"drivingFields":[drive],"localDetuning":[]}}
    return {"format":"braket.ir.ahs.program.v1","payload":ir,
            "checks":{"si_units":True,"duration_seconds":duration,"implemented_radius_um":actual_radius,
                      "graph_edges_induced":True,"amplitude_rad_per_second":rabi,"device_properties_required":True},
            "reference":{"labels":graph["labels"],"edges":graph["edges"],"maximum_independent_set":graph["exact"],
                         "interaction_model":"soft Rydberg blockade; measured feasibility is checked on original graph"},
            "hardware_executed":False}


def aquila_measurements(result, prepared, expected_shots):
    from engines.quantum.expansion_europe_geometry import score_counts
    raw=result["measurements"]; ref=prepared["reference"]; n=len(ref["labels"])
    if len(raw)!=expected_shots:
        raise ValueError("El número de registros recibidos difiere del solicitado.")
    counts=Counter()
    rejected=0
    for shot in raw:
        status=shot.get("shotMetadata",{}).get("shotStatus")
        bits=shot.get("shotResult",{})
        pre=bits.get("preSequence"); post=bits.get("postSequence")
        if status!="Success" or pre!=[1]*n or not isinstance(post,list) or len(post)!=n or any(type(x) is not int or x not in (0,1) for x in post):
            rejected+=1
            continue
        counts["".join(str(1-x) for x in post)]+=1
    if not counts:
        return {"counts":{},"accepted":0,"discarded":rejected,"requested":expected_shots}
    score=score_counts(dict(counts),ref["labels"],ref["edges"],expected_shots=sum(counts.values()))
    return {"counts":dict(counts),"accepted":sum(counts.values()),"discarded":rejected,"requested":expected_shots,"score":score}


def pasqal(case, chip):
    from engines.quantum.expansion_europe_geometry import graph_case
    graph=graph_case(case)
    # A neutral-atom register and sequence recipe are portable across Pulser environments.
    # The live device's actual channel, calibrated interaction and layout are checked later.
    return {"format":"pulser-register-and-pulse-recipe/v1",
            "payload":{"device":chip,"register_um":graph["positions_um"],
                       "rydberg_channel":"rydberg_global","rabi_radius_um":graph["interaction_radius_um"],
                       "duration_ns":3000,"detuning_end_rad_us":12.0},
            "checks":{"geometric_edges_exact":True,"device_calibration_required":True},
            "reference":{"labels":graph["labels"],"edges":graph["edges"],"maximum_independent_set":graph["exact"]},
            "hardware_executed":False}


def pulser_sequence(prepared, device, *, physical=False):
    from pulser import Register, Sequence, Pulse
    from pulser.waveforms import CompositeWaveform, RampWaveform, ConstantWaveform
    body=prepared["payload"]; ref=prepared["reference"]; pts=body["register_um"]
    # Anonymous site indices are the only logical identifiers shared with the operator.
    register=Register.from_coordinates(pts,center=True,prefix="q")
    if physical and device.requires_layout:
        mapped=register.with_automatic_layout(device)
        if list(mapped.qubit_ids)!=list(register.qubit_ids) or any(math.dist(mapped.qubits[i],register.qubits[i])>1e-6 for i in register.qubit_ids):
            raise ValueError("El mapeo al layout físico altera el grafo solicitado.")
        register=mapped
    channel=body["rydberg_channel"]
    if channel not in device.channels:
        raise ValueError("Falta el canal Rydberg global exigido.")
    duration=body["duration_ns"]; limit=body["detuning_end_rad_us"]
    omega=device.interaction_coeff/body["rabi_radius_um"]**6
    seq=Sequence(register,device);seq.declare_channel("drive",channel)
    rise=duration//3
    amp=CompositeWaveform(RampWaveform(rise,0,omega),ConstantWaveform(duration-2*rise,omega),
                          RampWaveform(rise,omega,0))
    det=RampWaveform(duration,-limit,limit)
    seq.add(Pulse(amp,det,0),"drive");seq.measure("ground-rydberg")
    if len(register.qubit_ids)!=len(ref["labels"]):
        raise ValueError("Orden o tamaño del registro incompatibles.")
    return seq


def data_hash(record):
    return sha(json.dumps(record,sort_keys=True,ensure_ascii=True,separators=(",",":"),allow_nan=False))


def canonical_counts(counts, shots, *, bit_order):
    """Require raw integer counts and explicit cabling back to logical c0,c1,c2."""
    if type(shots) is not int or shots<1 or not isinstance(counts,dict) or not counts:
        raise ValueError("Faltan recuentos enteros y número de disparos.")
    if not isinstance(bit_order,(list,tuple)) or sorted(bit_order)!=[0,1,2]:
        raise ValueError("Se requiere una permutación de las tres lecturas.")
    accepted=Counter()
    for label,number in counts.items():
        if not isinstance(label,str) or len(label)!=3 or set(label)-{"0","1"} or type(number) is not int or number<0:
            raise ValueError("Recuento bruto no válido.")
        canonical=["0"]*3
        for bit,wire in zip(label,bit_order,strict=True):
            canonical[2-wire]=bit
        accepted["".join(canonical)]+=number
    if sum(accepted.values())!=shots:
        raise ValueError("Los disparos recibidos y solicitados difieren.")
    return dict(accepted)


def logical_operations(qasm):
    """Lower the existing weekly U3/CX circuit to rotations accepted by multiple SDKs."""
    from qiskit import qasm2
    circuit=qasm2.loads(qasm)
    operations=[]
    for item in circuit.data:
        name=item.operation.name; wires=[circuit.find_bit(q).index for q in item.qubits]
        if name in ("u","u3"):
            theta,phi,lam=map(float,item.operation.params)
            operations.extend((gate,wires,angle) for gate,angle in (("rz",lam),("ry",theta),("rz",phi))
                              if abs(angle)>1e-14)
        elif name=="cx":
            operations.append((name,wires,None))
        elif name not in ("barrier","measure"):
            raise ValueError("Puerta fuera del circuito semanal portable.")
    return operations


def ionq_gates(qasm):
    ops=[]
    for gate,wires,angle in logical_operations(qasm):
        if gate=="cx": ops.append({"gate":"cnot","control":wires[0],"target":wires[1]})
        else: ops.append({"gate":gate,"target":wires[0],"rotation":angle})
    return {"qubits":3,"circuit":ops,"gateset":"qis"}


def braket_gate_ir(qasm):
    lines=['OPENQASM 3.0;','bit[3] b;','qubit[3] q;']
    for gate,wires,angle in logical_operations(qasm):
        if gate=="cx":lines.append(f"cnot q[{wires[0]}], q[{wires[1]}];")
        else:lines.append(f"{gate}({angle:.17g}) q[{wires[0]}];")
    lines.extend(f"b[{i}] = measure q[{i}];" for i in range(3))
    return {"braketSchemaHeader":{"name":"braket.ir.openqasm.program","version":"1"},"source":"\n".join(lines)}


def qili_functional(qasm,shots):
    from qilisdk.digital import Circuit, RZ, RY, CNOT
    from qilisdk.functionals import DigitalPropagation
    from qilisdk.readout import Readout
    circuit=Circuit(3)
    for gate,wires,angle in logical_operations(qasm):
        if gate=="cx":circuit.add(CNOT(*wires))
        elif gate=="rz":circuit.add(RZ(wires[0],phi=angle))
        else:circuit.add(RY(wires[0],theta=angle))
    return DigitalPropagation(circuit),Readout().with_sampling(nshots=shots)
