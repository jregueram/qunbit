"""QGreen logical Ising reduction, exact CPU oracle and calibration checks."""
import math





def _checked(model):
    if not isinstance(model,dict) or model.get("vartype")!="BINARY":
        raise ValueError("El problema debe ser binario")
    names=list(model["linear"])
    if not 1<=len(names)<=12 or any(not isinstance(k,str) or not k or len(k)>48 for k in names):
        raise ValueError("Ancho del BQM fuera del límite de verificación exacta")
    linear=[model["linear"][k] for k in names]
    pairs={}
    for a,b,v in model["quadratic"]:
        if a not in names or b not in names or a==b:
            raise ValueError("Acoplador inválido")
        edge=tuple(sorted((names.index(a),names.index(b))))
        if edge in pairs:
            raise ValueError("Acoplador duplicado")
        pairs[edge]=v
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in [model['offset'],*linear,*pairs.values()]):
        raise ValueError("Coeficiente no finito")
    return names,linear,pairs


def prepare_ising(case):
    from engines.quantum.dwave_bqm import model_energy
    supplied=(case or {}).get("bqm")
    generic=isinstance(supplied,dict) and supplied.get("vartype")=="BINARY"
    selection=None
    if generic:
        model=supplied
    else:
        from engines.quantum.expansion_photonic_problems import select_three
        selection=select_three(case)
        packed=selection["payload"]
        names=[f"x{i}" for i in range(len(packed["linear"]))]
        model=dict(vartype="BINARY",offset=packed["offset"],linear=dict(zip(names,packed["linear"])),
                   quadratic=[[names[i],names[j],v] for i,j,v in packed["quadratic"]])
    names,linear,pairs=_checked(model)
    h=[-a/2 for a in linear]
    j=[]
    for (i,k),coef in pairs.items():
        h[i]-=coef/4
        h[k]-=coef/4
        if coef:
            j.append([i,k,coef/4])
    offset=model["offset"]+math.fsum(linear)/2+math.fsum(pairs.values())/4
    scale=max([1.,*map(abs,h),*(abs(v) for _,_,v in j)])
    fields=[v/scale for v in h]
    couplers=[[i,k,v/scale] for i,k,v in j]
    optimum=math.inf
    min_masks=[]
    residual=0.
    for mask in range(1<<len(names)):
        bits=[(mask>>i)&1 for i in range(len(names))]
        spins=[1-2*x for x in bits]
        restored=offset+scale*math.fsum([*(a*z for a,z in zip(fields,spins)),
                                          *(v*spins[i]*spins[k] for i,k,v in couplers)])
        exact=model_energy(model,dict(zip(names,bits)))
        residual=max(residual,abs(exact-restored))
        if math.isclose(exact,optimum,abs_tol=1e-9,rel_tol=0):
            min_masks.append(mask)
        elif exact<optimum:
            optimum=exact
            min_masks=[mask]
    tolerance=1e-8*max(1.,abs(offset),scale)
    if residual>tolerance:
        raise ValueError("La reducción Ising no conserva la energía")
    chosen_counts={mask.bit_count() for mask in min_masks}
    if not generic and chosen_counts!={3}:
        raise ValueError("La penalización no impone exactamente tres estrategias")
    payload=dict(h=fields,J=couplers,scale=scale,offset=offset,variables=len(names),
                 bit_convention="Z_i=1-2*x_i; mask bit i = variable i",
                 schedule="linear -sum(X_i) to sum(h_i Z_i)+sum(J_ij Z_i Z_j)")
    if case and case.get("calibration") is not None:
        payload["mapping"]=calibrated_map(payload,case["calibration"],case.get("as_of"))
    return dict(format="ising-z-linear-v1",payload=payload,hardware_executed=False,
                case_sha256=selection["payload"]["case_sha256"] if selection else None,
                checks=dict(states_checked=1<<len(names),max_energy_residual=residual,
                            physical_calibration_verified="mapping" in payload,
                            energies_are_normalized=True),
                reference=dict(optimum=optimum,optimal_masks=min_masks,
                               feasible_portfolios=56 if not generic else None,
                               selection_size=3 if not generic else None))


def calibrated_map(payload, calibration, as_of):
    """Direct embedding only. Calibration supplies physical ranges, steps and expiry."""
    if (calibration.get("machine")!="QGreen" or not isinstance(calibration.get("id"),str)
            or not calibration["id"] or type(as_of) not in (int,float) or not math.isfinite(as_of)
            or not calibration["observed"]<=as_of<calibration["expires"]):
        raise ValueError("Falta calibración QGreen vigente")
    mapping=calibration["logical_to_physical"]
    active=set(calibration["active_qubits"])
    if len(mapping)!=payload["variables"] or len(set(mapping))!=len(mapping) or not set(mapping)<=active:
        raise ValueError("El mapeo excede los cúbits físicos utilizables")
    allowed={frozenset(edge) for edge in calibration["couplers"]}
    if any(frozenset((mapping[i],mapping[j])) not in allowed for i,j,v in payload["J"]):
        raise ValueError("La topología calibrada no admite todos los acopladores")
    for key,values in (("h",payload["h"]),("j",[v for _,_,v in payload["J"]])):
        low,high=calibration[key+"_range"]
        step=calibration[key+"_step"]
        if not all(type(v) in (int,float) and math.isfinite(v) for v in (low,high,step)) or not low<=0<=high or step<0:
            raise ValueError("Rango o precisión de calibración no válido")
        for value in values:
            if not low<=value<=high or step>0 and not math.isclose(value/step,round(value/step),abs_tol=1e-8,rel_tol=0):
                raise ValueError("Coeficiente no representable con el rango y precisión indicados")
    return dict(calibration_id=calibration["id"],logical_to_physical=list(mapping),chain_length=1)


def qili_schedule(payload, *, total_time, dt):
    """Build the published QiliSDK Schedule in the centre environment. No backend call."""
    from qilisdk.analog import Schedule, X, Z
    if not all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in (total_time,dt)) or dt>total_time:
        raise ValueError("Resolución o tiempo de annealing inválido")
    n=payload["variables"]
    driver=-X(0)
    for i in range(1,n):
        driver-=X(i)
    final=payload["h"][0]*Z(0)
    for i in range(1,n):
        final+=payload["h"][i]*Z(i)
    for i,j,v in payload["J"]:
        final+=v*Z(i)*Z(j)
    return Schedule.linear(driver,final,total_time=total_time,dt=dt)
