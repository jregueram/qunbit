"""Recompile complete, archived physical batches locally against a read-only IBM target."""

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from math import tau
from pathlib import Path
import sqlite3
from statistics import median
from time import perf_counter

import numpy as np
from qiskit import QuantumCircuit
from qiskit.quantum_info import Operator
from qiskit.transpiler import generate_preset_pass_manager

from engines.quantum.ibm_provider import IBMOpen, PhysicalCircuits, build_circuit


def batches(path, cutoff):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute(
            """SELECT input_hash,specs,counts,backend FROM jobs
               WHERE completed<=? AND job_id IS NOT NULL AND counts IS NOT NULL
               ORDER BY completed,input_hash""", (cutoff,)
        ).fetchall()
    result = []
    for key, raw_specs, raw_counts, source in rows:
        specs, counts = json.loads(raw_specs), json.loads(raw_counts)
        if not specs or specs.keys() != counts.keys():
            raise ValueError("Incomplete batch")
        for name, spec in specs.items():
            bits = (len(spec["energies"]) - 1).bit_length()
            hist = counts[name]
            if sum(hist.values()) != 512 or any(
                len(k) != bits or set(k) - {"0", "1"} or type(v) is not int or v < 0
                for k, v in hist.items()
            ):
                raise ValueError("Invalid archived histogram")
        result.append((key[:16], [specs[k] for k in sorted(specs)], source))
    if not result:
        raise ValueError("No complete batches")
    return result


def native_metrics(isa, target, ideal, bits):
    wires, measures, instructions = set(), {}, []
    for inst in isa.data:
        op = inst.operation
        physical = [isa.find_bit(q).index for q in inst.qubits]
        if op.name == "barrier":
            continue
        if not target.instruction_supported(operation_name=op.name, qargs=tuple(physical)):
            raise AssertionError(f"Instruction not supported: {op.name}")
        wires.update(physical)
        if op.name == "measure":
            measures[isa.find_bit(inst.clbits[0]).index] = physical[0]
        else:
            instructions.append((op, physical))
    initial = isa.layout.initial_index_layout(filter_ancillas=True)
    final = isa.layout.final_index_layout(filter_ancillas=True)
    if [measures[i] for i in range(bits)] != final:
        raise AssertionError("Measurement layout mismatch")
    wires.update(initial + final)
    physical_index = {q: i for i, q in enumerate(sorted(wires))}
    if len(wires) > 10:
        raise ValueError("Too many active ISA wires for exact dense comparison")
    compact = QuantumCircuit(len(wires), global_phase=float(isa.global_phase))
    for op, physical in instructions:
        compact.append(op, [physical_index[q] for q in physical])
    unitary = Operator(compact).data

    def embedded(layout):
        return [sum(((state >> i) & 1) << physical_index[q] for i, q in enumerate(layout))
                for state in range(1 << bits)]

    outgoing, incoming = embedded(final), embedded(initial)
    subspace = unitary[np.ix_(outgoing, incoming)]
    others = sorted(set(range(len(unitary))) - set(outgoing))
    leakage = float(np.max(np.abs(unitary[np.ix_(others, incoming)]))) if others else 0
    phase = np.vdot(ideal, subspace)
    error = float(np.max(np.abs(subspace - (phase / abs(phase)) * ideal))) if phase else 1.0
    if max(error, leakage) > 1e-10:
        raise AssertionError(f"Native unitary mismatch {error:g}, leakage {leakage:g}")
    return {
        "two_qubit": sum(len(physical) == 2 for _, physical in instructions),
        "two_qubit_depth": isa.depth(filter_function=lambda i: i.operation.num_qubits == 2 and i.operation.name != "barrier"),
        "unitary_max_error": error, "ancilla_leakage_max": leakage,
    }


def legacy(backend, specs):
    compiler = generate_preset_pass_manager(backend=backend, optimization_level=1, seed_transpiler=19)
    return [compiler.run(build_circuit(s)) for s in specs]


def ideal_unitary(spec):
    """Analytic mixer × diagonal × Hadamard, without compiler simplifications."""
    bits = (len(spec["energies"]) - 1).bit_length()
    beta = spec["beta"]
    rx = np.array([[np.cos(beta), -1j * np.sin(beta)], [-1j * np.sin(beta), np.cos(beta)]])
    h = np.array([[1, 1], [1, -1]]) / np.sqrt(2)
    mixer, hadamard = np.ones((1, 1)), np.ones((1, 1))
    for _ in range(bits):
        mixer, hadamard = np.kron(mixer, rx), np.kron(hadamard, h)
    diagonal = np.exp(-1j * spec["gamma"] * np.asarray(spec["energies"]))
    return mixer @ (diagonal[:, None] * hadamard)


def stress_specs():
    for bits in (2, 3):
        pairs = [(1, 0.125), (2, -0.25), (3, 0.25)]
        patterns = [("constant", []), ("one_body", pairs[:2]), ("one_pair", pairs[-1:]),
                    ("mixed_pair", pairs)]
        if bits == 3:
            patterns += [("one_three_body", [(7, 0.125)]),
                         ("two_pairs", [(3, 0.125), (6, -0.25)]),
                         ("mixed_three_body", pairs + [(7, 0.125)])]
        for name, coeffs in patterns:
            energies = [0.25 + sum(v * (-1 if (m & s).bit_count() % 2 else 1)
                                   for m, v in coeffs) for s in range(1 << bits)]
            yield f"{bits}q_{name}", {"energies": energies, "gamma": 0.375, "beta": -0.25}
        for name, gamma in [("zero_phase", 0), ("wrapped_phase", tau), ("tiny_phase", 1e-15),
                            ("nearby_distinct_phase", tau + 1e-7)]:
            yield f"{bits}q_{name}", {"energies": [0] * ((1 << bits) - 1) + [1], "gamma": gamma, "beta": 0.25}


def compare(spec, a, b, target):
    bits = (len(spec["energies"]) - 1).bit_length()
    ideal = ideal_unitary(spec)
    return {"bits": bits, "legacy": native_metrics(a, target, ideal, bits),
            "parametrized": native_metrics(b, target, ideal, bits)}


def target_signature(target):
    details = []
    for name in sorted(target.operation_names):
        for qargs, prop in target[name].items():
            details.append((name, tuple(qargs or ()), getattr(prop, "error", None), getattr(prop, "duration", None)))
    raw = json.dumps(sorted(details), separators=(",", ":"), default=str).encode()
    return sha256(raw).hexdigest()


def run(path, cutoff, backend_name, repeats):
    archived = batches(path, cutoff.timestamp())
    lookup = perf_counter()
    provider = IBMOpen()
    backend = provider.backend if provider.backend.name == backend_name else provider.service.backend(backend_name, instance=provider.instance)
    if backend.configuration().simulator or backend.is_mock:
        raise ValueError("A real IBM target is required")
    target = backend.target
    lookup = perf_counter() - lookup
    modes = ["legacy", "parametrized_cold", "parametrized_warm"]
    times = {key: [] for key in modes}
    results = {key: {} for key in modes}
    for trial in range(repeats):
        by_mode = {m: [] for m in modes}
        shared = PhysicalCircuits(backend)
        # Pretend both normal widths were seen on earlier batches in this hour.
        for _, specs, _ in archived:
            if len(specs[0]["energies"]).bit_length() - 1 not in shared.templates:
                shared.bind(specs[0])
        for i, (key, specs, _) in enumerate(archived):
            rotation = (i + trial) % len(modes)
            for mode in modes[rotation:] + modes[:rotation]:
                start = perf_counter()
                if mode == "legacy":
                    circuits = legacy(backend, specs)
                else:
                    binder = shared if mode == "parametrized_warm" else PhysicalCircuits(backend)
                    circuits = [binder.bind(spec) for spec in specs]
                by_mode[mode].append(perf_counter() - start)
                if trial == 0:
                    results[mode][key] = circuits
        for mode, run_times in by_mode.items():
            times[mode].append(run_times)
    report_batches = []
    for key, specs, source in archived:
        cases = []
        for i, spec in enumerate(specs):
            row = compare(spec, results["legacy"][key][i], results["parametrized_warm"][key][i], target)
            cold = results["parametrized_cold"][key][i]
            cold_metrics = native_metrics(cold, target, ideal_unitary(spec), row["bits"])
            if cold_metrics["two_qubit"] != row["parametrized"]["two_qubit"]:
                raise AssertionError("Cold/warm entangler count differs")
            cases.append(row)
        report_batches.append({"input_hash_prefix": key, "original_backend": source, "circuit_results": cases})
    stress = {}
    binder = PhysicalCircuits(backend)
    for name, spec in stress_specs():
        stress[name] = compare(spec, legacy(backend, [spec])[0], binder.bind(spec), target)
    cases = [c for b in report_batches for c in b["circuit_results"]]
    return {
        "observed_utc": datetime.now(timezone.utc).isoformat(), "cutoff_utc": cutoff.isoformat(),
        "target": backend.name, "target_qubits": target.num_qubits, "calibration_sha256": target_signature(target),
        "two_qubit_instruction_names": sorted({key for key in target.operation_names
                                              if any(q and len(q) == 2 for q in target[key])}),
        "optimization_level": 1, "seed_transpiler": 19, "python_stack": {
            k: version(k) for k in ("qiskit", "qiskit-ibm-runtime", "numpy")},
        "target_lookup_seconds_excluded": round(lookup, 3), "physical_jobs_submitted": 0,
        "full_archived_batches": len(archived), "archived_circuits": len(cases),
        "archived_shots_per_circuit": 512, "archived_widths": dict(Counter(c["bits"] for c in cases)),
        "archived_two_qubit_sum": {k: sum(c[k]["two_qubit"] for c in cases) for k in ("legacy", "parametrized")},
        "archived_two_qubit_delta_by_circuit": dict(Counter(c["parametrized"]["two_qubit"]-c["legacy"]["two_qubit"] for c in cases)),
        "timing_seconds_all_batches_median": {m: round(median(map(sum,v)), 6) for m,v in times.items()},
        "timing_seconds_by_trial_and_chronological_batch": times, "archived": report_batches, "structural_stress": stress,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/qunbit-v02/qpu-evidence.sqlite3"))
    parser.add_argument("--cutoff", default="2026-12-03T05:35:00+00:00")
    parser.add_argument("--target", default="ibm_fez")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    cutoff = datetime.fromisoformat(args.cutoff)
    if cutoff.tzinfo is None or args.repeats < 1:
        parser.error("Use a timezone-aware cutoff and at least one repeat.")
    report = run(args.db, cutoff, args.target, args.repeats)
    args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({k:v for k,v in report.items() if k not in ("archived", "structural_stress", "timing_seconds_by_trial_and_chronological_batch")}))
