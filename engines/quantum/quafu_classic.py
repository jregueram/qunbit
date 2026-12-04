import os
import re

PROVIDER = "Quafu clásico"
URL = "https://quafu.baqis.ac.cn/qbackend/get_backends/"


def catalog(token):
    import requests

    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            URL, headers={"api_token": token}, timeout=(4, 12), allow_redirects=False
        )
        if response.status_code != 200:
            raise ValueError("Unavailable")
        return response.json()


class QuafuClassic:
    """Authenticated inventory using the classic PyQuafu backend catalogue API."""

    def __init__(self, fetch=catalog):
        self.fetch = fetch

    def readiness(self):
        token = os.environ.get("QUNBIT_QUAFU_CLASSIC_TOKEN")
        info = dict(
            provider=PROVIDER,
            mode="catalog",
            ready=False,
            shots=0,
            agreement=None,
            backend=None,
            job_id=None,
        )
        if not token:
            return dict(
                info,
                state="Sin configurar",
                reason="Falta el token de la cuenta Quafu clásica.",
            )
        try:
            payload = self.fetch(token)
            if payload.get("status", payload.get("code")) not in (
                0,
                200,
            ) or not isinstance(payload.get("data"), list):
                raise ValueError("Invalid response")
            systems = {
                row["system_name"]: row.get("status")
                for row in payload["data"]
                if isinstance(row, dict)
                and isinstance(row.get("system_name"), str)
                and re.fullmatch(r"[a-zA-Z0-9._ -]{1,60}", row["system_name"])
            }
        except ValueError, TypeError, AttributeError, OSError:
            return dict(
                info,
                state="Catálogo no verificado",
                reason="El portal clásico no confirmó el catálogo de la cuenta.",
            )
        online = [
            name
            for name, status in systems.items()
            if status == "Online"
            and not any(word in name.lower() for word in ("sim", "test"))
        ]
        return dict(
            info,
            state="Catálogo consultado",
            reason=f"{len(systems)} sistemas publicados. Procesadores físicos en línea: "
            + (", ".join(online) or "ninguno")
            + ". Tarifa física gratuita pendiente de acreditar.",
        )
