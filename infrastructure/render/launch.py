"""Arranque local del conector Render ya aprovisionado, sin abrir otra ventana."""

import os
import json
from pathlib import Path
import subprocess
from backend.process_lifecycle import spawn, shutdown

from backend.authority import exclusive

ROOT = Path(__file__).resolve().parents[2]


def request_reconnect():
    """Revalidate the existing connector after an explicit desktop request."""
    from infrastructure.render.connector import RECONNECT_FILE

    profile = ROOT / ".tools/qunbit-render"
    if not start_if_configured():
        return False
    (profile / RECONNECT_FILE).touch()
    return True


def start_if_configured():
    approval = ROOT / ".tools/approved-android.json"
    if approval.is_file():
        try:
            if json.loads(approval.read_bytes()).get("channel")=="tailnet":
                return False
        except (OSError,ValueError,AttributeError):
            return False
    profile = ROOT / ".tools/qunbit-render"
    if not all((profile / name).is_file() for name in ("origin.txt", "device.token")):
        return False
    try:
        with exclusive(profile):
            pass
    except RuntimeError:
        return True
    python = ROOT / ".venv" / "Scripts" / "python.exe"
    if not python.is_file():
        raise RuntimeError("Instala las dependencias de Qunbit en el PC")
    with (profile / "connector.log").open("a", encoding="utf-8") as log:
        spawn(
            [str(python), "-m", "infrastructure.render.connector", "run"],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    return True


if __name__ == "__main__":
    if not start_if_configured():
        raise SystemExit("Falta configurar el conector del HP")
