"""Single-photon path encoding of the Qunbit cost and mixer circuit."""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
from contextlib import closing
from importlib.metadata import version
from numbers import Integral, Real
from pathlib import Path
from tempfile import NamedTemporaryFile


def _mode_count(logical, physical):
    if type(logical) is not int or logical not in (4, 8):
        raise ValueError("Se requieren cuatro u ocho alternativas.")
    if physical is None:
        return logical
    if type(physical) is not int or physical < logical:
        raise ValueError("Los modos físicos deben cubrir todas las alternativas.")
    return physical


def _pair_layer(circuit, modes, bit, gate):
    """Make pairs differing in a single bit adjacent, couple them, then undo the routing."""
    from perceval import BS

    mask = 1 << bit
    pairs = [mode for base in range(modes) if not base & mask for mode in (base, base | mask)]
    current = list(range(modes))
    swaps = []
    for wanted, mode in enumerate(pairs):
        position = current.index(mode)
        while position > wanted:
            left = position - 1
            current[left], current[position] = current[position], current[left]
            circuit.add(left, BS.H(theta=math.pi))
            swaps.append(left)
            position = left
    for left in range(0, modes, 2):
        circuit.add(left, gate())
    for left in reversed(swaps):
        circuit.add(left, BS.H(theta=math.pi))


def build_photonic_circuit(spec, *, physical_modes=None):
    """Compile the full unitary on optical paths. Inject one photon into path zero."""
    from perceval import BS, PS, Circuit

    energies = spec["energies"]
    modes = len(energies)
    physical = _mode_count(modes, physical_modes)
    gamma, beta = spec["gamma"], spec["beta"]
    for number in (*energies, gamma, beta):
        if isinstance(number, bool) or not isinstance(number, Real) or not math.isfinite(number):
            raise ValueError("Las energías y los ángulos deben ser reales finitos.")
    phases = [-gamma * float(energy) for energy in energies]
    if not all(map(math.isfinite, phases)) or not math.isfinite(2 * beta):
        raise ValueError("Las fases del circuito exceden el rango numérico.")

    circuit = Circuit(physical)
    bits = range(modes.bit_length() - 1)
    for bit in bits:
        _pair_layer(circuit, modes, bit, BS.H)
    for mode, phase in enumerate(phases):
        circuit.add(mode, PS(phi=phase % math.tau))
    # Perceval's Rx beam splitter has +i sin(theta/2) off diagonal.
    theta = (-2 * beta) % (2 * math.tau)
    for bit in bits:
        _pair_layer(circuit, modes, bit, lambda: BS.Rx(theta=theta))
    return circuit


def decode_photonic_counts(histogram, modes, *, physical_modes=None):
    """Account for each returned Fock event, including losses, coincidences and stray modes."""
    physical = _mode_count(modes, physical_modes)
    result = {"counts": {}, "detected": 0, "vacuum": 0, "multiple": 0, "outside": 0}
    for state, count in histogram.items():
        if isinstance(count, bool) or not isinstance(count, Integral) or count < 0:
            raise ValueError("Cada frecuencia debe ser un entero no negativo.")
        if isinstance(state, str):
            if not re.fullmatch(r"\|\d+(?:,\d+)*>", state, re.ASCII):
                raise ValueError("Se esperaba un estado de Fock con ocupaciones enteras.")
            occupied = tuple(map(int, state[1:-1].split(",")))
        else:
            occupied = tuple(state)
        if len(occupied) != physical or any(
            isinstance(n, bool) or not isinstance(n, Integral) or n < 0 for n in occupied
        ):
            raise ValueError("Las ocupaciones deben coincidir con los modos del circuito.")
        photons = sum(occupied)
        if photons == 0:
            key = "vacuum"
        elif photons > 1:
            key = "multiple"
        else:
            mode = occupied.index(1)
            key = "detected" if mode < modes else "outside"
            if key == "detected" and count:
                bits = format(mode, f"0{modes.bit_length() - 1}b")
                result["counts"][bits] = result["counts"].get(bits, 0) + int(count)
        result[key] += int(count)
    return result


def _digest(encoded):
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_experiment(bundle):
    """Restore the optical circuit and Fock input in an offline Perceval session."""
    from perceval import BasicState, Circuit
    from perceval.serialization import deserialize

    if bundle["schema"] != "qunbit-perceval-v1":
        raise ValueError("Formato de experimento desconocido.")
    logical = bundle["logical_modes"]
    physical = _mode_count(logical, bundle["physical_modes"])
    expected_order = [format(k, f"0{logical.bit_length()-1}b") for k in range(logical)]
    if bundle["mode_to_state"] != expected_order:
        raise ValueError("El orden de carteras no corresponde al modo de detección.")
    for field in ("circuit", "input_state"):
        if _digest(bundle[field]) != bundle[field + "_sha256"]:
            raise ValueError(f"Huella incorrecta en {field}.")
    circuit = deserialize(bundle["circuit"])
    state = deserialize(bundle["input_state"])
    if not isinstance(circuit, Circuit) or circuit.m != physical:
        raise ValueError("El circuito restaurado no coincide con los modos del manifiesto.")
    if state != BasicState([1] + [0] * (physical - 1)):
        raise ValueError("El estado de entrada restaurado no coincide con la propuesta.")
    return circuit, state


def export_week(directory, destination, key=None, *, physical_modes=None):
    """Publish a verified, cost-free local file using a read-only weekly proposal."""
    import numpy as np
    from perceval import BasicState
    from perceval.serialization import serialize
    from qiskit.quantum_info import Operator
    from engines.quantum.free_pool import readonly, weekly_proposal
    from engines.quantum.ibm_provider import SHOTS, build_circuit

    with closing(readonly(directory / "qpu-evidence.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        if key is None:
            row = db.execute("SELECT * FROM strategic_proposals ORDER BY week_end DESC LIMIT 1").fetchone()
        else:
            row = db.execute("SELECT * FROM strategic_proposals WHERE input_hash=?", (key,)).fetchone()
        if row is None:
            raise ValueError("No se encontró la propuesta semanal.")
        plan = weekly_proposal(row)
    circuit = build_photonic_circuit(plan.spec, physical_modes=physical_modes)
    encoded = serialize(circuit, compress=False)
    input_state = serialize(BasicState([1] + [0] * (circuit.m - 1)), compress=False)
    logical = len(plan.spec["energies"])
    bundle = {
        "schema": "qunbit-perceval-v1", "perceval_version": version("perceval-quandela"),
        "proposal_sha256": plan.key, "logical_modes": logical, "physical_modes": circuit.m,
        "mode_to_state": [format(k, f"0{logical.bit_length()-1}b") for k in range(logical)],
        "requested_detected_events": SHOTS, "circuit": encoded, "input_state": input_state,
        "circuit_sha256": _digest(encoded), "input_state_sha256": _digest(input_state),
    }
    restored, _ = load_experiment(bundle)
    expected = np.eye(circuit.m, dtype=complex)
    expected[:logical, :logical] = Operator(
        build_circuit(plan.spec).remove_final_measurements(inplace=False)
    ).data
    actual = np.asarray(restored.compute_unitary())
    matrix_error = float(np.max(np.abs(actual - expected)))
    probability_error = float(np.max(np.abs(np.abs(actual[:logical, 0]) ** 2 - plan.spec["probabilities"])))
    if not (matrix_error <= 1e-10 and probability_error <= 1e-10):
        raise ValueError("La unitaria o las probabilidades restauradas difieren de la propuesta.")
    bundle["max_unitary_error"] = matrix_error
    bundle["max_probability_error"] = probability_error
    payload = (json.dumps(bundle, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        staged = Path(handle.name)
    try:
        staged.write_bytes(payload)
        os.link(staged, destination)
    finally:
        staged.unlink(missing_ok=True)
    return {k: v for k, v in bundle.items() if k not in ("circuit", "input_state")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Exporta el circuito fotónico semanal sin conexión.")
    parser.add_argument("destino", type=Path)
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    parser.add_argument("--huella")
    parser.add_argument("--modos-fisicos", type=int)
    args = parser.parse_args()
    print(json.dumps(export_week(args.data, args.destino, args.huella, physical_modes=args.modos_fisicos),
                     indent=2))
