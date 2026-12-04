"""Single-step financial forecasts from a trainable recurrent statevector simulator."""
import hashlib

import numpy as np

from .contracts import utc
from .quantum import QuantumLSTMFeatures, _finite_array, _integer


class TrainableQuantumLSTM(QuantumLSTMFeatures):
    """Fit the four variational circuits and the linear readout on mature labels.

    Each SPSA perturbation evaluates the entire recurrent trajectory, including
    dependence on earlier hidden states. Ridge variable projection solves the
    output layer for those exact gate parameters. No physical QPU is contacted.
    """

    def fit(self, X, targets, *, observed_at, labels_at, as_of, epochs=8, alpha=1e-3):
        X = _finite_array(X, 2, "X")
        targets = _finite_array(targets, 1, "targets")
        cutoff = utc(as_of)
        observed = [utc(t) for t in observed_at]
        matured = [utc(t) for t in labels_at]
        if len(X) < 3 or len(X) != len(targets) or len(observed) != len(X) or len(matured) != len(X):
            raise ValueError("features, labels and timestamps must align")
        if any(a >= b for a, b in zip(observed, observed[1:])) or any(
            t >= m or m > cutoff for t, m in zip(observed, matured)
        ):
            raise ValueError("training requires ordered observations and matured future labels")
        epochs = _integer(epochs, "epochs", 1, 200)
        if not np.isfinite(alpha) or alpha <= 0:
            raise ValueError("alpha must be positive")
        rng = np.random.default_rng(self.seed)

        def evaluate(parameters):
            self.parameters = parameters
            self.fit_readout(X, targets, alpha=alpha)
            fitted = self.predict(X)
            objective = (np.sum((fitted - targets) ** 2) + alpha * np.sum(self.readout[1:] ** 2)) / len(X)
            return float(objective), self.readout.copy()

        params = self.parameters.copy()
        loss, head = evaluate(params)
        self.losses = [loss]
        for epoch in range(epochs):
            delta = rng.choice([-1.0, 1.0], size=params.shape)
            radius = .14 / (epoch + 1) ** .101
            plus, _ = evaluate(params + radius * delta)
            minus, _ = evaluate(params - radius * delta)
            gradient = (plus - minus) * delta / (2 * radius)
            norm = np.linalg.norm(gradient)
            if norm:
                direction = gradient / norm
                for damping in (1., .25, .0625):
                    candidate = params - (.4 * damping / (epoch + 1) ** .602) * direction
                    next_loss, next_head = evaluate(candidate)
                    if next_loss < loss:
                        params, loss, head = candidate, next_loss, next_head
                        break
            self.losses.append(loss)
        self.parameters = params
        self.readout = head
        self.transform(X, reset=True)
        self.cutoff = cutoff.isoformat()
        return self

    def checkpoint(self):
        if self.readout is None or not hasattr(self, "cutoff"):
            raise RuntimeError("no fitted QLSTM")
        return {"version": 1, "n_qubits": self.n_qubits, "layers": self.layers,
                "hidden_size": self.hidden_size, "seed": self.seed, "cutoff": self.cutoff,
                **{name: getattr(self, name).tolist() for name in
                   ("parameters", "readout", "projection", "hidden", "cell")}}

    @classmethod
    def restore(cls, checkpoint):
        if checkpoint.get("version") != 1:
            raise ValueError("unsupported QLSTM checkpoint")
        model = cls(checkpoint["n_qubits"], checkpoint["layers"],
                    hidden_size=checkpoint["hidden_size"], seed=checkpoint["seed"])
        shapes = {"parameters": model.parameters.shape, "readout": (model.hidden_size + 1,),
                  "hidden": (model.hidden_size,), "cell": (model.hidden_size,)}
        for name, shape in shapes.items():
            value = _finite_array(checkpoint[name], len(shape), name)
            if value.shape != shape:
                raise ValueError(f"invalid {name} shape")
            setattr(model, name, value.copy())
        projection = _finite_array(checkpoint["projection"], 2, "projection")
        if projection.shape[1] != model.n_qubits or projection.shape[0] <= model.hidden_size:
            raise ValueError("invalid input projection")
        model.projection = projection.copy()
        model.cutoff = utc(checkpoint["cutoff"]).isoformat()
        return model


def forecast_next_return(closes, timestamps, as_of, *, epochs=4, seed=7):
    prices = _finite_array(closes, 1, "closes")
    times = [utc(t) for t in timestamps]
    cutoff = utc(as_of)
    if len(prices) != len(times) or np.any(prices <= 0) or any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError("positive closes must have aligned increasing UTC dates")
    count = sum(t <= cutoff for t in times)
    if count < 8:
        raise ValueError("at least eight closed observations required")
    returns = np.diff(np.log(prices[:count]))
    # Scale exclusively from features used to train. Preserve original units on output.
    scale = max(float(np.std(returns[:-1])), 1e-8)
    model = TrainableQuantumLSTM(n_qubits=2, seed=seed)
    model.fit((returns[:-1] / scale)[:, None], returns[1:] / scale,
              observed_at=times[1:count-1], labels_at=times[2:count], as_of=cutoff, epochs=epochs)
    forecast = model.predict([[returns[-1] / scale]], reset=False)[0] * scale
    return {"method": "variational_qlstm", "backend": "numpy_statevector_cpu",
            "model_sha256": hashlib.sha256(model.parameters.tobytes() + model.readout.tobytes()).hexdigest(),
            "observed_at": times[count-1].isoformat(), "last_label_at": times[count-1].isoformat(),
            "training_examples": count - 2, "training_objective_before": model.losses[0],
            "training_objective_after": model.losses[-1], "next_log_return": float(forecast),
            "execution_authorized": False}
