"""Quantum Rings Public Compute for a personal organization dedicated to Spark."""

import hashlib
import math
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from engines.quantum.ibm_provider import build_circuit


MANAGEMENT = "https://management.openquantum.com"
SCHEDULER = "https://scheduler.openquantum.com"
# Published IDs in openquantum_sdk.enums. Names in a quote are display text.
PUBLIC = "072f7eb6-574b-4bae-aafa-d3399c4abe7a"
STANDARD = "0f7b91a3-d1bf-46fb-af9c-55b77fa72bed"


class OpenQuantumUnavailable(RuntimeError):
    """Public reason that contains no provider response, credentials or URLs."""
    definitely_not_submitted = True


class OpenQuantumSubmissionUnknown(RuntimeError):
    """The create request may have succeeded. Reconcile before sending again."""


class _Rejected(OpenQuantumUnavailable):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Open Quantum rechazó la solicitud (HTTP {status}).")


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Identificador de Open Quantum inválido.")
    return value


def _amount(value):
    if type(value) not in (int, float, Decimal):
        raise OpenQuantumUnavailable("El proveedor no acredita el importe exacto.")
    result = Decimal(str(value))
    if not result.is_finite() or result < 0:
        raise OpenQuantumUnavailable("El proveedor devolvió un importe inválido.")
    return result


def _check_market_deadline(spec):
    if "valid_until_epoch" not in spec:
        return
    deadline = spec["valid_until_epoch"]
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or time.time() >= deadline:
        raise OpenQuantumUnavailable("La candidatura ha caducado antes de enviar el circuito.")


def _check_scope(org, selected):
    if any(os.getenv(key) != org for key in ("QUNBIT_OPENQUANTUM_SPARK_ONLY_ORG",
            "QUNBIT_OPENQUANTUM_PUBLIC_CIRCUITS_ORG", "OPENQUANTUM_ORGANIZATION_ID")):
        raise OpenQuantumUnavailable("La organización dedicada cambió durante la preparación.")
    if (os.getenv("QUNBIT_OPENQUANTUM_BACKEND") or None) != selected:
        raise OpenQuantumUnavailable("La selección de QPU cambió durante la preparación.")


class _API:
    """Read prices before any SDK zero defaults are applied. Bound each HTTP call."""

    def __init__(self):
        import requests
        from openquantum_sdk.auth import ClientCredentialsAuth
        from openquantum_sdk.credentials import resolve_env_credentials

        client_id = os.getenv("OPENQUANTUM_CLIENT_ID")
        client_secret = os.getenv("OPENQUANTUM_CLIENT_SECRET")
        if client_id and client_secret:
            token, credentials = resolve_env_credentials(client_id=client_id, client_secret=client_secret)
        else:
            token, credentials = resolve_env_credentials(require=True)
        if token or not credentials:
            raise OpenQuantumUnavailable("Configura la clave SDK de la cuenta personal.")
        self.auth = ClientCredentialsAuth(creds=credentials)
        self.session = requests.Session()

    def json(self, method, base, path, **kwargs):
        response = self.session.request(
            method, base + path, headers=self.auth.apply_auth_header({}),
            timeout=(5, 15), allow_redirects=False, **kwargs,
        )
        if response.status_code in (400, 401, 402, 403, 404, 410, 422):
            raise _Rejected(response.status_code)
        if not 200 <= response.status_code < 300:
            raise OpenQuantumUnavailable("Open Quantum rechazó la consulta o el acceso.")
        if path.endswith("/balance") or path.startswith("/v1/jobs/prepare/"):
            return response.json(parse_float=Decimal)
        return response.json()

    def file(self, url, content=None):
        address = urlsplit(url)
        if address.scheme != "https" or not address.hostname or address.username or address.password:
            raise OpenQuantumUnavailable("El proveedor devolvió una URL de archivo inválida.")
        if content is None:
            response = self.session.get(url, timeout=(5, 15), allow_redirects=False)
        else:
            response = self.session.put(url, data=content, headers={"Content-Type": "text/plain"},
                                        timeout=(5, 15), allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise OpenQuantumUnavailable("No se pudo transferir el archivo de Open Quantum.")
        return response.json() if content is None else None


def _compile(spec, details, api):
    from qiskit import transpile
    from openquantum_sdk.calibration import apply_qcal
    from openquantum_sdk_qiskit.oq_backend import OpenQuantumBackend
    from openquantum_sdk_qiskit._qasm import export_circuit_to_qasm

    caps = details["constraint_data"]
    if not isinstance(caps, dict) or type(caps.get("n_qubits")) is not int or not caps.get("native_ops"):
        raise OpenQuantumUnavailable("El proveedor no acredita las capacidades físicas del procesador.")
    if details.get("calibration_data_url"):
        caps = apply_qcal(caps, api.file(details["calibration_data_url"]))
    backend = OpenQuantumBackend(name=details["id"], capabilities=caps,
                                 configuration_schema=details.get("configuration_schema"))
    circuit = build_circuit(spec)
    if "barriers" not in set(caps.get("features") or []):
        from qiskit.transpiler.passes import RemoveBarriers
        circuit = RemoveBarriers()(circuit)
    compiled = transpile(circuit, backend=backend, optimization_level=1, seed_transpiler=19)
    return export_circuit_to_qasm(compiled, "qasm3", backend=backend)


class OpenQuantum:
    def __init__(self):
        self._api = None

    @property
    def api(self):
        if self._api is None:
            self._api = _API()
        return self._api

    def _pages(self, path, key):
        params = {"limit": 50}
        seen = set()
        while True:
            page = self.api.json("GET", MANAGEMENT, path, params=params)
            yield from page[key]
            cursor = page["pagination"].get("next_cursor")
            if not cursor:
                return
            if cursor in seen:
                raise OpenQuantumUnavailable("La lista del proveedor tiene paginación inconsistente.")
            seen.add(cursor)
            params = {"limit": 50, "cursor": cursor}

    def _account(self):
        org = os.getenv("OPENQUANTUM_ORGANIZATION_ID", "")
        if not org or os.getenv("QUNBIT_OPENQUANTUM_SPARK_ONLY_ORG") != org:
            raise OpenQuantumUnavailable("Falta activar una organización personal dedicada solo a Spark.")
        if os.getenv("QUNBIT_OPENQUANTUM_PUBLIC_CIRCUITS_ORG") != org:
            raise OpenQuantumUnavailable("Falta aceptar la difusión pública de circuitos y resultados.")
        _uuid(org)
        if not any(o.get("id") == org for o in self._pages("/v1/users/organizations", "organizations")):
            raise OpenQuantumUnavailable("La clave no pertenece a la organización Spark indicada.")
        return org

    def _balance(self, org):
        balance = self.api.json("GET", MANAGEMENT, f"/v1/organizations/{org}/transactions/balance")
        if balance.get("organization_id", org) != org:
            raise OpenQuantumUnavailable("El saldo pertenece a una organización diferente.")
        if _amount(balance.get("full_credits")) or _amount(balance.get("limited_credits", 0)):
            raise OpenQuantumUnavailable("La organización contiene saldo Full o Limited.")
        if any(_amount(pool.get("amount")) for pool in balance.get("limited_pools", [])):
            raise OpenQuantumUnavailable("La organización contiene un fondo de créditos Limited.")
        spark = _amount(balance.get("spark_credits"))
        if spark <= 0:
            raise OpenQuantumUnavailable("El saldo gratuito Spark está agotado.")
        return spark

    def _targets(self, selected):
        available = {}
        for item in self._pages("/v1/backends/classes", "backend_classes"):
            if selected and selected not in (item.get("short_code"), item.get("id")):
                continue
            if (str(item.get("type")).lower() == "qpu" and str(item.get("status")).lower() == "online"
                    and item.get("accepting_jobs") is True and item.get("spark_available") is True):
                _uuid(item["id"])
                available.setdefault(item["id"], item)
        if not available:
            raise OpenQuantumUnavailable("No hay una QPU física disponible para Spark.")
        direct_iqm = None
        if os.getenv("QUNBIT_IQM_TOKEN"):
            direct_iqm = "iqm:" + (os.getenv("QUNBIT_IQM_BACKEND") or "garnet")
        # Keep the second route independent when another Spark QPU accepts work.
        ranked = sorted(available.values(), key=lambda x: (
            bool(direct_iqm and x.get("short_code") == direct_iqm),
            x["queue_depth"] if type(x.get("queue_depth")) is int else math.inf, x["id"]))
        return ranked[:1] if selected else ranked[:2]

    def readiness(self):
        try:
            org = self._account()
            import openquantum_sdk_qiskit  # noqa: F401
            self._balance(org)
            target = self._targets(os.getenv("QUNBIT_OPENQUANTUM_BACKEND"))[0]
            return {"ready": True, "backend": target["id"],
                    "reason": "QPU física disponible. Cada envío requiere una cotización Spark vigente."}
        except OpenQuantumUnavailable as exc:
            return {"ready": False, "reason": str(exc)}
        except ImportError:
            return {"ready": False, "reason": "Falta el SDK de Open Quantum con soporte Qiskit."}
        except Exception:
            return {"ready": False, "reason": "No se pudo verificar la cuenta, el saldo o la QPU."}

    def _quote(self, prep_id, spec):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            _check_market_deadline(spec)
            try:
                quote = self.api.json("GET", SCHEDULER, f"/v1/jobs/prepare/{prep_id}")
            except _Rejected as exc:
                if exc.status != 404:
                    raise
                time.sleep(2)
                continue
            state = quote.get("status")
            if state == "Completed":
                return quote
            if state in ("Failed", "Canceled", "Cancelled", "Expired"):
                break
            time.sleep(2)
        raise OpenQuantumUnavailable("El proveedor no completó la cotización a tiempo.")

    def _prepare(self, org, backend, selected, spec, shots):
        details = self.api.json("GET", SCHEDULER, f"/v1/backends/classes/{backend}")
        if details.get("id", backend) != backend or str(details.get("type", "qpu")).lower() != "qpu":
            raise OpenQuantumUnavailable("La ficha del procesador no coincide con la QPU.")
        # Some detail responses omit flags already verified by the class catalogue.
        if (str(details.get("status", "online")).lower() != "online"
                or details.get("accepting_jobs", True) is not True
                or details.get("spark_available", True) is not True):
            raise OpenQuantumUnavailable("La ficha actual de la QPU no acredita acceso Spark disponible.")
        circuit = _compile(spec, {**details, "id": backend}, self.api)
        width = (len(spec["energies"]) - 1).bit_length()
        name = f"qunbit-qaoa-{width}q-{hashlib.sha256(circuit).hexdigest()[:16]}"
        _check_scope(org, selected)
        _check_market_deadline(spec)
        upload = self.api.json("POST", SCHEDULER, "/v1/jobs/upload")
        _check_scope(org, selected)
        _check_market_deadline(spec)
        self.api.file(upload["url"], circuit)
        request = {"organization_id": org, "backend_class_id": backend, "name": name,
                   "upload_endpoint_id": _uuid(upload["id"]), "job_subcategory_id": "oth:oth",
                   "shots": shots, "configuration_data": {"shots": shots},
                   "input_format": "qasm", "submitted_with": "qiskit"}
        _check_scope(org, selected)
        _check_market_deadline(spec)
        prep = self.api.json("POST", SCHEDULER, "/v1/jobs/prepare", json=request)
        prep_id = _uuid(prep["id"])
        quote = self._quote(prep_id, spec)
        identity = (quote.get("organization_id"), quote.get("backend_class_id"), quote.get("name"))
        if identity != (org, backend, name) or type(quote.get("shots")) is not int or quote["shots"] != shots:
            raise OpenQuantumUnavailable("La cotización difiere de la solicitud.")
        plans = [p for p in quote["quote"] if p.get("execution_plan_id") == PUBLIC]
        if len(plans) != 1:
            raise OpenQuantumUnavailable("Se requiere una sola cotización Public Compute.")
        priorities = [p for p in plans[0]["queue_priorities"] if p.get("queue_priority_id") == STANDARD]
        if len(priorities) != 1 or _amount(priorities[0].get("price_increase")) != 0:
            raise OpenQuantumUnavailable("El presupuesto no acredita una cola Standard sin recargo.")
        return prep_id, _amount(plans[0].get("price")), quote

    def submit(self, spec, shots, *, pre_create=None):
        try:
            if type(shots) is not int or shots < 1:
                raise OpenQuantumUnavailable("El número de mediciones debe ser un entero positivo.")
            energies = spec["energies"]
            if len(energies) not in (4, 8) or not all(
                math.isfinite(v) for v in (*energies, spec["gamma"], spec["beta"])
            ):
                raise OpenQuantumUnavailable("El circuito necesita 4 u 8 energías y parámetros finitos.")
            org = self._account()
            self._balance(org)
            _check_market_deadline(spec)
            selected = os.getenv("QUNBIT_OPENQUANTUM_BACKEND") or None
            for candidate in self._targets(selected):
                if pre_create is not None and candidate.get("short_code") == "iqm:" + (os.getenv("QUNBIT_IQM_BACKEND") or "garnet"):
                    continue
                _check_scope(org, selected)
                _check_market_deadline(spec)
                backend = candidate["id"]
                prep_id, price, quote = self._prepare(org, backend, selected, spec, shots)
                balance = self._balance(org)
                _check_scope(org, selected)
                _check_market_deadline(spec)
                if "expires_at" in quote:
                    expiry = datetime.fromisoformat(quote["expires_at"])
                    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
                        raise OpenQuantumUnavailable("La cotización ha caducado o carece de zona horaria.")
                if price <= balance:
                    break
                # Only a valid, unexpired, definitively unaffordable quote reaches the next QPU.
            else:
                raise OpenQuantumUnavailable("El saldo Spark no cubre toda la cotización.")
            payload = {"job_preparation_id": prep_id, "organization_id": org,
                       "execution_plan_id": PUBLIC, "queue_priority_id": STANDARD}
            if pre_create is not None:
                # The free quote is known; confirm that the rest of this exact paper cohort can participate.
                if not pre_create(backend):
                    raise OpenQuantumUnavailable("La candidatura ya no reúne las cuatro comprobaciones físicas.")
                _check_market_deadline(spec)
                _check_scope(org, selected)
                if "expires_at" in quote and expiry <= datetime.now(timezone.utc):
                    raise OpenQuantumUnavailable("La cotización ha caducado durante la comprobación conjunta.")
                if self._balance(org) < price:
                    raise OpenQuantumUnavailable("El saldo Spark cambió durante la comprobación conjunta.")
        except OpenQuantumUnavailable:
            raise
        except Exception:
            raise OpenQuantumUnavailable("No se pudo acreditar el circuito, la QPU y el coste.") from None
        try:
            result = self.api.json("POST", SCHEDULER, "/v1/jobs", json=payload)
            return {"job_id": _uuid(result["id"]), "backend": backend}
        except _Rejected:
            raise
        except Exception:
            raise OpenQuantumSubmissionUnknown(
                "La creación quedó sin confirmar. Concilia el diario con Open Quantum antes de reintentar."
            ) from None

    def poll(self, job_id, backend):
        failed = {"state": "failed", "counts": {}}
        pending = {"state": "pending", "counts": {}}
        try:
            _uuid(job_id)
            _uuid(backend)
            org = _uuid(os.getenv("OPENQUANTUM_ORGANIZATION_ID", ""))
            job = self.api.json("GET", SCHEDULER, f"/v1/jobs/{job_id}")
            if (job["id"], job["execution_plan_id"], job["queue_priority_id"]) != (job_id, PUBLIC, STANDARD):
                return failed
            if job["status"] in ("Pending", "Queued", "Running", "Processing"):
                return pending
            if job["status"] != "Completed":
                return failed
            prep_id = _uuid(job["job_preparation_id"])
            prep = self.api.json("GET", SCHEDULER, f"/v1/jobs/prepare/{prep_id}")
            if (prep["organization_id"], prep["backend_class_id"], prep["status"]) != (org, backend, "Completed"):
                return failed
            tag = re.fullmatch(r"qunbit-qaoa-([23])q-[0-9a-f]{16}", prep["name"])
            physical = any(item["id"] == backend and str(item.get("type")).lower() == "qpu"
                           for item in self._pages("/v1/backends/classes", "backend_classes"))
            if not tag or not physical:
                return failed
            if not job.get("output_data_url"):
                return pending
            counts = self.api.file(job["output_data_url"])
            width = int(tag.group(1))
            if not isinstance(counts, dict) or not counts or any(
                not isinstance(k, str) or len(k) != width or set(k) - {"0", "1"}
                or type(v) is not int or v < 0 for k, v in counts.items()
            ):
                return failed
            if type(prep.get("shots")) is not int or prep["shots"] <= 0 or sum(counts.values()) != prep["shots"]:
                return failed
            return {"state": "completed", "counts": counts}
        except (ValueError, KeyError, TypeError):
            return failed
        except Exception:
            return pending
