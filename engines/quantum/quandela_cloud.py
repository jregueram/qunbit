"""Read-only Quandela Cloud discovery. A platform description cannot authorize spending."""

import os
import re
from urllib.parse import quote_plus

import requests

HOST = "https://api.cloud.quandela.com"
PLATFORM = re.compile(r"qpu:[a-z0-9][a-z0-9._:-]{0,80}", re.ASCII)
STATUS = {
    "available",
    "calibration",
    "maintenance",
    "unavailable",
    "offline",
    "decommissioned",
    "retired",
    "deploying",
}
LIMITS = ("min_photon_count", "max_photon_count", "min_mode_count", "max_mode_count")


def _result(backend, state, reason, **observed):
    return {
        "backend": backend,
        "ready": state == "read_only",
        "state": state,
        "reason": reason,
        "submission_enabled": False,
        # A successful query proves neither free allocation nor a number of valid detections.
        "shot_capacity": None,
        **observed,
    }


class QuandelaCloud:
    """Uses the two GET processor paths from Perceval 1.3.2 and the job availability GET."""

    def readiness(self, *, platform=None):
        token = os.environ.get("QUNBIT_QUANDELA_TOKEN", "").strip()
        if platform is None:
            platform = os.environ.get("QUNBIT_QUANDELA_PLATFORM", "").strip()
        valid_name = PLATFORM.fullmatch(platform)
        if not token:
            return _result(
                platform if valid_name else None,
                "no_token",
                "Falta el token personal de Quandela.",
            )
        if not valid_name:
            return _result(
                None,
                "invalid_platform",
                "Selecciona la plataforma física qpu: de tu cuenta Quandela.",
            )
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        name = quote_plus(platform)
        # Never pass the bearer to redirects, a user-supplied host, or another provider.
        with requests.Session() as session:
            session.trust_env = False

            def read(path):
                return session.get(
                    HOST + path, headers=headers, allow_redirects=False, timeout=(3, 5)
                )

            try:
                response = read(f"/api/platforms/{name}/processor")
                if response.status_code in (404, 405):
                    response = read(f"/api/platform/{name}")
                if response.status_code in (401, 403):
                    return _result(
                        platform,
                        "access_denied",
                        "Quandela denegó el acceso de lectura al procesador.",
                    )
                if response.status_code != 200:
                    return _result(
                        platform,
                        "unavailable",
                        "Quandela no devolvió la ficha del procesador.",
                    )
                device = response.json()
                if (
                    not isinstance(device, dict)
                    or device.get("type") != "qpu"
                    or device.get("name", platform) != platform
                ):
                    return _result(
                        platform,
                        "unverified",
                        "La ficha de Quandela no acredita esta QPU física.",
                    )
                specs = device.get("specs")
                if not isinstance(specs, dict):
                    return _result(
                        platform,
                        "unverified",
                        "Falta la ficha de especificaciones del procesador.",
                    )
            except requests.RequestException, ValueError:
                return _result(
                    platform, "unavailable", "No se pudo leer la respuesta de Quandela."
                )
            # Availability is account-wide queue space; it does not measure chip time or shots.
            queue_space = None
            try:
                queue = read("/api/jobs/availability")
                if queue.status_code == 200:
                    data = queue.json()
                    if isinstance(data, dict):
                        maximum = data.get("max_jobs_in_queue")
                        used = data.get("num_jobs_in_queue")
                        if (
                            type(maximum) is int
                            and type(used) is int
                            and 0 <= used <= maximum
                        ):
                            queue_space = maximum - used
            except requests.RequestException, ValueError:
                pass

        raw_limits = specs.get("constraints")
        constraints = {
            key: raw_limits[key]
            for key in LIMITS
            if isinstance(raw_limits, dict)
            and type(raw_limits.get(key)) is int
            and raw_limits[key] >= 0
        }
        status = device.get("status")
        status = status.lower() if isinstance(status, str) else None
        return _result(
            platform,
            "read_only",
            "Acceso de lectura verificado. El token de trabajo no acredita saldo gratuito exclusivo para enviar.",
            platform_status=status if status in STATUS else None,
            queue_slots=queue_space,
            constraints=constraints,
        )
