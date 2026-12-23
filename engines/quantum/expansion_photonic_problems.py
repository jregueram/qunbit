"""Small shareable calibrations and exact classical controls. No account or provider dependencies."""

from itertools import combinations
import hashlib
import json
import cmath
import math


def record(fmt, payload, checks, reference):
    return dict(format=fmt, payload=payload, checks=checks, reference=reference, hardware_executed=False)


def _finite(values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


def photonic(case, limits):
    case = {} if case is None else case
    photons, modes = case.get("photons", 1), case.get("modes", 8)
    if (type(photons) is not int or type(modes) is not int or not 1 <= photons <= limits["max_photons"]
            or not 1 <= modes <= limits["max_modes"]):
        raise ValueError("Entrada incompatible con los fotones/modos de la máquina.")
    if photons != 1 or modes not in (4, 8):
        raise ValueError("El protocolo comparativo utiliza un fotón y cuatro u ocho caminos.")
    spec_input = case.get("spec", case)
    if not isinstance(spec_input,dict):
        raise ValueError("Especificaci?n semanal no v?lida.")
    energies = list(spec_input.get("energies", [0.65,0.14,0.34,-0.42,0.52,0.07,-0.13,0.39][:modes]))
    gamma, beta = spec_input.get("gamma", 0.7), spec_input.get("beta", 0.34)
    if len(energies) != modes or not _finite([*energies, gamma, beta]):
        raise ValueError("Energías o ángulos no válidos.")
    amplitudes = [cmath.exp(-1j * gamma * value) / math.sqrt(modes) for value in energies]
    for bit in range(modes.bit_length() - 1):
        stride = 1 << bit
        amplitudes = [math.cos(beta) * a - 1j * math.sin(beta) * amplitudes[i ^ stride]
                      for i,a in enumerate(amplitudes)]
    probabilities = [abs(a)**2 for a in amplitudes]
    spec = dict(energies=energies, gamma=gamma, beta=beta, probabilities=probabilities)
    report = record("perceval-single-photon-path-v1", dict(photons=1,modes=modes,spec=spec,shots=512),
                  {"capacity_valid":True,"encoding":"one photon, path index","readout":"single detections only"},
                  {"probabilities":probabilities,"optima":[i for i,e in enumerate(energies) if e == min(energies)],
                   "min_energy":min(energies),"physical":False})
    if "spec" in case:
        target=spec_input.get("probabilities")
        if not isinstance(target,(tuple,list)) or len(target)!=modes or not _finite(target) or any(
                not math.isclose(a,b,rel_tol=0,abs_tol=1e-10) for a,b in zip(probabilities,target)):
            raise ValueError("La recompilaci?n no reproduce las probabilidades semanales selladas.")
        key=case.get("source_hash",case.get("proposal_sha256",case.get("input_hash")))
        if not isinstance(key,str) or len(key)!=64 or any(v not in "0123456789abcdef" for v in key):
            raise ValueError("Se requiere la huella original de la propuesta semanal.")
        report["checks"].update(source_hash=key,semantics="replica_of_frozen_weekly_distribution",
                                protocol="weekly_single_photon_paths_v1")
    return report


def select_three(case=None):
    case = {} if case is None else case
    case = case.get("bqm", case)
    linear = list(case.get("linear", [-9,-8,-6,-5,-4,-3,-2,-1]))
    pairs = case.get("pairs", [[0,1,7],[0,2,3],[1,2,2],[2,3,1],[4,5,1]])
    if len(linear) != 8 or not _finite(linear) or case.get("cardinality",3) != 3:
        raise ValueError("Se requieren ocho costes y cardinalidad tres.")
    if not all(len(p)==3 and type(p[0]) is int and type(p[1]) is int and 0<=p[0]<p[1]<8 and _finite(p[2:]) for p in pairs):
        raise ValueError("Acoplamiento no válido.")
    if len({(i,j) for i,j,_ in pairs}) != len(pairs):
        raise ValueError("Acoplamiento duplicado.")
    def objective(selected):
        return sum(linear[i] for i in selected) + sum(v for i,j,v in pairs if i in selected and j in selected)
    scored = [(list(v),objective(v)) for v in combinations(range(8),3)]
    optimum = min(value for _,value in scored)
    penalty = 1 + sum(abs(v) for v in linear) + sum(abs(v) for _,_,v in pairs)
    quadratic = {(i,j):2*penalty for i,j in combinations(range(8),2)}
    for i,j,value in pairs:
        quadratic[i,j] += value
    payload = dict(linear=[v-5*penalty for v in linear], quadratic=[[i,j,v] for (i,j),v in quadratic.items()],
                   offset=9*penalty, penalty=penalty, num_reads=64)
    canonical = dict(linear=linear,pairs=sorted(pairs),cardinality=3)
    digest = hashlib.sha256(json.dumps(canonical,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
    payload["case_sha256"] = digest
    return record("binary-quadratic-v1",payload,{"cardinality":3,"variables":8,"feasible":56},
                  {"optimum":optimum,"solutions":[s for s,v in scored if v==optimum],"source":"exact-enumeration"})


def weights(case=None):
    case = {} if case is None else case
    cap, target, budget = case.get("cap",.6), case.get("target",.57), case.get("budget_chf",100.)
    if not _finite([cap,target,budget]) or not .5 < cap <= 1 or not 0<=target<=1 or budget<=0:
        raise ValueError("Presupuesto, límites o referencia inválidos.")
    # For two assets w0 = 1-cap + span*x0 and w1 = 1-cap + span*x1, with x0+x1=1.
    # This enforces the concentration limit without relying on postselection.
    lower, span = 1-cap, 2*cap-1
    targets = (target,1-target)
    data = []
    for j,t in enumerate(targets,1):
        data += [dict(idx=[j],val=2*budget*span*(lower-t)),dict(idx=[j,j],val=budget*span**2)]
    offset = budget*sum((lower-t)**2 for t in targets)
    config = dict(polynomial=dict(num_variables=2,min_degree=1,max_degree=2,data=data))
    opt = max(lower,min(cap,target))
    ref = dict(weights=[opt,1-opt],loss_chf=2*budget*(opt-target)**2,kind="continuous analytic optimum")
    return record("qci-polynomial-v1",dict(file_config=config,sum_constraint=1,lower=lower,span=span,
                  offset_chf=offset,cap=cap,budget_chf=budget,target=target),
                  {"concentration_cap":cap,"sum_weights":1,"cost_basis":"synthetic quadratic loss, CHF"},ref)


def score_weights(prepared, solution):
    p = prepared["payload"]
    if len(solution)!=2 or not _finite(solution) or min(solution)<-1e-7 or abs(sum(solution)-1)>1e-6:
        raise ValueError("La asignación devuelta incumple la suma.")
    weights = [p["lower"] + p["span"]*x for x in solution]
    if max(weights)>p["cap"]+1e-6:
        raise ValueError("El reparto excede el límite de concentración.")
    objective = p["budget_chf"]*sum((v-t)**2 for v,t in zip(weights,(p["target"],1-p["target"])))
    return {"weights":weights,"objective_chf":objective,"regret_chf":objective-prepared["reference"]["loss_chf"],
            "sum_error":abs(1-sum(weights))}


def gate_reference(case, *, helios):
    if case and case.get("qubits",2)!=2:
        raise ValueError("Este protocolo de calibración requiere dos cúbits.")
    code = "OPENQASM 2.0;\ninclude \"qelib1.inc\";\nqreg q[2];\ncreg c[2];\nh q[0];\ncx q[0],q[1];\nmeasure q -> c;\n"
    return record("guppy-bell-v1" if helios else "openqasm2-pytket",{"qasm":code,"shots":64,"qubits":2},
                  {"basis":"computational","purpose":"calibration"}, {"00":.5,"11":.5})


def cat_calibration(case):
    case = {} if case is None else case
    if case.get("qubits",1)!=1 or case.get("state","0") not in ("0","1"):
        raise ValueError("Boson 4 expone un solo cúbit y este protocolo acepta estados Z.")
    delay = case.get("delay_ns",1000)
    if type(delay) is not int or not 0<=delay<=1000000:
        raise ValueError("Retardo fuera de rango.")
    bit = case.get("state","0")
    return record("felis-cat-memory-v1",dict(qubits=1,prepare=bit,delay_ns=delay,shots=64),
                  {"hardware_family":"Boson 4 A/B/C","readout_basis":"Z"}, {bit:1.})
