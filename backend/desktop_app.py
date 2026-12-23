"""Ventana Windows de Qunbit. El contenido lo sirve la misma aplicación que la tablet."""

import json
from pathlib import Path
import sys
import threading
import time
from urllib.request import Request, urlopen


def confirm_start(hosts_engine):
    detail = (
        "Qunbit utilizará el motor paper de este HP. Si ya está en marcha, continuará "
        "con la misma cartera. Se comprobará la conexión con la tablet."
        if hosts_engine else "Se abrirá el panel de tu cuenta desde el servidor configurado."
    )
    if sys.platform == "win32":
        import ctypes
        # An ownerless user-initiated prompt must surface even when the previous
        # foreground window was the browser, a console or a different desktop app.
        options = 0x0001 | 0x0040 | 0x0100 | 0x10000 | 0x40000
        return ctypes.windll.user32.MessageBoxW(None, detail + "\n\nPulsa Aceptar para conectar.",
                                                "Qunbit · Conectar este HP con la tablet", options) == 1
    from tkinter import Tk, messagebox

    parent = Tk()
    parent.withdraw()
    try:
        return messagebox.askokcancel("Abrir Qunbit", "¿Abrir Qunbit ahora?\n\n" + detail,
                                      parent=parent, default="cancel")
    finally:
        parent.destroy()


def available(origin, *, remote, timeout):
    request = Request(origin + "/api/config", headers={"Cache-Control": "no-cache", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read(8193))
        return (isinstance(data, dict) and data.get("origin") == origin
                and data.get("mode") == "paper" and isinstance(data.get("owner_exists"), bool)
                and (not remote or data.get("engine_connected") is True))
    except (OSError, ValueError):
        return False


def local_status(origin):
    """Distinguish a delayed, validated paper configuration response from failure."""
    start = time.monotonic()
    ready = available(origin, remote=False, timeout=10)
    elapsed = time.monotonic() - start
    if not ready:
        return False, "HP sin respuesta"
    return True, "HP en paper (respuesta lenta)" if elapsed > 2 else "HP en paper"


def dashboard_stamp(directory):
    """Read metadata for the installed web client, including added or removed assets."""
    files = []
    for path in sorted(directory.rglob("*")):
        if path.suffix in {".html", ".js", ".css"} and path.is_file():
            stat = path.stat()
            files.append((path.relative_to(directory).as_posix(), stat.st_mtime_ns, stat.st_size))
    return tuple(files)


def refresh_installed_panel(window, previous, current, expected_origin):
    if current == previous or not current:
        return previous
    # Keep route, cookies and storage. Hold a pending update while a form is being edited.
    script = """(() => {
        if (location.origin !== ORIGIN || document.readyState !== 'complete') return false;
        const dirty = [...document.querySelectorAll('input,textarea,select,[contenteditable=true]')]
          .some(e => {
            if (!e.getClientRects().length || e.disabled) return false;
            if (e.matches(':focus') || e.isContentEditable) return true;
            if (e.matches('select')) {
              const initial = [...e.options].findIndex(o => o.defaultSelected);
              return e.selectedIndex !== Math.max(initial, 0);
            }
            if (e.matches('[type=checkbox],[type=radio]')) return e.checked !== e.defaultChecked;
            return e.value !== e.defaultValue;
          });
        if (dirty) return false;
        setTimeout(() => location.reload(), 0);
        return true;
    })()""".replace("ORIGIN", json.dumps(expected_origin))
    return current if window.evaluate_js(script) is True else previous


def open_panel(origin, *, local, relay, profile, reconnect):
    import webview
    from webview.menu import Menu, MenuAction

    profile.mkdir(parents=True, exist_ok=True)
    dashboard = Path(__file__).resolve().parents[1] / "dashboard"
    installed = dashboard_stamp(dashboard) if local else ()
    icon = profile.parent / "qunbit.ico"
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Qunbit.Desktop")
    window = webview.create_window("Qunbit", origin, width=1280, height=800,
                                   min_size=(760, 520), background_color="#111611", text_select=True)
    closed = threading.Event()
    requested = threading.Event()
    display_status = threading.Event()
    requested.set()
    remote = relay or ("" if local else origin)

    def monitor():
        nonlocal installed
        tablet = ""
        while not closed.is_set():
            hp_ready, hp = local_status(origin) if local else (False, "Cliente remoto")
            if hp_ready:
                try:
                    installed = refresh_installed_panel(window, installed, dashboard_stamp(dashboard), origin)
                except Exception:  # WebView may be navigating while the monitor checks.
                    pass
            if requested.is_set():
                requested.clear()
                if remote:
                    # Keep the window caption stable while checking connectivity.
                    # Never poll the public gateway continually while the app is idle.
                    verified = available(remote, remote=True, timeout=23)
                    if not verified and hp_ready and not closed.is_set():
                        reconnect()
                    deadline = time.monotonic() + 55
                    while not verified and time.monotonic() < deadline and not closed.wait(3):
                        verified = available(remote, remote=True, timeout=20)
                    tablet = ("Acceso remoto verificado" if verified else "Acceso remoto sin confirmar")
                    tablet += " " + time.strftime("%H:%M:%S")
            if closed.is_set():
                return
            if display_status.is_set():
                display_status.clear()
                if sys.platform == "win32":
                    ctypes.windll.user32.MessageBoxW(None, hp + "\n" + tablet, "Qunbit", 0x40)
            # Only the local process is monitored continuously.
            requested.wait(20)

    def close_monitor():
        closed.set()
        requested.set()

    def request_status():
        display_status.set()
        requested.set()

    window.events.closed += close_monitor
    menu = [Menu("Conexión", [MenuAction("Comprobar el acceso remoto", request_status)])] if remote else []
    webview.start(monitor, gui="edgechromium", private_mode=False, storage_path=str(profile), menu=menu,
                  icon=str(icon) if icon.is_file() else None)
