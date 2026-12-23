"""Abre exactamente el cliente del servidor que utiliza la tablet."""

from pathlib import Path
import json
import os
import socket
import subprocess
# Windows file associations can start pythonw outside the installed environment.
def installed_desktop_command(source, executable, registration, arguments):
    root = source.parent
    if not (root / ".venv/Scripts/pythonw.exe").is_file():
        if not registration.is_file():
            return None
        root = Path(registration.read_text(encoding="utf-8-sig").strip())
    target = root / "Qunbit.pyw"
    pythonw = root / ".venv/Scripts/pythonw.exe"
    if not (root.is_absolute() and target.is_file() and pythonw.is_file()
            and (root / "backend/desktop_app.py").is_file()):
        return None
    if root == source.parent and executable.parent == pythonw.parent:
        return None
    return [str(pythonw), str(target), *arguments]


if __name__ == "__main__" and os.name == "nt":
    import sys
    registration = Path(os.environ["LOCALAPPDATA"]) / "Qunbit/desktop-install-root.txt"
    command = installed_desktop_command(Path(__file__).resolve(), Path(sys.executable),
                                        registration, sys.argv[1:])
    if command:
        subprocess.Popen(command, cwd=Path(command[1]).parent)
        raise SystemExit(0)


from backend.process_lifecycle import spawn, shutdown
import sys
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from backend.desktop_app import confirm_start, open_panel
from infrastructure.tailscale.launch import owner_profile, start_if_configured
from infrastructure.tailscale.bridge import valid_origin
from scripts.performance_watchers import resume as resume_performance_watchers

ROOT = Path(__file__).resolve().parent
LOCAL_ORIGIN = "http://127.0.0.1:8765"


def start_local_process(python, arguments):
    with (ROOT / "data" / "qunbit-service.log").open("a", encoding="utf-8") as log:
        return spawn(
            [str(python), *arguments],
            cwd=ROOT,
            env={**os.environ, "QUNBIT_PUBLIC_ORIGIN": LOCAL_ORIGIN},
            stdout=log,
            stderr=log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )


def verified_origin(target):
    url = urlsplit(target)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.port == 0
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("El destino de distribución no es HTTPS válido")
    return target.rstrip("/")


def start_local_services():
    def ready():
        try:
            with urlopen(LOCAL_ORIGIN + "/api/config", timeout=1) as response:
                status = json.load(response)
                return (
                    status.get("version") == "1.1.0-beta.1"
                    and status.get("origin") == LOCAL_ORIGIN
                    and status.get("mode") == "paper"
                )
        except OSError, ValueError:
            return False

    python = ROOT / ".venv" / "Scripts" / "python.exe"
    if not ready():
        if not python.is_file():
            raise RuntimeError(
                "Instala las dependencias con scripts/install.ps1 antes de usar el servicio local"
            )
        (ROOT / "data").mkdir(exist_ok=True)
        proc = start_local_process(python, ["-m", "backend.server", "--autonomous-paper"])
        deadline = time.monotonic() + 120
        while not ready():
            if proc.poll() is not None:
                raise RuntimeError(
                    f"El motor terminó durante el arranque (código {proc.returncode}). "
                    f"Registro: {ROOT / 'data' / 'qunbit-service.log'}"
                )
            if time.monotonic() > deadline:
                raise RuntimeError("El motor sigue arrancando. Vuelve a abrir Qunbit en unos instantes.")
            time.sleep(0.2)
    profile = ROOT / ".tools/qunbit-lan/network.json"
    if profile.is_file():
        host = json.loads(profile.read_text(encoding="utf-8"))["pc"]
        try:
            with socket.create_connection((host, 9443), timeout=0.5):
                pass
        except OSError:
            start_local_process(python, ["scripts/lan_bridge.py", "run"])
    resume_performance_watchers(ROOT, python)


def wait_for_shutdown():
    """Keep the child services owned by the headless launcher until Ctrl+C."""
    from threading import Event
    try:
        Event().wait()
    except KeyboardInterrupt:
        pass


def run(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Aplicación de escritorio de Qunbit")
    parser.add_argument("--solo-motor", action="store_true", help="Arranque sin interfaz para mantenimiento")
    parser.add_argument("--abrir-panel", action="store_true", help="Abrir el panel por solicitud expresa")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    configured = (ROOT / "config/public-origin.txt").read_text(encoding="utf-8").strip()
    owner = owner_profile(ROOT, configured) is not None
    # The approved local owner's Tailnet identity wins over a stale process override.
    target = configured if owner else (os.getenv("QUNBIT_PUBLIC_ORIGIN") or configured)
    if target:
        target = valid_origin(target)
    relay = target if owner else ""
    local = not target or owner
    if not (args.solo_motor or args.abrir_panel) and not confirm_start(local):
        return
    if local:
        start_local_services()
        if relay:
            start_if_configured(ROOT, relay)
    if args.solo_motor and local:
        try:
            wait_for_shutdown()
        finally:
            shutdown()
    elif not args.solo_motor:
        try:
            open_panel(LOCAL_ORIGIN if local else target, local=local, relay=relay if local else "",
                       profile=ROOT / ".tools/qunbit-desktop/webview2",
                       reconnect=lambda: start_if_configured(ROOT, relay) if relay else False)
        finally:
            shutdown()


if __name__ == "__main__":
    try:
        run()
    except Exception as err:
        from tkinter import messagebox

        messagebox.showerror("Qunbit", str(err))
