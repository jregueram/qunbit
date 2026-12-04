"""Optional SDK adapters and explicit provider availability.

No account is created, no cloud job submitted and no real broker order is sent.
External providers without a configured verified implementation remain contracts.
"""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import importlib.util
import json
import math
from pathlib import Path
import re
import time
from typing import Callable
from urllib.parse import urlparse
from urllib.request import url2pathname

from .governance import CostGuardian


PROVIDERS = {
    "numpy_statevector": {"package": "numpy", "kind": "local_simulator", "adapter": "quantum.py", "connection_required": False},
    "qiskit_aer": {"package": "qiskit_aer", "kind": "local_simulator", "adapter": "aer_sample_qasm", "connection_required": False},
    "pennylane": {"package": "pennylane", "kind": "local_simulator", "adapter": "pennylane_expectations", "connection_required": False},
    "ibm_quantum": {"package": "qiskit_ibm_runtime", "kind": "physical_qpu", "adapter": None, "connection_required": True},
    "dwave_ocean_leap": {"package": "dwave", "kind": "annealing_qpu", "adapter": None, "connection_required": True},
    "rigetti": {"package": "pyquil", "kind": "physical_qpu", "adapter": None, "connection_required": True},
    "quantinuum": {"package": "pytket", "kind": "physical_qpu", "adapter": None, "connection_required": True},
    "pasqal": {"package": "pulser", "kind": "analog_qpu", "adapter": None, "connection_required": True},
    "iqm_resonance": {"package": "iqm", "kind": "physical_qpu", "adapter": None, "connection_required": True},
    "open_quantum": {"package": None, "kind": "physical_qpu_gateway", "adapter": None, "connection_required": True},
    "quandela_cloud": {"package": "perceval", "kind": "photonic_qpu", "adapter": None, "connection_required": True},
    "quafu_sqc": {"package": "requests", "kind": "physical_qpu", "adapter": None, "connection_required": True},
    "quafu_classic": {"package": "requests", "kind": "authenticated_catalog", "adapter": None, "connection_required": True},
    "ibkr": {"package": "ibapi", "kind": "broker_contract", "adapter": None, "connection_required": True},
    "dukascopy": {"package": None, "kind": "broker_contract", "adapter": None, "connection_required": True},
    "oanda": {"package": None, "kind": "broker_contract", "adapter": None, "connection_required": True},
    "swissquote": {"package": None, "kind": "broker_contract", "adapter": None, "connection_required": True},
    "mt5": {"package": "MetaTrader5", "kind": "broker_contract", "adapter": None, "connection_required": True},
    "nautilus": {"package": "nautilus_trader", "kind": "engine_contract", "adapter": None, "connection_required": False},
    "lean": {"package": None, "kind": "audit_engine_contract", "adapter": None, "connection_required": False},
    "vectorbt": {"package": "vectorbt", "kind": "exploration_contract", "adapter": None, "connection_required": False},
    "postgresql_pgvector": {"package": "psycopg", "kind": "storage_contract", "adapter": None, "connection_required": True},
    "duckdb": {"package": "duckdb", "kind": "optional_storage", "adapter": "data.duckdb_query_parquet", "connection_required": False},
    "mlflow": {"package": "mlflow", "kind": "optional_registry", "adapter": "mlflow_log_run", "connection_required": False},
    "ollama": {"package": None, "kind": "llm_contract", "adapter": None, "connection_required": True},
    "llama_cpp": {"package": "llama_cpp", "kind": "llm_contract", "adapter": None, "connection_required": False},
    "groq": {"package": "groq", "kind": "llm_contract", "adapter": None, "connection_required": True},
    "gemini": {"package": "google.genai", "kind": "llm_contract", "adapter": None, "connection_required": True},
    "openrouter": {"package": None, "kind": "llm_contract", "adapter": None, "connection_required": True},
    "xgboost": {"package": "xgboost", "kind": "optional_ml", "adapter": "models.make_model", "connection_required": False},
    "lightgbm": {"package": "lightgbm", "kind": "optional_ml", "adapter": "models.make_model", "connection_required": False},
    "pytorch": {"package": "torch", "kind": "optional_deep_learning", "adapter": "models.build_torch_sequence_model", "connection_required": False},
    "stable_baselines3": {"package": "stable_baselines3", "kind": "optional_rl", "adapter": "models.make_rl_agent", "connection_required": False},
    "finrl": {"package": "finrl", "kind": "rl_environment_contract", "adapter": None, "connection_required": False},
    "river": {"package": "river", "kind": "online_learning_contract", "adapter": None, "connection_required": False},
    "finbert": {"package": "transformers", "kind": "sentiment_contract", "adapter": None, "connection_required": False},
    "bge_embeddings": {"package": "sentence_transformers", "kind": "embedding_contract", "adapter": None, "connection_required": False},
    "langgraph": {"package": "langgraph", "kind": "orchestration_contract", "adapter": None, "connection_required": False},
    "litellm": {"package": "litellm", "kind": "llm_router_contract", "adapter": None, "connection_required": False},
    "optuna": {"package": "optuna", "kind": "search_contract", "adapter": None, "connection_required": False},
    "ortools": {"package": "ortools", "kind": "solver_contract", "adapter": None, "connection_required": False},
}


# These are preserved ORIGINAL implementations, not active adapters of this
# standalone package. Paths refer to the immutable user-supplied beta.4 archive.
ORIGINAL_IMPLEMENTATIONS = {
    "ibm_quantum": (("engines/quantum/ibm_provider.py", "engines/quantum/physical.py"), "circuit compilation, quota, submission and receipt polling"),
    "dwave_ocean_leap": (("engines/quantum/dwave_bqm.py",), "QUBO/BQM export, Ocean construction and sample review; no physical submission adapter"),
    "iqm_resonance": (("engines/quantum/iqm_free.py",), "readiness, bounded SDK worker, submission and polling"),
    "open_quantum": (("engines/quantum/open_quantum.py",), "account, credit and quote checks, submission and polling"),
    "quandela_cloud": (("engines/quantum/quandela_cloud.py", "engines/quantum/quandela_photonic.py", "engines/quantum/belenos_worker.py", "engines/quantum/belenos_budget.py"), "cloud readiness, photonic compilation and Belenos worker with budget ledger"),
    "quafu_sqc": (("engines/quantum/quafu_sqc.py",), "authenticated SQC readiness, submission and polling"),
    "quafu_classic": (("engines/quantum/quafu_classic.py",), "authenticated backend catalogue only; separate credential from SQC; no physical submission"),
    "ibkr": (("brokers/ibkr/quotes.py",), "quote adapter only; not evidence of a funded broker account"),
    "dukascopy": (("brokers/dukascopy/history.py",), "historical data adapter"),
    "oanda": (("brokers/oanda/practice.py",), "practice-account adapter; not live trading"),
    "mt5": (("brokers/mt5/quotes.py",), "quote adapter"),
    "nautilus": (("engines/classical/validation.py",), "optional historical reference cross-check"),
    "vectorbt": (("engines/classical/validation.py",), "optional historical reference cross-check"),
    "river": (("learning/optional_engines.py",), "optional causal logistic-learning experiment"),
    "optuna": (("learning/optional_engines.py",), "optional eight-trial tabular-RL tuning experiment"),
    "mlflow": (("learning/mlflow_local.py",), "local historical tracking, inspection and weight restoration"),
    "llama_cpp": (("engines/inference/router.py", "engines/inference/gguf_cli.py"), "bounded local inference and reviewed GGUF command adapter"),
    "qiskit_aer": (("learning/optional_engines.py",), "local QAOA probability cross-check"),
    "pennylane": (("learning/optional_engines.py",), "local QAOA probability cross-check"),
}


HOST_PROVIDERS = {
    "ibm_quantum": "IBM Quantum", "iqm_resonance": "IQM Resonance",
    "open_quantum": "Open Quantum", "quandela_cloud": "Quandela Cloud",
    "quafu_sqc": "Quafu-SQC", "quafu_classic": "Quafu clásico",
    "dwave_ocean_leap": "D-Wave Leap", "rigetti": "Rigetti",
    "quantinuum": "Quantinuum", "pasqal": "Pasqal", "qiskit_aer": "Qiskit Aer",
    "pennylane": "PennyLane",
}


def provider_status(*, host_snapshot=None, now=None) -> dict:
    """Optionally include evidence supplied by the trusted authenticated host."""
    result = {}
    manifest_path = Path(__file__).with_name("resources") / "original_manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        original_paths = {entry["path"] for entry in manifest.get("files", [])}
    except (OSError, ValueError, KeyError, TypeError):
        original_paths = set()
    for name, metadata in PROVIDERS.items():
        package = metadata["package"]
        try:
            installed = bool(package and importlib.util.find_spec(package))
        except (ValueError, ModuleNotFoundError):
            installed = False
        paths, scope = ORIGINAL_IMPLEMENTATIONS.get(name, ((), None))
        preserved = bool(paths) and all(path in original_paths for path in paths)
        result[name] = {**metadata, "dependency_installed": installed,
                        "status": "contract_only" if metadata["adapter"] is None else "available_dependency" if installed else "missing_dependency",
                        "adapter_implemented": metadata["adapter"] is not None,
                        "external_connection_verified": False, "qpu_execution_tested": False,
                        "optional_backend_execution_verified": False,
                        "trained_model_supplied": False,
                        "original_implementation_preserved": preserved,
                        "original_source_paths": list(paths),
                        "original_implementation_scope": scope,
                        "original_adapter_loaded": False,
                        "verification_scope": "current standalone extension; historical original reports are separate evidence"}
    if host_snapshot is not None:
        now = time.time() if now is None else now
        if host_snapshot.get("schema") != "qunbit.quantum.orchestration.v1":
            raise ValueError("Unexpected host orchestration schema")
        if not 0 <= now - host_snapshot["as_of"] <= 120:
            return result
        observed = {row["provider"]: row for row in host_snapshot["inventory"]}
        op = host_snapshot.get("opportunity") or {}
        receipts = {}
        if op and op["created"] <= now < op["expires"]:
            receipts = {r["provider"]: r for r in op["hardware_receipts"]
                        if r["received"] <= now < r["expires"]}
        for key, name in HOST_PROVIDERS.items():
            row = observed.get(name)
            if row:
                receipt = receipts.get(name)
                result[key]["host_evidence"] = {
                    "as_of": host_snapshot["as_of"], "adapter": row["adapter"],
                    "sdk_in_host_environment": row["runtime_package_files"],
                    "current_physical_job": receipt["job_id"] if receipt else None,
                    "input_hash": op["input_hash"] if receipt else None,
                    "expires": receipt["expires"] if receipt else None,
                }
    return result


def aer_sample_qasm(qasm: str, shots: int = 1024, seed: int = 0, noisy_bitflip: float = 0.0) -> dict:
    """QASM2 circuits on local Aer only. Optional simple symmetric measurement noise."""
    if not isinstance(shots, int) or isinstance(shots, bool) or not 1 <= shots <= 100000 or not math.isfinite(noisy_bitflip) or not 0 <= noisy_bitflip < 0.5:
        raise ValueError("Invalid shots or noise level")
    if not isinstance(qasm, str) or not 1 <= len(qasm) <= 100000:
        raise ValueError("QASM text is missing or exceeds the local parser limit")
    # QASM include paths may trigger filesystem reads. Only the standard gate
    # library is accepted, and register size is bounded before parsing.
    cleaned = re.sub(r"/\*.*?\*/|//[^\n]*", "", qasm, flags=re.S)
    includes = re.findall(r'\binclude\s+"([^"\n]+)"', cleaned)
    if any(path != "qelib1.inc" for path in includes):
        raise PermissionError("Only the bundled qelib1.inc include is permitted")
    registers = re.findall(r"\bqreg\s+[A-Za-z_][A-Za-z0-9_]*\s*\[\s*(\d+)\s*\]", cleaned)
    if not registers or sum(int(size) for size in registers) > 16:
        raise ValueError("Local QASM2 circuits require one to 16 total qubits")
    try:
        from qiskit import QuantumCircuit, transpile
        from qiskit_aer import AerSimulator
        from qiskit_aer.noise import NoiseModel, ReadoutError
    except ImportError as exc:
        raise RuntimeError("Install qunbit-extension[quantum] for local Aer") from exc
    circuit = QuantumCircuit.from_qasm_str(qasm)
    if circuit.num_qubits > 16 or circuit.size() > 10000:
        raise ValueError("Local simulation resource limit exceeded")
    noise = NoiseModel()
    if noisy_bitflip:
        p = noisy_bitflip
        noise.add_all_qubit_readout_error(ReadoutError([[1 - p, p], [p, 1 - p]]))
    backend = AerSimulator(noise_model=noise)
    compiled = transpile(circuit, backend, optimization_level=1, seed_transpiler=seed)
    start = time.perf_counter()
    result = backend.run(compiled, shots=shots, seed_simulator=seed).result()
    return {"counts": result.get_counts(), "backend": "local_aer", "physical_qpu": False, "elapsed_seconds": time.perf_counter() - start, "circuit_depth": compiled.depth()}


def pennylane_expectations(features: list[float], angles: list[float]) -> list[float]:
    try:
        import pennylane as qml
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("Install qunbit-extension[quantum] for PennyLane") from exc
    n = len(features)
    if not 1 <= n <= 12 or len(angles) != n or not np.isfinite(features).all() or not np.isfinite(angles).all():
        raise ValueError("Finite matching features/angles for 1..12 qubits required")
    device = qml.device("default.qubit", wires=n)

    @qml.qnode(device)
    def circuit():
        for i in range(n):
            qml.RY(features[i], wires=i)
            qml.RZ(angles[i], wires=i)
        for i in range(n - 1):
            qml.CNOT(wires=[i, i + 1])
        return [qml.expval(qml.PauliZ(i)) for i in range(n)]

    return [float(x) for x in circuit()]


def mlflow_log_run(tracking_uri: str, name: str, parameters: dict, metrics: dict):
    """Optional local-file MLflow logging; remote URIs deliberately require host integration."""
    if _contains_secrets(parameters):
        raise PermissionError("Secret-bearing parameters must not be logged")
    parsed = urlparse(tracking_uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost") or parsed.query or parsed.fragment:
        raise ValueError("Standalone extension supports only explicit local file MLflow URI")
    path = Path(url2pathname(parsed.path))
    if not path.is_absolute() or path.as_posix().startswith("//"):
        raise ValueError("MLflow tracking requires an absolute local path")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in metrics.values()):
        raise ValueError("MLflow metrics must be finite numeric values")
    try:
        import mlflow
    except ImportError as exc:
        raise RuntimeError("Install qunbit-extension[tracking] for MLflow") from exc
    mlflow.set_tracking_uri(tracking_uri)
    with mlflow.start_run(run_name=name) as run:
        mlflow.log_params(parameters)
        mlflow.log_metrics(metrics)
        return {"run_id": run.info.run_id, "tracking_uri": tracking_uri}


@dataclass
class ProviderCandidate:
    name: str
    function: Callable
    estimate: dict
    quality_score: float
    expected_latency: float
    timeout_seconds: float = 30.0

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name or not callable(self.function) or not isinstance(self.estimate, dict):
            raise ValueError("Provider requires a name, trusted callable and estimate mapping")
        if not math.isfinite(self.quality_score) or not 0 <= self.quality_score <= 1:
            raise ValueError("Provider quality_score must lie in [0,1]")
        if not math.isfinite(self.expected_latency) or self.expected_latency < 0 or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Provider latency must be nonnegative and timeout positive")


def _contains_secrets(value, depth=0) -> bool:
    """Best-effort preflight; classification remains the trusted host's duty."""
    if depth > 30:
        return True
    if isinstance(value, dict):
        names = {"apikey", "apitoken", "password", "passwd", "secret", "credentials",
                 "authorization", "privatekey", "accesstoken", "refreshtoken"}
        return any(re.sub(r"[^a-z]", "", str(key).lower()) in names or _contains_secrets(child, depth + 1)
                   for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_secrets(child, depth + 1) for child in value)
    if isinstance(value, str):
        return bool(re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bBearer\s+[A-Za-z0-9._\-]{8,}|\bsk-[A-Za-z0-9_\-]{12,}", value, re.I))
    return False


def run_with_fallback(candidates: list[ProviderCandidate], payload, guardian: CostGuardian | None = None,
                       *, data_classification: str = "private", allow_remote: bool = False) -> dict:
    """Sequential routing of TRUSTED callables, with privacy and cost preflight.

    Remote calls require explicit opt-in, public data and verified zero-cost quota
    under the default policy. Secret-bearing payloads are never passed to a
    provider. Estimates and classification must come from the trusted host.
    Timeouts discard results after return; this does not forcibly kill a process
    or contain side effects inside an arbitrary Python callable.
    """
    policy = guardian or CostGuardian()
    attempts = []
    if data_classification not in {"public", "private", "secret"} or not isinstance(allow_remote, bool):
        raise ValueError("Explicit public/private/secret classification and boolean remote permission required")
    if data_classification == "secret" or _contains_secrets(payload):
        return {"provider_used": None, "result": None, "attempts": [], "status": "abstain",
                "reason": "secret_payload_blocked"}
    if any(not isinstance(candidate, ProviderCandidate) for candidate in candidates):
        raise ValueError("All candidates must have a validated ProviderCandidate contract")
    for candidate in sorted(candidates, key=lambda x: (-x.quality_score, x.expected_latency)):
        start = time.perf_counter()
        try:
            policy.authorize(candidate.estimate)
            if candidate.estimate.get("remote", False) and (not allow_remote or data_classification != "public"):
                raise PermissionError("Remote routing is blocked for private data or without host opt-in")
            result = candidate.function(deepcopy(payload))
            if time.perf_counter() - start > candidate.timeout_seconds:
                raise TimeoutError("Provider result exceeded its declared timeout")
            if result is None:
                raise ValueError("Provider returned no result")
            attempts.append({"provider": candidate.name, "status": "success", "elapsed_seconds": time.perf_counter() - start})
            return {"provider_used": candidate.name, "result": result, "attempts": attempts, "fallback_used": len(attempts) > 1,
                    "privacy_classification": data_classification, "timeout_enforcement": "discard_after_return"}
        except Exception as exc:
            attempts.append({"provider": candidate.name, "status": "failed", "error_type": type(exc).__name__, "elapsed_seconds": time.perf_counter() - start})
    return {"provider_used": None, "result": None, "attempts": attempts, "status": "abstain"}

