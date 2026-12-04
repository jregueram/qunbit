"""Export and check the weekly allocation for D-Wave Ocean without contacting a solver."""

import argparse
import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from numbers import Integral
from pathlib import Path
from tempfile import NamedTemporaryFile

from engines.quantum import strategic
from engines.quantum.free_pool import readonly, weekly_proposal
from strategies.diversified import ASSETS, allocation_problem

BITS = ("x0", "x1", "x2")
AUX = "x0_and_x1"
ATOL = 1e-12


def digest(value):
    return hashlib.sha256(strategic.canonical(value).encode("utf-8")).hexdigest()


def model_energy(model, sample):
    return math.fsum([model["offset"], *(v * sample[k] for k, v in model["linear"].items()),
                      *(v * sample[a] * sample[b] for a, b, v in model["quadratic"])])


def qubo(energies):
    if len(energies) != 8 or not all(type(e) in (float, int) and math.isfinite(e) for e in energies):
        raise ValueError("Se requieren ocho energías finitas.")
    # Möbius inversion of the complete truth table, little-endian bit mask.
    coefficients = [
        math.fsum(e * (-1) ** (mask ^ sub).bit_count()
                  for sub, e in enumerate(energies) if sub & mask == sub)
        for mask in range(8)
    ]
    linear = {x: coefficients[1 << i] for i, x in enumerate(BITS)}
    quadratic = {(BITS[i], BITS[j]): coefficients[(1 << i) | (1 << j)]
                 for i in range(3) for j in range(i + 1, 3)}
    cubic = coefficients[7]
    if abs(cubic) > ATOL:
        # z = x0 AND x1. The smallest penalty for a violating z is P.
        penalty = 1 + abs(cubic) + max(energies) - min(energies)
        linear[AUX] = 3 * penalty
        quadratic[BITS[0], BITS[1]] += penalty
        quadratic[BITS[0], AUX] = quadratic[BITS[1], AUX] = -2 * penalty
        quadratic[BITS[2], AUX] = cubic
    result = {"vartype": "BINARY", "offset": energies[0], "linear": linear,
              "quadratic": [[a, b, v] for (a, b), v in sorted(quadratic.items()) if v]}
    for mask, desired in enumerate(energies):
        sample = {x: (mask >> i) & 1 for i, x in enumerate(BITS)}
        if AUX in linear:
            sample[AUX] = sample[BITS[0]] * sample[BITS[1]]
            if model_energy(result, {**sample, AUX: 1 - sample[AUX]}) <= max(energies):
                raise ValueError("Una asignación auxiliar inválida invade las energías de cartera.")
        if not math.isclose(model_energy(result, sample), desired, rel_tol=0, abs_tol=ATOL):
            raise ValueError("La reducción no reproduce todas las energías.")
    return result


def from_row(row):
    proposal = weekly_proposal(row)
    inputs = json.loads(row["inputs"])
    spec = json.loads(row["specs"])[strategic.SYMBOL]
    problem = allocation_problem(inputs["history"], inputs["current_weights"])
    if (inputs.get("version") != strategic.VERSION or spec.get("model") != strategic.VERSION
            or strategic.canonical(inputs["problem"]) != strategic.canonical(problem)
            or problem["energies"] != proposal.spec["energies"]):
        raise ValueError("Los costes o las restricciones no corresponden a la propuesta semanal.")
    states = []
    for i, (weights, energy) in enumerate(zip(problem["weights_by_state"], problem["energies"], strict=True)):
        feasible = all(w == 0 or permitted for w, permitted in zip(weights, problem["allowed"], strict=True))
        states.append({"state": i, "feasible": feasible, "weights": weights, "energy": energy})
    forbidden = [s["energy"] for s in states if not s["feasible"]]
    if forbidden and min(forbidden) <= max(s["energy"] for s in states if s["feasible"]):
        raise ValueError("Las restricciones semanales no separan los estados inviables.")
    model = qubo(problem["energies"])
    body = {"schema": "qunbit-weekly-bqm-v1", "proposal_sha256": proposal.key,
            "week_end_epoch": row["week_end"], "expires_epoch": row["expires"], "assets": list(ASSETS),
            "asset_bits_lsb_first": list(BITS), "states": states, "bqm": model,
            "bqm_sha256": digest(model), "classical_exact_state": problem["exact_state"]}
    return {**body, "manifest_sha256": digest(body)}


def export(directory, key=None):
    with closing(readonly(directory / "qpu-evidence.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        if key is None:
            row = db.execute("SELECT * FROM strategic_proposals ORDER BY week_end DESC LIMIT 1").fetchone()
        else:
            row = db.execute("SELECT * FROM strategic_proposals WHERE input_hash=?", (key,)).fetchone()
        if row is None:
            raise ValueError("No hay una propuesta semanal con esa huella.")
        return from_row(row)


def ocean_bqm(manifest):
    import dimod

    model = manifest["bqm"]
    body = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    if digest(body) != manifest["manifest_sha256"] or digest(model) != manifest["bqm_sha256"]:
        raise ValueError("El manifiesto o el BQM han cambiado.")
    return dimod.BinaryQuadraticModel(model["linear"], {(a, b): v for a, b, v in model["quadratic"]},
                                      model["offset"], model["vartype"])


def inspect_samples(manifest, samples):
    # Numerical consistency is verifiable offline. A file can never prove a device identity.
    model = manifest["bqm"]
    if set(samples.variables) != set(model["linear"]) or samples.vartype.name != "BINARY":
        raise ValueError("Variables o dominio distintos del BQM semanal.")
    counts = [0] * 8
    bad_aux = forbidden = optimal = total = 0
    best = manifest["states"][manifest["classical_exact_state"]]["energy"]
    for sample, reported, n in samples.data(fields=["sample", "energy", "num_occurrences"]):
        if (not isinstance(n, Integral) or n <= 0 or any(v not in (0, 1) for v in sample.values())
                or not math.isclose(model_energy(model, sample), reported, abs_tol=1e-8, rel_tol=0)):
            raise ValueError("Lectura, multiplicidad o energía incompatible con el BQM.")
        n = int(n)
        total += n
        if AUX in sample and sample[AUX] != sample[BITS[0]] * sample[BITS[1]]:
            bad_aux += n
            continue
        index = sum(int(sample[x]) << i for i, x in enumerate(BITS))
        counts[index] += n
        state = manifest["states"][index]
        if not state["feasible"]:
            forbidden += n
        elif state["energy"] == best:
            optimal += n
    if total == 0:
        raise ValueError("El archivo carece de lecturas.")
    return {"proposal_sha256": manifest["proposal_sha256"], "bqm_sha256": manifest["bqm_sha256"],
            "total_reads": total, "auxiliary_violations": bad_aux, "infeasible_allocations": forbidden,
            "feasible_reads": total - bad_aux - forbidden, "optimal_reads": optimal,
            "optimal_fraction_all_reads": optimal / total, "portfolio_counts_after_aux_check": counts,
            "hardware_origin_verified": False}


def review(manifest, record):
    import dimod

    if any(record.get(k) != manifest[k] for k in ("bqm_sha256", "proposal_sha256", "manifest_sha256")):
        raise ValueError("El archivo de muestras pertenece a otro problema.")
    if record.get("declared_sampler") not in {"qpu", "hybrid", "classical"}:
        raise ValueError("Indique el tipo de sampler utilizado.")
    result = inspect_samples(manifest, dimod.SampleSet.from_serializable(record["sampleset"]))
    result["declared_sampler"] = record["declared_sampler"]
    return result


def write_new(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        temp.write_bytes(data)
        os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    parser.add_argument("--huella", help="Huella de la propuesta semanal congelada")
    parser.add_argument("--muestras", type=Path, help="Archivo de Ocean con las huellas del problema")
    parser.add_argument("--output", type=Path, help="Escribe un archivo nuevo sin sobrescribirlo")
    args = parser.parse_args()
    if args.muestras and not args.huella:
        parser.error("--muestras requiere la huella de la propuesta que se quiere comprobar")
    result = export(args.data, args.huella)
    if args.muestras:
        result = review(result, json.loads(args.muestras.read_text("utf-8")))
    data = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
    if args.output:
        write_new(args.output, (data + "\n").encode())
    else:
        print(data)


if __name__ == "__main__":
    main()
