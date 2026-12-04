"""Select mandatory physical execution and optionally initialize the user's IBM Open Plan."""

import argparse
from getpass import getpass
import json
import os
from pathlib import Path
import tempfile

from engines.quantum.physical import POLICY_FILE, REQUIRED, ASYNC_PAPER


def save_policy(directory, enable=False, profile=None, decision_quorum=None):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / POLICY_FILE
    settings = (
        json.loads(target.read_text(encoding="utf-8-sig")) if target.exists() else {}
    )
    settings["profile"] = profile or settings.get("profile", REQUIRED)
    if settings["profile"] not in (REQUIRED, ASYNC_PAPER):
        raise ValueError("Perfil operativo no válido")
    if decision_quorum is not None:
        if decision_quorum not in ("all_four", "available"):
            raise ValueError("Elige all_four o available")
        if decision_quorum == "all_four":
            settings["profile"] = ASYNC_PAPER
        settings["decision_quorum"] = decision_quorum
    if enable:
        settings["ibm_open"] = True
    with tempfile.NamedTemporaryFile(
        mode="w", dir=directory, delete=False, encoding="utf-8"
    ) as f:
        json.dump(settings, f)
        name = f.name
    os.replace(name, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--require-hardware", action="store_true")
    group.add_argument("--committee-async", action="store_true")
    parser.add_argument("--configure-ibm", action="store_true")
    parser.add_argument("--decision-quorum", choices=("all_four", "available"))
    args = parser.parse_args()
    if not (args.require_hardware or args.committee_async or args.configure_ibm or args.decision_quorum):
        parser.error("Indica --require-hardware, --committee-async o --configure-ibm")
    profile = (
        REQUIRED
        if args.require_hardware
        else ASYNC_PAPER
        if args.committee_async
        else None
    )
    save_policy(args.directory, profile=profile, decision_quorum=args.decision_quorum)
    if args.configure_ibm:
        from qiskit_ibm_runtime import QiskitRuntimeService

        token = getpass("Clave API de IBM Cloud (entrada oculta): ").strip()
        if not token:
            raise SystemExit("Falta la clave API")
        try:
            service = QiskitRuntimeService(
                channel="ibm_quantum_platform", token=token, plans_preference=["open"]
            )
            if not any(i.get("plan") == "open" for i in service.instances()):
                raise ValueError("No Open Plan")
            QiskitRuntimeService.save_account(
                channel="ibm_quantum_platform",
                token=token,
                plans_preference=["open"],
                name="qunbit-open",
                overwrite=True,
            )
        except Exception:
            raise SystemExit(
                "IBM no confirmó el acceso a una instancia Open Plan."
            ) from None
        save_policy(args.directory, enable=True)
    print("Configuración cuántica guardada. Se aplica al arrancar Qunbit.")


if __name__ == "__main__":
    main()
