"""Adaptador del plan Starter de IQM Resonance. El SDK usa un Python aislado."""

import hashlib
import hmac
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
HOST = "https://resonance.iqm.tech"
PHYSICAL = {"garnet", "emerald"}
MAX_SHOTS = 512
SDK_VERSION = "37.1.0"


class IQMUnavailable(RuntimeError):
    """Failure before submission. No provider job was created."""

    definitely_not_submitted = True


def _token():
    token = os.environ.get("QUNBIT_IQM_TOKEN", "").strip()
    if not token:
        raise IQMUnavailable("Falta el token de la cuenta Starter de IQM.")
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not hmac.compare_digest(digest, os.environ.get("QUNBIT_IQM_STARTER_TOKEN_SHA256", "")):
        raise IQMUnavailable("Confirma el token de la cuenta Starter dedicada y sin saldo de pago.")
    return token


def _backend(value):
    if value not in PHYSICAL:
        raise IQMUnavailable("Selecciona una QPU física Starter admitida, garnet o emerald.")
    return value


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Identificador de IQM inválido.")
    return value


def _shots(value):
    return type(value) is int and 1 <= value <= MAX_SHOTS


def _spec(spec):
    try:
        energies = spec["energies"]
        if not isinstance(energies, (list, tuple)) or len(energies) not in (4, 8):
            raise ValueError
        if not all(
            type(v) in (float, int) and math.isfinite(v) for v in [*energies, spec["gamma"], spec["beta"]]
        ):
            raise ValueError
        clean = {key: spec[key] for key in ("energies", "gamma", "beta")}
        if "valid_until_epoch" in spec:
            until = spec["valid_until_epoch"]
            if type(until) not in (int, float) or not math.isfinite(until):
                raise ValueError
            clean["valid_until_epoch"] = until
        return clean
    except (TypeError, KeyError, ValueError, OverflowError):
        raise IQMUnavailable("IQM requiere energías y ángulos finitos para dos o tres cúbits.") from None


def _interpreter():
    default = ROOT / ".tools" / "qpu-iqm" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python = Path(os.environ.get("QUNBIT_IQM_PYTHON") or default)
    if not python.is_absolute() or not python.is_file():
        raise IQMUnavailable("Falta el entorno Python dedicado de IQM.")
    return python


def _worker_call(request):
    python = _interpreter()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TMP",
            "TEMP",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "LANG",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "QUNBIT_IQM_TOKEN",
            "QUNBIT_IQM_STARTER_TOKEN_SHA256",
            "QUNBIT_IQM_BACKEND",
        }
    }
    if request.get("operation") == "submit":
        env["QUNBIT_IQM_BACKEND"] = _backend(request["backend"])
    try:
        process = subprocess.run(
            [str(python), "-X", "utf8", "-m", "engines.quantum.iqm_free", "--worker"],
            cwd=ROOT,
            env=env,
            input=json.dumps(request, allow_nan=False),
            capture_output=True,
            encoding="utf-8",
            # First import and transpilation on the HP can exceed 90 seconds.
            timeout=30 if request["operation"] == "probe" else 240,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise IQMUnavailable("No se pudo iniciar el entorno Python de IQM.") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("IQM superó el tiempo de respuesta.") from None
    try:
        reply = json.loads(process.stdout)
        if process.returncode == 0:
            return reply["value"]
        if reply.get("preflight") is True:
            raise IQMUnavailable("IQM no pudo preparar el acceso gratuito al procesador seleccionado.")
    except (KeyError, AttributeError, ValueError):
        pass
    raise RuntimeError("IQM no devolvió una confirmación verificable.")


def _ready(name, token):
    return _catalog(name, token, None)[1]


def _catalog(name, token, previous):
    import requests

    try:
        response = requests.get(
            HOST + "/api/v1/quantum-computers",
            headers={"Authorization": "Bearer " + token},
            timeout=(4, 8),
            allow_redirects=False,
        )
        if response.status_code in (401, 403):
            raise IQMUnavailable("IQM rechazó la credencial Starter o los permisos de la cuenta.")
        if response.status_code != 200:
            raise IQMUnavailable("IQM no pudo confirmar los procesadores accesibles.")
        available = {item["alias"]: item["id"] for item in response.json()["quantum_computers"]
                     if item["alias"] in PHYSICAL}
        choices = [name]
        if previous in PHYSICAL:
            choices = sorted(PHYSICAL, key=lambda x: x == previous)
        for choice in choices:
            if choice in available:
                return choice, _uuid(available[choice])
        raise IQMUnavailable("La cuenta Starter no tiene acceso al procesador seleccionado.")
    except (requests.RequestException, ValueError, TypeError, KeyError):
        raise IQMUnavailable("IQM no devolvió un catálogo de procesadores verificable.") from None


class IQMFree:
    def __init__(self):
        self._checked_sdk = None
        self.previous_backend = None

    def _target(self):
        token = _token()
        name = _backend(os.environ.get("QUNBIT_IQM_BACKEND", "garnet"))
        python = _interpreter()
        if self._checked_sdk != python:
            try:
                _worker_call({"operation": "probe"})
            except RuntimeError:
                raise IQMUnavailable("No se pudo verificar el SDK dedicado de IQM.") from None
            self._checked_sdk = python
        if self.previous_backend in PHYSICAL:
            return _catalog(name, token, self.previous_backend)[0]
        _ready(name, token)
        return name

    def readiness(self):
        try:
            name = self._target()
        except IQMUnavailable as error:
            return {"ready": False, "reason": str(error)}
        except (OSError, RuntimeError, TypeError, ValueError):
            return {"ready": False, "reason": "No se pudo comprobar el acceso a IQM Starter."}
        return {
            "ready": True,
            "backend": name,
            "reason": f"Cuenta Starter confirmada por el titular. Acceso a {name} verificado.",
        }

    def submit(self, spec, shots):
        spec = _spec(spec)
        if time.time() >= spec.get("valid_until_epoch", math.inf):
            raise IQMUnavailable("La propuesta cuántica ha caducado.")
        if not _shots(shots):
            raise IQMUnavailable("El número de mediciones de IQM queda fuera del intervalo admitido.")
        return _worker_call({"operation": "submit", "backend": self._target(), "shots": shots, "spec": spec})

    def poll(self, job_id, backend):
        _uuid(job_id)
        _token()
        return _worker_call({"operation": "poll", "backend": _backend(backend), "job_id": job_id})

    def poll_live(self, job_id, backend):
        """Read a live job using the SDK's HTTP resources without reloading the transpiler."""
        import requests
        job_id = _uuid(job_id)
        name, token = _backend(backend), _token()
        chip_id = _ready(name, token)
        with requests.Session() as session:
            session.trust_env = False
            def read(suffix):
                reply = session.get(HOST + "/api/v1/jobs/" + job_id + suffix,
                                    headers={"Authorization": "Bearer " + token},
                                    timeout=(3, 8), allow_redirects=False)
                reply.raise_for_status()
                return reply.json()
            job = read("")
            if (job["id"],job["type"],job["qc"]["id"]) != (job_id,"circuit",chip_id):
                return {"state":"failed","counts":{}}
            status = job["status"]
            if status != "completed":
                return {"state":"failed" if status in ("failed","aborted","deleted","cancelled","canceled")
                        else "pending", "counts":{}}
            payload = read("/payload")
            batches = read("/artifacts/measurement_counts")
        return _live_counts(name, payload, batches)


def _live_counts(name, payload, batches):
    """Translate the measured classical register layout exactly as IQM's Qiskit adapter."""
    failed = {"state":"failed","counts":{}}
    try:
        circuit, = payload["circuits"]
        batch, = batches
        metadata = circuit["metadata"]
        width, shots = metadata["width"], metadata["shots"]
        if (width not in (2,3) or metadata["qpu"] != name or metadata["qunbit_starter"] != 1
                or not _shots(shots) or payload["shots"] != shots):
            return failed
        order = [f"meas_{width}_0_{i}" for i in reversed(range(width))]
        keys = batch["measurement_keys"]
        if sorted(keys) != sorted(order):
            return failed
        permutation = [keys.index(k) for k in order]
        counts = {}
        for bits, n in batch["counts"].items():
            if len(bits)!=width or set(bits)-{"0","1"} or type(n) is not int or n<0:
                return failed
            counts["".join(bits[i] for i in permutation)] = n
        if sum(counts.values())==shots:
            return {"state":"completed","counts":counts}
    except (ValueError,TypeError,KeyError,AttributeError):
        pass
    return failed


def _compile(spec, shots, backend):
    from qiskit import transpile

    from engines.quantum.ibm_provider import build_circuit

    circuit = build_circuit(spec)
    circuit.metadata = {"qunbit_starter": 1, "qpu": backend.name, "width": circuit.num_clbits, "shots": shots}
    return transpile(circuit, backend=backend, optimization_level=1, seed_transpiler=19)


def _readout(result, job_id, name):
    try:
        if not (
            result.success
            and result.job_id == job_id
            and result.backend_name == name
            and len(result.results) == 1
            and result.results[0].success
        ):
            raise ValueError
        data = result.data(0)
        tag = data["metadata"]
        width, shots = tag["width"], tag["shots"]
        if (
            tag.get("qunbit_starter") != 1
            or tag.get("qpu") != name
            or type(width) is not int
            or width not in (2, 3)
            or not _shots(shots)
        ):
            raise ValueError
        counts = result.get_counts(0)
        if (
            not counts
            or any(
                not isinstance(key, str)
                or len(key) != width
                or set(key) - {"0", "1"}
                or type(value) is not int
                or value < 0
                for key, value in counts.items()
            )
            or sum(counts.values()) != shots
            or result.results[0].shots != shots
        ):
            raise ValueError
        return {"state": "completed", "counts": dict(counts)}
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return {"state": "failed", "counts": {}}


def _run(request):
    from importlib.metadata import version
    from importlib.util import find_spec

    try:
        if version("iqm-client") != SDK_VERSION:
            raise ValueError
        operation = request["operation"]
        if operation == "probe":
            if find_spec("iqm.qiskit_iqm") is None:
                raise IQMUnavailable("Falta la integración de Qiskit para IQM.")
            return {"sdk": SDK_VERSION}
        from iqm.qiskit_iqm import IQMProvider

        name = _backend(request["backend"])
        backend = IQMProvider(HOST, quantum_computer=name, token=_token()).get_backend()
        if backend.name != name:
            raise ValueError
    except Exception:  # noqa: BLE001 - construction may raise any SDK error before a job exists
        raise IQMUnavailable("El SDK no pudo preparar el procesador de IQM.") from None

    try:
        if operation == "submit":
            try:
                if name != _backend(os.environ.get("QUNBIT_IQM_BACKEND", "garnet")) or not _shots(
                    request["shots"]
                ):
                    raise ValueError
                spec = _spec(request["spec"])
                compiled = _compile(spec, request["shots"], backend)
            except Exception:  # noqa: BLE001 - transpiler failures unambiguously precede submission
                raise IQMUnavailable(
                    "No se pudo compilar el circuito para el procesador seleccionado."
                ) from None
            if time.time() >= spec.get("valid_until_epoch", math.inf):
                raise IQMUnavailable("La propuesta cuántica caducó mientras se preparaba el circuito.")
            # A failed response after entering run() can still correspond to an accepted job.
            job = backend.run(compiled, shots=request["shots"], use_timeslot=False, memory=False)
            return {"job_id": _uuid(job.job_id()), "backend": name}
        if operation != "poll":
            raise ValueError
        job_id = _uuid(request["job_id"])
        job = backend.retrieve_job(job_id, memory=False)
        state = job.status().name
        if state in ("ERROR", "CANCELLED"):
            return {"state": "failed", "counts": {}}
        if state != "DONE":
            return {"state": "pending", "counts": {}}
        return _readout(job.result(timeout=5), job_id, name)
    finally:
        backend.client.close()


def _main():
    # Isolate all SDK output, including warnings. Only this JSON reply reaches the parent.
    from contextlib import redirect_stdout

    try:
        with redirect_stdout(sys.stderr):
            value = _run(json.load(sys.stdin))
    except Exception as error:  # noqa: BLE001 - never emit private SDK diagnostics on the wire
        print(json.dumps({"preflight": isinstance(error, IQMUnavailable)}))
        return 1
    print(json.dumps({"value": value}, allow_nan=False))
    return 0


if __name__ == "__main__" and sys.argv[1:] == ["--worker"]:
    raise SystemExit(_main())
