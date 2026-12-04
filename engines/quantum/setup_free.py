"""Alta local de cuentas gratuitas. Windows cifra cada credencial para el usuario del HP."""

import argparse
import hashlib
import json
import os
import tempfile
from getpass import getpass
from pathlib import Path
from uuid import UUID

from security.ibm_local import transform

NAMES = {
    "openquantum": (
        "OPENQUANTUM_ORGANIZATION_ID",
        "QUNBIT_OPENQUANTUM_SPARK_ONLY_ORG",
        "QUNBIT_OPENQUANTUM_PUBLIC_CIRCUITS_ORG",
        "OPENQUANTUM_CLIENT_ID",
        "OPENQUANTUM_CLIENT_SECRET",
    ),
    "iqm": (
        "QUNBIT_IQM_TOKEN",
        "QUNBIT_IQM_STARTER_TOKEN_SHA256",
        "QUNBIT_IQM_BACKEND",
    ),
    "quafu_classic": ("QUNBIT_QUAFU_CLASSIC_TOKEN",),
    "quafu": ("QUNBIT_QUAFU_TOKEN", "QUNBIT_QUAFU_FREE_TOKEN_SHA256"),
    "quandela": ("QUNBIT_QUANDELA_TOKEN", "QUNBIT_QUANDELA_PLATFORM"),
}


def account_path(provider):
    if provider not in NAMES:
        raise ValueError("Proveedor desconocido")
    return Path(os.environ["LOCALAPPDATA"]) / "Qunbit" / f"hardware-{provider}.dpapi"


def write_account(provider, settings):
    if set(settings) != set(NAMES[provider]) or not all(
        isinstance(v, str) and v.strip() for v in settings.values()
    ):
        raise ValueError("Faltan datos de la cuenta gratuita.")
    dest = account_path(provider)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sealed = transform(json.dumps(settings).encode(), decrypt=False)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as handle:
        handle.write(sealed)
    try:
        os.replace(handle.name, dest)
    finally:
        Path(handle.name).unlink(missing_ok=True)


class LocalAccount:
    """Un trabajador por proveedor. Detecta cambios del fichero privado sin reiniciar el motor."""

    def __init__(self, provider, factory):
        self.provider = provider
        self.factory = factory
        self.external = {k: os.environ.get(k) for k in NAMES[provider]}
        self.version = None
        self.adapter = None

    def get(self):
        path = account_path(self.provider) if os.name == "nt" else None
        sealed = path.read_bytes() if path and path.is_file() else b""
        version = hashlib.sha256(sealed).digest()
        if self.version != version:
            values = (
                json.loads(transform(sealed, decrypt=True)) if sealed else self.external
            )
            if set(values) != set(NAMES[self.provider]):
                raise ValueError("Configuración local incompleta")
            for name, value in values.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            self.adapter = self.factory()
            self.version = version
        return self.adapter

    def readiness(self):
        return self.get().readiness()

    def submit(self, spec, shots):
        return self.get().submit(spec, shots)

    def poll(self, job_id, backend):
        return self.get().poll(job_id, backend)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=NAMES, nargs="?")
    parser.add_argument("--desconectar", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.exit(1, "Esta configuración cifrada se usa en el HP con Windows.\n")
    provider = (
        args.provider
        or input(f"Proveedor gratuito ({' / '.join(NAMES)}): ").strip().lower()
    )
    if provider not in NAMES:
        parser.error(f"Elige uno de estos proveedores: {', '.join(NAMES)}.")
    if args.desconectar:
        account_path(provider).unlink(missing_ok=True)
        print("Credencial local retirada.")
        return
    if provider == "quafu_classic":
        settings = {"QUNBIT_QUAFU_CLASSIC_TOKEN":getpass("API token de Quafu clásico: ").strip()}
        write_account(provider,settings)
        return
    if provider == "iqm":
        print(
            "En Resonance, comprueba que la cuenta del token indica Starter, sin pago ni recarga."
        )
        if input(
            "¿El token es de esa cuenta y la mantendrás en Starter? (sí/no): "
        ).strip().lower() not in ("sí", "si"):
            return
        token = getpass("Token API de IQM (entrada oculta): ").strip()
        device = input("QPU física del plan, emerald o garnet: ").strip().lower()
        if device not in ("emerald", "garnet"):
            parser.error("Selecciona una QPU de la lista.")
        values = (token, hashlib.sha256(token.encode()).hexdigest(), device)
    elif provider == "quandela":
        from engines.quantum.quandela_cloud import PLATFORM

        print(
            "La consulta de Quandela lee la ficha de tu QPU. El envío del circuito "
            "se gestiona en el portal de tu cuenta Explorer."
        )
        device = input(
            "Nombre exacto de la plataforma física en Quandela (qpu:…): "
        ).strip()
        if not PLATFORM.fullmatch(device):
            parser.error("Introduce el identificador de una QPU física del portal.")
        values = (getpass("Token API de Quandela (entrada oculta): ").strip(), device)
    elif provider == "quafu":
        print(
            "Quafu-SQC recibe el circuito semanal con sus parámetros para medirlo "
            "en un chip físico. Comprueba en SQCLab que tu acceso es gratuito "
            "y permite este uso de investigación."
        )
        if input(
            "¿Has comprobado esas condiciones y autorizas el envío del circuito? (sí/no): "
        ).strip().lower() not in ("sí", "si"):
            return
        token = getpass("Token API de Quafu-SQC (entrada oculta): ").strip()
        values = (token, hashlib.sha256(token.encode()).hexdigest())
    else:
        print(
            "En Open Quantum, elige tu organización personal dedicada a Spark. Comprueba en Billing que Full y Limited están a cero, que no hay método de pago y que Auto Refill está desactivado."
        )
        if input(
            "¿Usarás solo créditos gratuitos y evitarás compras o transferencias mientras esté conectada? (sí/no): "
        ).strip().lower() not in ("sí", "si"):
            return
        print(
            "Public Compute difunde el circuito con sus parámetros y resultados a operadores externos. Quantum Rings puede conservarlos, venderlos o usarlos para entrenar IA. Política: https://www.quantumrings.com/privacy"
        )
        if input(
            "¿Confirmas que estos circuitos de Qunbit son aptos para divulgar y autorizas ese uso? (sí/no): "
        ).strip().lower() not in ("sí", "si"):
            return
        organization = str(UUID(input("UUID de esa organización: ").strip()))
        client = input("Client ID de la clave SDK: ").strip()
        secret = getpass("Client secret (entrada oculta): ").strip()
        values = (organization, organization, organization, client, secret)
    write_account(provider, dict(zip(NAMES[provider], values, strict=True)))
    print(
        "Configuración cifrada guardada. El observador del HP la leerá en su próxima comprobación."
    )


if __name__ == "__main__":
    main()
