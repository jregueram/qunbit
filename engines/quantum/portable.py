"""Export an offline weekly hardware experiment for a gate-based research allocation."""

import argparse
import hashlib
import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from engines.quantum.free_pool import readonly, weekly_proposal
from engines.quantum.ibm_provider import SHOTS, build_circuit


def weekly_qasm(spec):
    """Validate the three-qubit logical measurement and its ideal distribution after serialization."""
    from qiskit import qasm2, transpile
    from qiskit.quantum_info import Statevector

    if len(spec["energies"]) != 8 or not all(
        type(v) in (float, int) and math.isfinite(v)
        for v in (
            *spec["energies"],
            *spec["probabilities"],
            spec["beta"],
            spec["gamma"],
        )
    ):
        raise ValueError("Se requieren ocho energías y parámetros finitos.")
    circuit = transpile(
        build_circuit(spec),
        basis_gates=["u3", "cx"],
        optimization_level=1,
        seed_transpiler=19,
    )
    qasm = qasm2.dumps(circuit).encode("ascii")
    restored = qasm2.loads(qasm.decode("ascii"))
    mapping = [
        (restored.find_bit(op.qubits[0]).index, restored.find_bit(op.clbits[0]).index)
        for op in restored.data
        if op.operation.name == "measure"
    ]
    if sorted(mapping) != list(enumerate(range(3))):
        raise ValueError("Se alteró el orden de lectura de los tres cúbits.")
    observed = Statevector.from_instruction(
        restored.remove_final_measurements(inplace=False)
    ).probabilities()
    if not all(
        math.isclose(p, target, rel_tol=0, abs_tol=1e-10)
        for p, target in zip(observed, spec["probabilities"], strict=True)
    ):
        raise ValueError(
            "El circuito exportado no reproduce la distribución ideal de la propuesta."
        )
    return qasm, circuit


def export_week(directory, destination, key=None):
    """Write the logical circuit and execution contract, never the wallet or a grant request."""
    with closing(readonly(directory / "qpu-evidence.sqlite3")) as db:
        db.row_factory = sqlite3.Row
        if key is None:
            row = db.execute(
                "SELECT * FROM strategic_proposals ORDER BY week_end DESC LIMIT 1"
            ).fetchone()
        else:
            row = db.execute(
                "SELECT * FROM strategic_proposals WHERE input_hash=?", (key,)
            ).fetchone()
        if row is None:
            raise ValueError("No hay una propuesta semanal con esa referencia.")
        plan = weekly_proposal(row)
    qasm, circuit = weekly_qasm(plan.spec)
    receipt = {
        "format": "OpenQASM 2.0",
        "proposal_sha256": plan.key,
        "circuit_sha256": hashlib.sha256(qasm).hexdigest(),
        "qubits": 3,
        "shots_requested": SHOTS,
        "counts_bit_order": "c2c1c0",
        "cx_before_device_mapping": circuit.count_ops().get("cx", 0),
        "depth_before_device_mapping": circuit.depth(),
    }
    # Publish both files together. Refuse an existing destination, including in a concurrent run.
    with NamedTemporaryFile(dir=destination.parent, delete=False) as handle:
        temp = Path(handle.name)
    try:
        with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
            for name, contents in (
                ("circuit.qasm", qasm),
                ("manifest.json", json.dumps(receipt, sort_keys=True, indent=2)),
            ):
                entry = ZipInfo(name)
                entry.create_system = 3
                entry.external_attr = 0o600 << 16
                archive.writestr(entry, contents, compress_type=ZIP_DEFLATED)
        os.link(temp, destination)
    finally:
        temp.unlink(missing_ok=True)
    return receipt


def main():
    parser = argparse.ArgumentParser(
        description="Exporta el circuito semanal para un centro con tiempo asignado."
    )
    parser.add_argument("destino", type=Path)
    parser.add_argument("--data", type=Path, default=Path("data/qunbit-v02"))
    parser.add_argument(
        "--huella",
        help="Huella de una propuesta concreta. Por defecto se usa la última.",
    )
    args = parser.parse_args()
    print(json.dumps(export_week(args.data, args.destino, args.huella), indent=2))


if __name__ == "__main__":
    main()
