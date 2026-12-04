"""Real model factories and causal, delayed-label online learning.

Factories return UNTRAINED objects. Optional backends are imported only when
requested and missing packages produce explicit errors. JSON persistence for
the online learner never loads pickle or executable content.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import importlib
import importlib.util
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import (RandomForestClassifier, RandomForestRegressor,
                               VotingClassifier, VotingRegressor, IsolationForest)
from sklearn.linear_model import (LogisticRegression, Ridge, RidgeClassifier,
                                  SGDClassifier, SGDRegressor)
from sklearn.neural_network import MLPClassifier, MLPRegressor
from sklearn.cluster import KMeans, DBSCAN
from sklearn.mixture import GaussianMixture
from sklearn.preprocessing import StandardScaler
from sklearn.pipeline import make_pipeline
from sklearn.model_selection import TimeSeriesSplit
from sklearn.calibration import CalibratedClassifierCV
from sklearn.utils.validation import check_is_fitted


class OptionalDependencyError(ImportError):
    pass


def _optional(package):
    try:
        return importlib.import_module(package)
    except ImportError as error:
        raise OptionalDependencyError(
            f"Optional backend '{package}' is unavailable. Install its explicit dependency "
            "in your chosen environment before requesting this model; no fallback is substituted.") from error


def make_model(name: str, task: str = "classification", **kwargs):
    """Construct an untrained estimator; no data download/training is implied.

    Available names: logistic, ridge, random_forest, mlp, sgd, kmeans, dbscan,
    gaussian_mixture, isolation_forest, xgboost, lightgbm, lstm, transformer.
    Scaling for linear/neural estimators is fitted inside their sklearn Pipeline.
    Chronological train/test splitting remains the caller's responsibility.
    """
    aliases = {"rf": "random_forest", "logistic_regression": "logistic", "xgb": "xgboost",
               "lgbm": "lightgbm", "torch_lstm": "lstm", "torch_transformer": "transformer"}
    name = aliases.get(name.lower(), name.lower())
    if task not in {"classification", "regression", "clustering", "anomaly"}:
        raise ValueError("task must be classification, regression, clustering or anomaly")
    if name in {"lstm", "transformer"}:
        return build_torch_sequence_model(name, **kwargs)
    if name in {"kmeans", "dbscan", "gaussian_mixture"}:
        if task != "clustering":
            raise ValueError(f"{name} requires task='clustering'")
        if name == "kmeans":
            options = {"n_clusters": 3, "n_init": 10, "random_state": 0} | kwargs
            return make_pipeline(StandardScaler(), KMeans(**options))
        if name == "dbscan":
            return make_pipeline(StandardScaler(), DBSCAN(**kwargs))
        return make_pipeline(StandardScaler(), GaussianMixture(**({"n_components": 3, "random_state": 0} | kwargs)))
    if name == "isolation_forest":
        if task != "anomaly":
            raise ValueError("isolation_forest requires task='anomaly'")
        return IsolationForest(**({"n_estimators": 100, "random_state": 0, "n_jobs": 1} | kwargs))
    if task not in {"classification", "regression"}:
        raise ValueError(f"{name} does not implement task={task!r}")
    classification = task == "classification"
    if name == "logistic":
        if not classification:
            raise ValueError("logistic is a classification model")
        return make_pipeline(StandardScaler(), LogisticRegression(**({"max_iter": 500, "random_state": 0} | kwargs)))
    if name == "ridge":
        return make_pipeline(StandardScaler(), (RidgeClassifier if classification else Ridge)(**kwargs))
    if name == "random_forest":
        options = {"n_estimators": 100, "max_depth": 8, "min_samples_leaf": 3,
                   "n_jobs": 1, "random_state": 0} | kwargs
        return (RandomForestClassifier if classification else RandomForestRegressor)(**options)
    if name == "mlp":
        options = {"hidden_layer_sizes": (32, 16), "max_iter": 300,
                   "shuffle": False, "random_state": 0, "early_stopping": False} | kwargs
        return make_pipeline(StandardScaler(), (MLPClassifier if classification else MLPRegressor)(**options))
    if name == "sgd":
        options = {"loss": "log_loss" if classification else "squared_error",
                   "shuffle": False, "random_state": 0} | kwargs
        return make_pipeline(StandardScaler(), (SGDClassifier if classification else SGDRegressor)(**options))
    if name == "xgboost":
        backend = _optional("xgboost")
        options = {"n_estimators": 100, "max_depth": 4, "n_jobs": 1, "random_state": 0} | kwargs
        return (backend.XGBClassifier if classification else backend.XGBRegressor)(**options)
    if name == "lightgbm":
        backend = _optional("lightgbm")
        options = {"n_estimators": 100, "max_depth": 6, "n_jobs": 1,
                   "random_state": 0, "verbosity": -1} | kwargs
        return (backend.LGBMClassifier if classification else backend.LGBMRegressor)(**options)
    raise ValueError(f"unsupported model {name!r}")


def make_ensemble(estimators: Mapping[str, Any] | Sequence[tuple[str, Any]],
                   task="classification", voting="soft", weights=None):
    pairs = list(estimators.items()) if isinstance(estimators, Mapping) else list(estimators)
    if len(pairs) < 2 or len({name for name, _ in pairs}) != len(pairs):
        raise ValueError("ensemble requires at least two uniquely named estimators")
    if task == "regression":
        return VotingRegressor(pairs, weights=weights, n_jobs=1)
    if task != "classification" or voting not in {"soft", "hard"}:
        raise ValueError("choose regression or classification with soft/hard voting")
    if voting == "soft" and any(not hasattr(estimator, "predict_proba") for _, estimator in pairs):
        raise ValueError("soft voting requires predict_proba on every member; calibrate first or use hard voting")
    return VotingClassifier(pairs, voting=voting, weights=weights, n_jobs=1)


def make_calibrated_model(estimator, splits=3, method="sigmoid", gap=0):
    """Chronological CV calibration, for inputs already sorted by observation time.

    Labels must also be mature before each split; set gap to cover their horizon.
    This factory cannot infer event times or holding periods from a plain array.
    """
    if method not in {"sigmoid", "isotonic"}:
        raise ValueError("method must be sigmoid or isotonic")
    if not isinstance(splits, int) or isinstance(splits, bool) or splits < 2:
        raise ValueError("splits must be an integer >= 2")
    if not isinstance(gap, int) or isinstance(gap, bool) or gap < 0:
        raise ValueError("gap must be a nonnegative integer")
    return CalibratedClassifierCV(estimator, method=method,
                                  cv=TimeSeriesSplit(n_splits=splits, gap=gap), ensemble=True)


def calibrate_fitted_model(estimator, X_calibration, y_calibration, method="sigmoid"):
    """Calibrate on a caller-supplied later holdout without refitting base model."""
    from sklearn.frozen import FrozenEstimator
    check_is_fitted(estimator)
    if method not in {"sigmoid", "isotonic"}:
        raise ValueError("method must be sigmoid or isotonic")
    calibrated = CalibratedClassifierCV(FrozenEstimator(estimator), method=method)
    return calibrated.fit(X_calibration, y_calibration)


def build_torch_sequence_model(kind, input_size, hidden_size=32, output_size=1,
                                num_layers=1, num_heads=4, max_length=512, dropout=.1):
    """Return a real untrained torch module accepting (batch, time, features).

    Transformer self-attention is causal. Neither model includes an optimizer,
    trained weights, datasets or evidence of useful financial forecasts.
    """
    torch = _optional("torch")
    nn = torch.nn
    if kind not in {"lstm", "transformer"}:
        raise ValueError("sequence kind must be lstm or transformer")
    for label, number in (("input_size", input_size), ("hidden_size", hidden_size),
                           ("output_size", output_size), ("num_layers", num_layers),
                           ("num_heads", num_heads), ("max_length", max_length)):
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise ValueError(f"{label} must be a positive integer")
    if not math.isfinite(dropout) or not 0 <= dropout < 1:
        raise ValueError("dropout must lie in [0, 1)")
    if kind == "transformer" and hidden_size % num_heads:
        raise ValueError("transformer hidden_size must be divisible by num_heads")

    class SequenceModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.qunbit_status = "untrained_optional_backend"
            self.kind = kind
            if kind == "lstm":
                self.encoder = nn.LSTM(input_size, hidden_size, num_layers=num_layers,
                    dropout=dropout if num_layers > 1 else 0., batch_first=True)
            else:
                self.projection = nn.Linear(input_size, hidden_size)
                self.position = nn.Embedding(max_length, hidden_size)
                layer = nn.TransformerEncoderLayer(d_model=hidden_size, nhead=num_heads,
                    dim_feedforward=hidden_size * 4, dropout=dropout, batch_first=True)
                self.encoder = nn.TransformerEncoder(layer, num_layers=num_layers)
            self.head = nn.Linear(hidden_size, output_size)

        def forward(self, sequence):
            if sequence.ndim != 3 or sequence.shape[-1] != input_size or not 1 <= sequence.shape[1] <= max_length:
                raise ValueError("expected (batch, time, input_size) with 1 <= time <= max_length")
            if kind == "lstm":
                encoded, _ = self.encoder(sequence)
            else:
                length = sequence.shape[1]
                positions = torch.arange(length, device=sequence.device)
                embedded = self.projection(sequence) + self.position(positions).unsqueeze(0)
                mask = torch.triu(torch.ones(length, length, dtype=torch.bool, device=sequence.device), diagonal=1)
                encoded = self.encoder(embedded, mask=mask)
            return self.head(encoded[:, -1, :])
    return SequenceModel()


def make_rl_agent(name, env, policy="MlpPolicy", **kwargs):
    """Construct an untrained SB3 PPO/DQN/SAC agent for a caller-provided environment.

    Action-space compatibility is enforced by SB3. No synthetic profit reward,
    market simulator or actual-money execution is fabricated here.
    """
    if env is None:
        raise ValueError("an explicit compatible simulation environment is required")
    name = name.upper()
    if name not in {"PPO", "DQN", "SAC"}:
        raise ValueError("supported RL algorithms are PPO, DQN and SAC")
    backend = _optional("stable_baselines3")
    options = {"verbose": 0, "device": "cpu", "seed": 0} | kwargs
    model = getattr(backend, name)(policy, env, **options)
    model.qunbit_status = "untrained_simulation_only"
    return model


def optional_backends() -> dict:
    return {name: {"installed": importlib.util.find_spec(name) is not None,
                    "training_status": "no_trained_model_supplied"}
            for name in ("xgboost", "lightgbm", "torch", "stable_baselines3")}


def _time(value) -> pd.Timestamp:
    result = pd.Timestamp(value)
    if pd.isna(result) or result.tzinfo is None:
        raise ValueError("event/label times must be valid timezone-aware timestamps")
    return result.tz_convert("UTC")


def _plain(value):
    return value.item() if isinstance(value, np.generic) else value


class DelayedOnlineSGD:
    """Prequential SGD: predict first, queue, supply a mature label, then learn.

    Processing time is monotonic. Labels received before the declared maturity
    are rejected. Evaluation uses the stored prediction made before training on
    that event. A cold model returns prediction=None, not invented accuracy.
    """
    FORMAT_VERSION = 1

    def __init__(self, feature_names: Sequence[str], task="classification", classes=(0, 1),
                   random_state=0, alpha=.0001, eta0=.01):
        names = list(feature_names)
        if not names or len(set(names)) != len(names) or any(not isinstance(x, str) or not x for x in names):
            raise ValueError("feature_names must be nonempty unique strings")
        if task not in {"classification", "regression"}:
            raise ValueError("online task must be classification or regression")
        if not math.isfinite(alpha) or alpha <= 0 or not math.isfinite(eta0) or eta0 <= 0:
            raise ValueError("alpha and eta0 must be positive finite numbers")
        self.feature_names, self.task = names, task
        self.classes = [_plain(x) for x in classes] if task == "classification" else []
        if task == "classification":
            if len(self.classes) < 2 or len(set(self.classes)) != len(self.classes):
                raise ValueError("classification requires at least two distinct classes")
            if not (all(type(x) is int for x in self.classes) or all(type(x) is str for x in self.classes)):
                raise ValueError("classes must contain either all integer or all string labels")
        self.config = {"random_state": random_state, "alpha": alpha, "eta0": eta0}
        common = dict(random_state=random_state, alpha=alpha, eta0=eta0,
                      learning_rate="constant", shuffle=False, average=False)
        self.estimator = SGDClassifier(loss="log_loss", **common) if task == "classification" else SGDRegressor(loss="squared_error", **common)
        self.scaler = StandardScaler()
        self.pending: dict[str, dict] = {}
        self.seen_ids: set[str] = set()
        self.clock: pd.Timestamp | None = None
        self.trained_samples = 0
        self.evaluated_samples = 0
        self.correct = 0
        self.squared_error = 0.
        self.absolute_error = 0.

    @property
    def trained(self):
        return self.trained_samples > 0

    def _advance(self, instant):
        instant = _time(instant)
        if self.clock is not None and instant < self.clock:
            raise ValueError("processing time cannot move backwards; this would leak future model state")
        return instant

    def _features(self, values):
        if isinstance(values, Mapping):
            if set(values) != set(self.feature_names):
                raise ValueError("feature keys must exactly match the model schema")
            values = [values[name] for name in self.feature_names]
        result = np.asarray(values, dtype=float)
        if result.shape != (len(self.feature_names),) or not np.isfinite(result).all():
            raise ValueError("feature vector has wrong dimensions or nonfinite values")
        return result.reshape(1, -1)

    def predict_and_queue(self, event_id: str, features, event_time, maturity_time) -> dict:
        now, maturity = self._advance(event_time), _time(maturity_time)
        if not isinstance(event_id, str) or not event_id or event_id in self.seen_ids:
            raise ValueError("event_id must be a new nonempty string")
        if maturity < now:
            raise ValueError("maturity_time cannot precede event_time")
        x = self._features(features)
        prediction, probabilities = None, None
        if self.trained:
            transformed = self.scaler.transform(x)
            prediction = _plain(self.estimator.predict(transformed)[0])
            if self.task == "classification":
                probabilities = {str(_plain(label)): float(probability)
                    for label, probability in zip(self.estimator.classes_, self.estimator.predict_proba(transformed)[0])}
        record = {"event_id": event_id, "features": x[0].tolist(),
                  "event_time": now.isoformat(), "maturity_time": maturity.isoformat(),
                  "prediction": prediction, "probabilities": probabilities,
                  "label": None, "label_received_at": None}
        self.pending[event_id] = record
        self.seen_ids.add(event_id)
        self.clock = now
        return {key: value for key, value in record.items() if key != "features"} | {
            "trained_at_prediction": self.trained, "training_samples_at_prediction": self.trained_samples}

    def provide_label(self, event_id: str, label, received_at) -> None:
        now = self._advance(received_at)
        if event_id not in self.pending:
            raise ValueError("event is unknown or already consumed")
        record = self.pending[event_id]
        if now < _time(record["maturity_time"]):
            raise ValueError("label is premature for the declared forecast horizon")
        if record["label_received_at"] is not None:
            raise ValueError("label has already been supplied")
        label = _plain(label)
        if self.task == "classification":
            if type(label) is not type(self.classes[0]) or label not in self.classes:
                raise ValueError("label is outside the configured classes")
        else:
            if isinstance(label, bool):
                raise ValueError("regression label must be finite numeric")
            label = float(label)
            if not math.isfinite(label):
                raise ValueError("regression label must be finite numeric")
        record["label"], record["label_received_at"] = label, now.isoformat()
        self.clock = now

    def mature(self, now) -> dict:
        instant = self._advance(now)
        ready = [record for record in self.pending.values()
                 if record["label_received_at"] is not None
                 and _time(record["maturity_time"]) <= instant
                 and _time(record["label_received_at"]) <= instant]
        ready.sort(key=lambda r: (r["label_received_at"], r["event_time"], r["event_id"]))
        for record in ready:
            x = np.asarray(record["features"], dtype=float).reshape(1, -1)
            label = record["label"]
            if self.trained:
                old_mean, old_scale = self.scaler.mean_.copy(), self.scaler.scale_.copy()
                old_coef = self.estimator.coef_.copy()
                self.scaler.partial_fit(x)
                # Preserve the old decision function when the online scaler moves.
                self.estimator.coef_ = old_coef * (self.scaler.scale_ / old_scale)
                correction = old_coef @ ((self.scaler.mean_ - old_mean) / old_scale)
                self.estimator.intercept_ = self.estimator.intercept_ + np.atleast_1d(correction)
            else:
                self.scaler.partial_fit(x)
            transformed = self.scaler.transform(x)
            if self.task == "classification":
                self.estimator.partial_fit(transformed, [label], classes=np.asarray(self.classes))
            else:
                self.estimator.partial_fit(transformed, [label])
            if record["prediction"] is not None:
                self.evaluated_samples += 1
                if self.task == "classification":
                    self.correct += int(record["prediction"] == label)
                else:
                    error = float(record["prediction"]) - float(label)
                    self.squared_error += error ** 2
                    self.absolute_error += abs(error)
            self.trained_samples += 1
            del self.pending[record["event_id"]]
        self.clock = instant
        return {"trained_now": len(ready), "metrics": self.metrics()}

    def metrics(self) -> dict:
        result = {"trained_samples": self.trained_samples, "evaluated_samples": self.evaluated_samples,
                  "pending_samples": len(self.pending), "method": "stored_prequential_predictions"}
        if self.task == "classification":
            result["accuracy"] = None if self.evaluated_samples == 0 else self.correct / self.evaluated_samples
        else:
            result["mse"] = None if self.evaluated_samples == 0 else self.squared_error / self.evaluated_samples
            result["mae"] = None if self.evaluated_samples == 0 else self.absolute_error / self.evaluated_samples
        return result

    def save(self, path: str | Path) -> Path:
        payload = {"format_version": self.FORMAT_VERSION, "sklearn_version": sklearn.__version__,
                   "feature_names": self.feature_names, "task": self.task, "classes": self.classes,
                   "config": self.config, "pending": self.pending, "seen_ids": sorted(self.seen_ids),
                   "clock": None if self.clock is None else self.clock.isoformat(),
                   "trained_samples": self.trained_samples, "evaluated_samples": self.evaluated_samples,
                   "correct": self.correct, "squared_error": self.squared_error,
                   "absolute_error": self.absolute_error, "model": None, "scaler": None}
        if self.trained:
            payload["model"] = {"coef": self.estimator.coef_.tolist(),
                                "intercept": self.estimator.intercept_.tolist(),
                                "t": float(self.estimator.t_), "n_iter": int(self.estimator.n_iter_)}
            payload["scaler"] = {"mean": self.scaler.mean_.tolist(), "var": self.scaler.var_.tolist(),
                                 "scale": self.scaler.scale_.tolist(),
                                 "samples_seen": float(self.scaler.n_samples_seen_)}
        serialized = json.dumps(payload, allow_nan=False, sort_keys=True)
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent,
                                              prefix=destination.name + ".", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        return destination

    @classmethod
    def load(cls, path: str | Path):
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if payload.get("format_version") != cls.FORMAT_VERSION:
            raise ValueError("unsupported online model format")
        if payload.get("sklearn_version") != sklearn.__version__:
            raise ValueError("online checkpoint requires its exact sklearn version; migrate explicitly")
        result = cls(payload["feature_names"], payload["task"], payload["classes"], **payload["config"])
        for name in ("trained_samples", "evaluated_samples", "correct"):
            value = payload[name]
            if not isinstance(value, int) or value < 0:
                raise ValueError("invalid checkpoint counters")
            setattr(result, name, value)
        for name in ("squared_error", "absolute_error"):
            value = float(payload[name])
            if not math.isfinite(value) or value < 0:
                raise ValueError("invalid checkpoint errors")
            setattr(result, name, value)
        result.clock = None if payload["clock"] is None else _time(payload["clock"])
        result.seen_ids = set(payload["seen_ids"])
        result.pending = payload["pending"]
        if not isinstance(result.pending, dict):
            raise ValueError("invalid pending samples")
        for event_id, record in result.pending.items():
            if event_id != record["event_id"] or event_id not in result.seen_ids:
                raise ValueError("invalid pending sample identity")
            result._features(record["features"])
            event, maturity = _time(record["event_time"]), _time(record["maturity_time"])
            if maturity < event or result.clock is None or event > result.clock:
                raise ValueError("invalid pending sample timeline")
            if record["label_received_at"] is not None:
                receipt = _time(record["label_received_at"])
                if not maturity <= receipt <= result.clock:
                    raise ValueError("invalid pending label timeline")
        if result.evaluated_samples > result.trained_samples or result.correct > result.evaluated_samples:
            raise ValueError("inconsistent checkpoint counters")
        if result.trained:
            zeros = np.zeros((1, len(result.feature_names)))
            # Bootstrap backend bookkeeping, then replace all learned numeric state.
            if result.task == "classification":
                result.estimator.partial_fit(zeros, [result.classes[0]], classes=np.asarray(result.classes))
            else:
                result.estimator.partial_fit(zeros, [0.])
            model, scaler = payload["model"], payload["scaler"]
            for source, target in (("coef", "coef_"), ("intercept", "intercept_")):
                values = np.asarray(model[source], dtype=float)
                if values.shape != getattr(result.estimator, target).shape or not np.isfinite(values).all():
                    raise ValueError("invalid model checkpoint dimensions or values")
                setattr(result.estimator, target, values)
            result.estimator.t_ = float(model["t"])
            result.estimator.n_iter_ = int(model["n_iter"])
            if not math.isfinite(result.estimator.t_) or result.estimator.t_ < 1 or result.estimator.n_iter_ < 1:
                raise ValueError("invalid estimator counters")
            result.scaler.partial_fit(zeros)
            for source, target in (("mean", "mean_"), ("var", "var_"), ("scale", "scale_")):
                values = np.asarray(scaler[source], dtype=float)
                if values.shape != (len(result.feature_names),) or not np.isfinite(values).all():
                    raise ValueError("invalid scaler checkpoint")
                setattr(result.scaler, target, values)
            if (result.scaler.scale_ <= 0).any() or (result.scaler.var_ < 0).any():
                raise ValueError("invalid scaler variance or scale")
            result.scaler.n_samples_seen_ = np.float64(scaler["samples_seen"])
            if result.scaler.n_samples_seen_ != result.trained_samples:
                raise ValueError("scaler count differs from training count")
        return result
