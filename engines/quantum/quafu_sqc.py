"""Free Quafu-SQC access for verified three-qubit paper opportunities and weekly research."""

import hashlib
import hmac
import math
import os
import re
import time

from engines.quantum.portable import weekly_qasm

PROVIDER = "Quafu-SQC"
SHOTS = 1024
ORIGIN = "https://quafu-sqc.baqis.ac.cn"
# Named superconducting backends in the operator's SQC guide. Never auto-select new names.
CHIPS = frozenset(("Dongling", "Miaofeng", "Baihua", "Yunmeng", "Haituo"))


class Unavailable(RuntimeError):
    definitely_not_submitted = True


class Unconfirmed(RuntimeError):
    """The submission might have reached the QPU scheduler."""


def credential():
    token = os.environ.get("QUNBIT_QUAFU_TOKEN", "")
    digest = os.environ.get("QUNBIT_QUAFU_FREE_TOKEN_SHA256", "")
    if not token or not token.isascii() or not all(32 < ord(c) < 127 for c in token):
        raise Unavailable("Falta el token personal de Quafu-SQC.")
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not hmac.compare_digest(
        hashlib.sha256(token.encode("ascii")).hexdigest(), digest
    ):
        raise Unavailable(
            "Confirma el acceso gratuito y el envío del circuito con el token actual."
        )
    return token


def _fresh(spec, now):
    deadline = spec.get("valid_until_epoch")
    if (
        type(deadline) not in (int, float)
        or not math.isfinite(deadline)
        or now >= deadline
    ):
        raise Unavailable("La propuesta carece de un plazo vigente.")
    if "valid_from_epoch" in spec:
        known = spec["valid_from_epoch"]
        if (
            type(known) not in (int, float)
            or not math.isfinite(known)
            or not known <= now
        ):
            raise Unavailable("El reloj del HP es anterior a la reserva.")


def _transport(method, path, token, **kwargs):
    import requests

    # One session per call avoids cookies, ambient credentials and automatic retries of a POST.
    with requests.Session() as session:
        session.trust_env = False
        response = session.request(
            method,
            ORIGIN + path,
            headers={"token": token},
            timeout=(5, 15),
            allow_redirects=False,
            verify=True,
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            raise RuntimeError("Quafu-SQC no confirmó la solicitud.")
        return response.json()


def valid_job(job):
    return isinstance(job, str) and re.fullmatch(r"[1-9][0-9]{0,18}", job) is not None


def raw_counts(counts):
    return (
        isinstance(counts, dict)
        and bool(counts)
        and all(
            isinstance(k, str)
            and re.fullmatch(r"[01]{3}", k)
            and type(v) is int
            and v >= 0
            for k, v in counts.items()
        )
        and sum(counts.values()) == SHOTS
    )


def three_readouts(program):
    """Verify three distinct physical wires and classical readouts in the returned SQC QASM."""
    if not isinstance(program, str) or len(program) > 1024 * 1024:
        return False
    logical = re.sub(r"//[^\n]*", "", program)
    if not re.match(r"^\s*OPENQASM\s+2\.0\s*;", logical):
        return False
    registers = re.findall(r"\bcreg\s+(\w+)\s*\[\s*(\d+)\s*\]\s*;", logical)
    if len(registers) != 1 or registers[0][1] != "3":
        return False
    declared = re.findall(r"\bqreg\s+(\w+)\s*\[\s*(\d+)\s*\]\s*;", logical)
    moves = re.findall(
        r"\bmeasure\s+(\w+)\s*\[\s*(\d+)\s*\]\s*->\s*(\w+)\s*\[\s*(\d+)\s*\]\s*;",
        logical,
    )
    try:
        sizes = {name: int(size) for name, size in declared}
        wires = {(q, int(i)) for q, i, _, _ in moves}
    except ValueError:
        return False
    return (
        len(moves) == len(re.findall(r"\bmeasure\b", logical)) == 3
        and len(wires) == 3
        and len(sizes) == len(declared)
        and registers[0][0] not in sizes
        and all(index < sizes.get(name, 0) for name, index in wires)
        and {(c, i) for _, _, c, i in moves}
        == {(registers[0][0], str(i)) for i in range(3)}
    )


class QuafuSQC:
    def __init__(self, transport=None, clock=time.time):
        self.request = transport or _transport
        self.clock = clock

    def _chip(self, token):
        queues = self.request("GET", "/task/status/0", token)
        eligible = [
            (depth, chip)
            for chip, depth in queues.items()
            if chip in CHIPS and type(depth) is int and depth >= 0
        ]
        if not eligible:
            raise Unavailable(
                "Quafu-SQC no anuncia una QPU física disponible para esta cuenta."
            )
        return min(eligible)[1]

    def readiness(self):
        try:
            token = credential()
            chip = self._chip(token)
            return {
                "ready": True,
                "backend": chip,
                "reason": "Acceso al procesador de investigación confirmado.",
            }
        except Unavailable as exc:
            return {"ready": False, "reason": str(exc)}
        except Exception:  # noqa: BLE001 - Keep transport details and credentials out of status.
            return {
                "ready": False,
                "reason": "Quafu-SQC no confirmó el acceso por HTTPS.",
            }

    def submit(self, spec, shots=SHOTS):
        try:
            token = credential()
            _fresh(spec, self.clock())
            if type(shots) is not int or shots != SHOTS:
                raise Unavailable("Este observador admite exactamente 1.024 disparos.")
            qasm, _ = weekly_qasm(spec)
            digest = hashlib.sha256(qasm).hexdigest()
            if not hmac.compare_digest(credential(), token):
                raise Unavailable("El token cambió antes de consultar la cola.")
            chip = self._chip(token)
            if not hmac.compare_digest(credential(), token):
                raise Unavailable("El token cambió antes de enviar el circuito.")
            _fresh(spec, self.clock())
        except Unavailable:
            raise
        except Exception:  # noqa: BLE001 - All failures here happen before the submission boundary.
            raise Unavailable(
                "No se pudo verificar el circuito o el acceso de investigación."
            ) from None
        try:
            remote_id = self.request(
                "POST",
                "/task/run/",
                token,
                params={"name": "qaoa-" + digest[:20], "chip": chip, "shots": SHOTS},
                json={
                    "circuit": qasm.decode("ascii"),
                    "compile": True,
                    "options": {"compiler": "qiskit", "correct": False},
                },
            )
            if type(remote_id) is not int or not valid_job(str(remote_id)):
                raise ValueError
            return {"job_id": str(remote_id), "backend": chip, "circuit_sha256": digest}
        except Exception:  # noqa: BLE001 - Once POST begins, the provider may already own the job.
            raise Unconfirmed(
                "Consulta el trabajo ya solicitado en SQCLab antes de otro envío."
            ) from None

    def poll(self, job_id, backend):
        if not valid_job(job_id) or backend not in CHIPS:
            raise ValueError("Identidad del trabajo de Quafu-SQC inválida.")
        response = self.request("GET", "/task/result/" + job_id, credential())
        if response == {} or response is None:
            return {"state": "pending", "counts": {}}
        if (
            not isinstance(response, dict)
            or type(response.get("tid")) is not int
            or str(response["tid"]) != job_id
        ):
            return {"state": "unverified", "counts": {}}
        if (
            response.get("chip", backend) != backend
            or response.get("chipName", backend) != backend
        ):
            return {"state": "invalid", "counts": {}}
        state = response.get("status")
        if state in ("Queued", "Pending", "Running", "Executing"):
            return {"state": "pending", "counts": {}}
        if state in ("Failed", "Canceled", "Cancelled"):
            return {"state": "failed", "counts": {}}
        if state != "Finished":
            return {"state": "unverified", "counts": {}}
        if "chip" not in response and "chipName" not in response:
            return {"state": "invalid", "counts": {}}
        program = response.get("transpiled")
        if (
            response.get("error")
            or not raw_counts(response.get("count"))
            or not three_readouts(program)
        ):
            return {"state": "invalid", "counts": {}}
        digest = None
        if "circuit" in response:
            logical = response["circuit"]
            if (
                not isinstance(logical, str)
                or not logical.isascii()
                or not three_readouts(logical)
            ):
                return {"state": "invalid", "counts": {}}
            digest = hashlib.sha256(logical.encode("ascii")).hexdigest()
        return {
            "state": "completed",
            "counts": response["count"],
            "transpiled": program,
            "chip_echoed": True,
            "circuit_echo_sha256": digest,
        }
