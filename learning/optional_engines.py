"""Independent local cross-checks, enabled only in the optional lab profile."""

import cmath
import json
from importlib.metadata import version

from engines.quantum.tournament import objective, probabilities, tournament
from learning.lab import snapshot
from learning.league import _fit, _episode


def sdk_tournament():
    import pennylane as qml
    from qiskit import QuantumCircuit, transpile
    from qiskit.circuit.library import DiagonalGate
    from qiskit_aer import AerSimulator

    reference = tournament()["qaoa"]
    gamma, beta = reference["gamma"], reference["beta"]
    energies = [objective(mask) for mask in range(16)]
    phases = [cmath.exp(-1j * gamma * v) for v in energies]
    target = probabilities(energies, 4, gamma, beta)
    circuit = QuantumCircuit(4)
    circuit.h(range(4))
    circuit.append(DiagonalGate(phases), range(4))
    circuit.rx(2 * beta, range(4))
    circuit.save_statevector()
    aer = AerSimulator(method="statevector", max_parallel_threads=1)
    compiled = transpile(circuit, aer, optimization_level=0, seed_transpiler=17)
    aer_probs = aer.run(compiled).result().get_statevector().probabilities()

    @qml.qnode(qml.device("default.qubit", wires=4))
    def pennylane_circuit():
        for wire in range(4):
            qml.Hadamard(wires=wire)
        qml.DiagonalQubitUnitary(phases, wires=range(4))
        for wire in range(4):
            qml.RX(2 * beta, wires=wire)
        return qml.probs(wires=range(4))

    penny_probs = pennylane_circuit()
    errors = {
        name: max(abs(float(a) - b) for a, b in zip(distribution, target, strict=True))
        for name, distribution in [("aer", aer_probs), ("pennylane", penny_probs)]
    }
    if max(errors.values()) > 1e-10:
        raise ArithmeticError("Discrepancia entre simuladores cuánticos")
    return {
        "max_probability_difference": errors,
        "at_gamma": gamma,
        "at_beta": beta,
        "classical_simulators": 3,
        "physical_qubits_used": 0,
    }


def river_experiment():
    from river import linear_model, optim

    rows = snapshot()
    model = linear_model.LogisticRegression(
        optimizer=optim.SGD(0.05), intercept_lr=0.05
    )
    # Reserve 100 last labels for a frozen-model evaluation, never use them for fitting.
    boundary = len(rows) - 100
    errors = []
    trained = 0
    previous_x = None
    previous_price = None
    previous_p = None
    for i, (_, price) in enumerate(rows):
        x = {"return_pct": 0.0}
        if previous_x is not None:
            target = price > previous_price
            x["return_pct"] = max(-3.0, min(3.0, 100.0 * (price / previous_price - 1)))
            if i < boundary:
                model.learn_one(previous_x, target)
                trained += 1
            else:
                errors.append((previous_p - int(target)) ** 2)
        previous_p = model.predict_proba_one(x)[True]
        previous_price, previous_x = price, x
    return {
        "trained_labels": trained,
        "held_out_labels": len(errors),
        "frozen_after": rows[boundary - 1][0],
        "holdout_brier": sum(errors) / len(errors),
        "neutral_brier": 0.25,
        "weights": dict(model.weights),
        "intercept": model.intercept,
    }


def main():
    print(
        json.dumps(
            {
                "versions": {
                    p: version(p)
                    for p in ("river", "qiskit", "qiskit-aer", "pennylane", "optuna")
                },
                "river": river_experiment(),
                "quantum": sdk_tournament(),
                "optuna": tune_rl(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def tune_rl():
    import optuna

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    prices = [p for _, p in snapshot()]
    fixed = {"risk": 0.5, "discount": 0.90, "epsilon": 0.23}

    def objective(trial):
        params = dict(
            fixed,
            threshold=trial.suggest_float("threshold", 0.0002, 0.003),
            alpha=trial.suggest_float("alpha", 0.05, 0.3),
        )
        q = _fit(prices[:300], params, 41)
        validation = _episode(prices[300:400], params, q)
        return validation["net_return"] - validation["max_drawdown"]

    study = optuna.create_study(
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=271, n_startup_trials=4),
    )
    study.optimize(objective, n_trials=8, n_jobs=1)
    params = dict(fixed, **study.best_params)
    frozen = _fit(prices[:300], params, 41)
    return {
        "selected_trial": study.best_trial.number,
        "trials": [
            {"id": t.number, "parameters": t.params, "score": t.value}
            for t in study.trials
        ],
        "holdout": _episode(prices[400:], params, frozen),
        "promotion": "bloqueada",
    }


if __name__ == "__main__":
    main()
