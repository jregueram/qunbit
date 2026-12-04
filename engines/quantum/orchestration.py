"""Read-only, same-input comparison for the paper engine and its existing QPU workers."""

from contextlib import closing
from datetime import datetime
from functools import lru_cache
import importlib.util
import json
import math
from pathlib import Path
import sqlite3

from engines.quantum import belenos_live, paper_limits
from engines.quantum.physical import digest
from engines.quantum.tournament import probabilities

# package name, interpreter containing that package, implementation in Qunbit.
# An Open Quantum backend reached through the gateway does not prove direct access.
ADAPTERS = {
    "IBM Quantum": ("qiskit_ibm_runtime", ".venv", "physical_jobs"),
    "IQM Resonance": ("iqm", ".tools/qpu-iqm", "physical_jobs"),
    "Open Quantum": ("openquantum_sdk_qiskit", ".tools/qpu-proveedores", "physical_jobs"),
    "Quandela Cloud": ("perceval", ".tools/qpu-quandela", "physical_jobs"),
    "Quafu-SQC": ("requests", ".tools/qpu-proveedores", "physical_jobs"),
    "Quafu clásico": ("requests", ".tools/qpu-proveedores", "catalog_only"),
    "D-Wave Ocean": ("dimod", ".venv-hybrid", "local_bqm"),
    "D-Wave Leap": ("dwave", ".venv-hybrid", "no_hardware_adapter"),
    "Rigetti": ("pyquil", ".venv-hybrid", "no_direct_adapter"),
    "Quantinuum": ("pytket", ".venv-hybrid", "no_direct_adapter"),
    "Pasqal": ("pulser", ".venv-hybrid", "no_direct_adapter"),
    "Qiskit Aer": ("qiskit_aer", ".tools/qpu-iqm", "local_simulation"),
    "PennyLane": ("pennylane", ".venv-hybrid", "local_simulation"),
}


def parse_epoch(value):
    try:
        dt = datetime.fromisoformat(value)
        return dt.timestamp() if dt.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def inventory(root, observer, health, now):
    observed = {r["provider"]:r for r in observer.get("providers", ())}
    updated = parse_epoch(observer.get("updated_at"))
    rows = []
    for name,(package,environment,operation) in ADAPTERS.items():
        site = root / environment / "Lib/site-packages"
        package_files = (site / package).is_dir() or (site / (package+".py")).is_file()
        host_discoverable = importlib.util.find_spec(package) is not None
        row = dict(provider=name, adapter=operation, sdk=package,
                   runtime_package_files=package_files, server_sdk_discoverable=host_discoverable,
                   direct_hardware_adapter=operation=="physical_jobs", probe_fresh=False,
                   probe_state=None, quota_remaining_seconds=None, accepted_for_opportunity=False)
        if name == "IBM Quantum":
            at = parse_epoch(health.get("last_contact_at"))
            if at is not None:
                row.update(probe_at=at, probe_fresh=0<=now-at<=330,
                           probe_state=health.get("status"), backend=health.get("backend"))
                if row["probe_fresh"]:
                    row["quota_remaining_seconds"]=health.get("quota_remaining_s")
        elif name in observed and updated is not None:
            info=observed[name]
            row.update(observer_at=updated, observer_fresh=0<=now-updated<=120,
                       probe_state=info["state"],backend=info.get("backend"))
        rows.append(row)
    return rows


@lru_cache(maxsize=128)
def local_decisions(energies, gamma, beta):
    n = len(energies).bit_length()-1
    best=min(range(len(energies)),key=energies.__getitem__)
    dist=probabilities(energies,n,gamma,beta)
    modal=max(range(len(dist)),key=dist.__getitem__)
    return best,modal,tuple(dist)


def current_opportunity(directory, now):
    path = directory/belenos_live.FILE
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.1)) as db:
        return db.execute("""SELECT o.input_hash,o.instrument,o.side,o.created,o.expires,o.spec
            FROM opportunities o LEFT JOIN priority p USING(input_hash)
            WHERE o.created<=? AND o.expires>? AND length(o.spec)<=32768
            ORDER BY coalesce(p.speculative,1),p.margin DESC,p.last_seen DESC,o.input_hash LIMIT 1""",
            (now,now)).fetchone()


def compare(directory, record, physical, now):
    key,asset,side,created,expires,encoded = record
    spec=json.loads(encoded)
    energies=tuple(spec["energies"])
    targets=spec["targets_pct"]
    last=parse_epoch(spec["last_close_utc"])
    if (side not in ("buy","sell") or not created<=now<expires or last is None
            or not last<=now<last+330 or expires>last+330 or digest([asset,side,spec])!=key
            or len(energies) not in (4,8) or len(energies)!=len(targets)
            or not all(type(v) in (float,int) and math.isfinite(v) for v in (*energies,spec["gamma"],spec["beta"]))
            or not all(type(v) in (float,int) and 0<=v<=100 for v in targets)):
        raise ValueError("Invalid opportunity")
    optimum=min(range(len(energies)),key=energies.__getitem__)
    local_results=[dict(origin="classical_exact",state=optimum,target_pct=targets[optimum],energy=energies[optimum])]
    try:
        _,mode,local=local_decisions(energies,spec["gamma"],spec["beta"])
    except (ArithmeticError, RuntimeError):
        local = None
    reference=spec["probabilities"]
    if local is not None and (len(reference)!=len(local) or any(not math.isclose(x,y,abs_tol=1e-8) for x,y in zip(reference,local))):
        raise ValueError("Published circuit does not match local reproduction")
    if local is not None:
        local_results.append(dict(origin="local_statevector",state=mode,target_pct=targets[mode],energy=energies[mode],
                                  probability=local[mode],expected_energy=sum(p*e for p,e in zip(local,energies))))
    measures=paper_limits.readings(directory,(key,expires,spec),asset,side,now)
    if physical:
        job=physical.accepted_job(asset,spec["hash"],now)
        # Recheck full parameters. A price fingerprint by itself does not bind the circuit.
        for r in physical.results.copy().values() if job else ():
            if (r.get("job_id")==job and r.get("physical") is True
                    and r.get("asset_spec_hashes",{}).get(asset)==digest(spec)):
                f=r["valid_assets"][asset]
                measures.append(dict(provider="IBM Quantum",backend=r["backend"],job_id=job,
                    received=r["known_at"],expires=f["expires"],target_pct=f["target_pct"],
                    detections=r["shots"]))
                break
    receipts=[{k:m[k] for k in ("provider","backend","job_id","received","expires","target_pct","detections")}
              for m in measures]
    quorum=paper_limits.quorum(measures,any(r["provider"]=="IBM Quantum" for r in receipts))
    return dict(input_hash=key,instrument=asset,side=side,created=created,expires=expires,
                model=spec.get("model_name"),qubits=len(energies).bit_length()-1,
                local=local_results, simulation_status="available" if local is not None else "unavailable",
                hardware_receipts=receipts,quorum=quorum,
                physical_bound_pct=(min if side=="buy" else max)(r["target_pct"] for r in receipts) if receipts else None,
                local_external_cost_eur=0,local_electricity_cost_measured=False)


def snapshot(directory, *, observer, physical, now, root):
    rows=inventory(root,observer,getattr(physical,"health",{}),now)
    out=dict(schema="qunbit.quantum.orchestration.v1", as_of=now, inventory=rows,
             strict_quorum=getattr(physical,"cfg",{}).get("decision_quorum")=="all_four",
             max_authorized_external_charge_eur=0, execution_authority=False, opportunity=None,
             status="no_current_opportunity")
    from engines.quantum.adaptive_dispatch import health as dispatch_health
    for row in rows:
        row["dispatch"]=dispatch_health(directory,row["provider"],now,strict=out["strict_quorum"])
    try:
        record=current_opportunity(directory,now)
        if record:
            out["opportunity"]=compare(directory,record,physical,now)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        out["status"]="unverifiable_input"
        return out
    op=out["opportunity"]
    if op:
        names={r["provider"] for r in op["hardware_receipts"]}
        for row in rows:
            row["accepted_for_opportunity"]=row["provider"] in names
        out["status"]="physical_quorum" if not op["quorum"]["missing"] else "partial_hardware" if names else "local_comparison"
    return out
