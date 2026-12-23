"""Terminal local del propietario. El proceso de visualización sólo recibe lecturas."""

import ctypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
AUTHORITY = ROOT / "data/qunbit-v02"
TITLE = "Qunbit | Terminal del motor paper"
INTERVAL = 2.0
QPU = {
    "available": "Conectada, procesador disponible",
    "connecting": "Conectando",
    "reconnecting": "Reconectando",
    "queued": "Trabajo en cola",
    "running": "Trabajo en ejecución",
    "submitting": "Enviando trabajo",
    "quota_exhausted": "Cuota gratuita agotada",
    "quota_unverified": "Cuota pendiente de verificar",
    "unconfigured": "Pendiente de configurar",
    "credentials_required": "Acceso pendiente de renovar",
    "open_plan_required": "Se requiere el plan gratuito",
}


def collect(directory, engine=None):
    """Un snapshot breve del diario, y señales de salud ya calculadas por la autoridad."""
    data = {"created": time.time(), "cycle": None, "trades": []}
    try:
        uri = (Path(directory) / "paper_v2.sqlite3").resolve().as_uri() + "?mode=ro"
        with closing(
            sqlite3.connect(uri, uri=True, timeout=0.25, isolation_level=None)
        ) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            result = db.execute(
                "SELECT id,at,equity FROM cycles ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if result:
                data["cycle"], data["cycle_at"], data["equity_cents"] = result
            row = db.execute("SELECT units FROM wallet WHERE asset='CHF'").fetchone()
            if row:
                data["cash_cents"] = row[0]
            row = db.execute(
                "SELECT halted, length(coalesce(problem,''))>0 FROM portfolio WHERE id=1"
            ).fetchone()
            if row:
                data["halted"], data["incident"] = row
            native = db.execute(
                "SELECT at,asset,side,gross,'automatic' FROM fills ORDER BY at DESC,id DESC LIMIT 4"
            ).fetchall()
            markets = db.execute("""SELECT f.at,f.market_key,f.side,f.gross,f.origin FROM market_fills f
                                  ORDER BY f.at DESC,f.rowid DESC LIMIT 4""").fetchall()
            data["trades"] = sorted(native + markets, key=lambda r: r[0], reverse=True)[
                :4
            ]
    except sqlite3.Error, OSError:
        data["database_issue"] = True
    universe = getattr(engine, "universe", None)
    if universe is not None:
        rate = dict(universe.rate)
    else:
        rate = {}
        try:
            with (Path(directory) / "market-universe-counters.json").open(
                "rb"
            ) as stream:
                raw = stream.read(16385)
            if len(raw) <= 16384:
                rate = json.loads(raw)["rate"]
        except OSError, ValueError, TypeError, KeyError:
            pass
    data["round"] = {
        k: rate.get(k)
        for k in (
            "ended_at",
            "observed_products",
            "compared_products",
            "noncomparable_products",
        )
    }
    health = (
        getattr(
            getattr(getattr(engine, "registry", None), "physical", None), "health", {}
        )
        or {}
    )
    data["qpu"] = {
        k: health.get(k)
        for k in (
            "status",
            "last_contact_at",
            "active_job_id",
            "backend",
            "next_retry_at",
            "consecutive_failures",
        )
    }
    data["weekly"] = dict(getattr(getattr(engine, "weekly_forward", None), "status", {}))
    return data


def date_text(value):
    try:
        if not value:
            return "sin datos"
        date = (
            datetime.fromisoformat(value)
            if isinstance(value, str)
            else datetime.fromtimestamp(value)
        )
        return date.astimezone().strftime("%d/%m %H:%M:%S")
    except ValueError, TypeError, OSError, OverflowError:
        return "sin datos"


def freshness(at, now, limit):
    if not isinstance(at, (float, int)) or not at:
        return "sin datos"
    age = now - at
    if age < -2:
        return "reloj adelantado"
    return ("desactualizado" if age > limit else "vigente") + f" · {max(0, int(age))} s"


def safe_label(value):
    return "".join(c for c in str(value or "") if c.isprintable())[:72] or "sin datos"


def display_text(record, now):
    data = record or {}
    status = (
        "en pausa"
        if data.get("halted")
        else "en seguimiento"
        if data.get("cycle")
        else "sin datos"
    )
    market = data.get("round", {})
    qpu = data.get("qpu", {})

    def money(k):
        amount = data.get(k)
        return f"{amount / 100:,.2f} CHF" if isinstance(amount, int) else "sin datos"

    lines = [
        TITLE,
        f"Hora local {date_text(now)}   |   Latido del monitor {freshness(data.get('created'), now, 8)}",
        "",
        f"Motor paper {status}   |   Ciclo {data.get('cycle') or 'sin datos'}   |   {date_text(data.get('cycle_at'))}",
        "Última valoración " + freshness(data.get("cycle_at"), now, 45),
        f"Patrimonio en el último ciclo {money('equity_cents')}   |   Efectivo registrado {money('cash_cents')}",
    ]
    if data.get("database_issue") or data.get("incident"):
        lines.append("Incidencia de datos registrada en el motor.")
    lines += [
        "",
        "MERCADOS · última ronda por producto",
        f"Recepción {date_text(market.get('ended_at'))}   |   {freshness(market.get('ended_at'), now, 90)}",
        "   ".join(
            f"{label} {market.get(k) if market.get(k) is not None else 'sin datos'}"
            for label, k in (
                ("Observados", "observed_products"),
                ("Comparados", "compared_products"),
                ("Sin comparación", "noncomparable_products"),
            )
        ),
        "",
        "IBM QUANTUM · conexión del proveedor",
        QPU.get(qpu.get("status"), "Sin lectura de IBM")
        + "   |   Última respuesta "
        + date_text(qpu.get("last_contact_at")),
    ]
    if qpu.get("backend"):
        lines.append("Procesador " + safe_label(qpu["backend"]))
    if qpu.get("active_job_id"):
        lines.append("Trabajo activo " + safe_label(qpu["active_job_id"]))
    if qpu.get("next_retry_at"):
        lines.append("Próximo intento " + date_text(qpu["next_retry_at"]))
    if qpu.get("consecutive_failures"):
        lines.append(
            "Consultas consecutivas fallidas " + str(qpu["consecutive_failures"])
        )
    providers = data.get("provider_monitor")
    if providers is not None:
        from backend.monitor_providers import PROVIDERS, epoch
        lines += ["", "PROVEEDORES Y PROCESADORES · lectura de diarios del HP"]
        statuses = {r["provider"]:r for r in providers["providers"]}
        for name in dict.fromkeys((*PROVIDERS, *statuses, *(r["provider"] for r in providers["receipts"]))):
            obs = statuses.get(name, {})
            at = providers.get("observed")
            fresh = bool(at and 0 <= now-at <= 120)
            job = obs.get("job_id")
            state = obs.get("state") or "Sin estado comunicado"
            active = fresh and job and any(t in state.lower() for t in ("en cola", "en ejecución", "en curso", "pendiente de resultado"))
            available = fresh and obs.get("ready")
            backend = obs.get("backend")
            if name == "IBM Quantum":
                at = epoch(qpu.get("last_contact_at"))
                fresh = bool(at and 0 <= now-at <= 330)
                job, backend = qpu.get("active_job_id"), qpu.get("backend")
                active = fresh and job and qpu.get("status") in ("queued","running")
                available = fresh and qpu.get("status") == "available"
                state = QPU.get(qpu.get("status"), "Sin estado comunicado")
            label = "ACTIVO" if active else "DISPONIBLE SEGÚN OBSERVADOR" if available else "ESTADO" if fresh else "SIN ESTADO VIGENTE"
            lines.append(f"{name} · {label} · {safe_label(state)}" + (" · "+safe_label(backend) if backend else "") +
                         (" · trabajo "+safe_label(job) if active else "") + (" · "+date_text(at) if at else ""))
            for r in providers["receipts"]:
                if r["provider"] == name:
                    lines.append("  HISTÓRICO · "+safe_label(r.get("device") or r["backend"])+" · "+safe_label(r["origin"])+" · "+
                                 date_text(r["at"])+" · "+safe_label(r["job"]))
    weekly = data.get("weekly", {})
    if weekly:
        equity = weekly.get("equity_at_daily_close_chf", {}).get("trend")
        lines += ["", "ESTUDIO SEMANAL · cartera paper independiente",
                  f"{safe_label(weekly.get('status'))}   |   Cierre {date_text(weekly.get('close_at'))}   |   "
                  + (f"{equity:.2f} CHF" if equity is not None else "Pendiente de valoración")]
    lines += ["", "ÚLTIMAS EJECUCIONES PAPER"]
    for at, asset, side, gross, origin in data.get("trades", []):
        lines.append(
            f"{date_text(at)}   {safe_label(asset)}   "
            + {"buy": "Compra", "sell": "Venta"}.get(side, "Sin lado")
            + f"   {gross / 100:,.2f} CHF   "
            + ("Manual" if origin == "manual" else "Automática")
        )
    if not data.get("trades"):
        lines.append("Aún sin ejecuciones disponibles.")
    return "\n".join(lines)


def spawn_console(directory):
    # The named event is inherited by the one child. Windows keeps its name
    # reserved until that child exits, even if the authority is restarted.
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    tag = hashlib.sha256(os.path.normcase(str(directory)).encode()).hexdigest()[:20]
    handle = kernel.CreateEventW(None, True, False, "Local\\QunbitMonitor-" + tag)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    try:
        if error == 183:
            return None  # ERROR_ALREADY_EXISTS
        os.set_handle_inheritable(handle, True)
        info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [handle]})
        executable = Path(getattr(sys, "_base_executable", None) or sys.executable)
        if executable.name.lower() == "pythonw.exe":
            executable = executable.with_name("python.exe")
        return subprocess.Popen(
            [str(executable), "-m", "backend.monitor", "--display"],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            startupinfo=info,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    finally:
        kernel.CloseHandle(handle)


class Monitor:
    def __init__(self, directory, engine, *, spawn=spawn_console, interval=INTERVAL):
        self.directory, self.engine = directory, engine
        self.spawn, self.interval = spawn, interval
        self.stop = threading.Event()
        self.thread = None
        self.child = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return self
        self.stop.clear()
        self.thread = threading.Thread(
            target=self._run, name="qunbit-terminal", daemon=True
        )
        self.thread.start()
        return self

    def _run(self):
        try:
            while not self.stop.is_set():
                try:
                    if self.child is not None and self.child.poll() is not None:
                        # Clean exit or Windows CTRL_C/CTRL_CLOSE: honor user closure.
                        # A nonzero crash (including TerminateProcess exit 1) is recoverable.
                        code = self.child.returncode
                        if code == 0 or (sys.platform == "win32" and code is not None
                                         and code & 0xFFFFFFFF == 0xC000013A):
                            self.stop.set()
                            break
                        previous = self.child
                        self.child = None
                        try:
                            previous.stdin.close()
                        except OSError:
                            pass
                    if self.child is None:
                        self.child = self.spawn(self.directory)
                    if self.child is not None:
                        frame = json.dumps(
                            collect(self.directory, self.engine),
                            ensure_ascii=True,
                            allow_nan=False,
                        )
                        self.child.stdin.write(frame.encode("ascii") + b"\n")
                        self.child.stdin.flush()
                except OSError, ValueError:
                    pass  # A manually closed console is reaped on the next poll.
                self.stop.wait(self.interval)
        finally:
            proc = self.child
            if proc is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait()
                self.child = None

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=3)
            if self.thread.is_alive():
                # Only our Popen process, never a PID found by name or by port.
                proc = self.child
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                self.thread.join()


_lock = threading.Lock()
_owner = None


def start_monitor(directory, engine=None):
    global _owner
    directory = Path(directory).resolve()
    if sys.platform != "win32" or directory != AUTHORITY.resolve():
        return None
    with _lock:
        if _owner is None or _owner.stop.is_set():
            _owner = Monitor(directory, engine).start()
        return _owner


def console():
    # A separate reader notices EOF immediately when the parent exits, and
    # permits the display to mark a stalled but still open pipe as stale.
    finished = threading.Event()
    latest = [None]

    def read():
        try:
            for line in sys.stdin.buffer:
                latest[0] = json.loads(line)
        except OSError, ValueError:
            pass
        finally:
            finished.set()

    if sys.platform != "win32" or sys.stdin.isatty():
        return
    kernel = ctypes.windll.kernel32
    kernel.SetConsoleTitleW(TITLE)
    with open("CONOUT$", "w", encoding="utf-8", buffering=1) as out:
        import msvcrt
        from ctypes import wintypes

        handle = wintypes.HANDLE(msvcrt.get_osfhandle(out.fileno()))
        mode = wintypes.DWORD()
        ansi = kernel.GetConsoleMode(
            handle, ctypes.byref(mode)
        ) and kernel.SetConsoleMode(handle, mode.value | 4)
        threading.Thread(target=read, daemon=True).start()
        from backend.monitor_providers import read as provider_report
        next_report = 0
        report = None
        while not finished.is_set():
            if time.monotonic() >= next_report:
                report = provider_report(AUTHORITY, time.time())
                next_report = time.monotonic() + 30
            frame = dict(latest[0] or {}, provider_monitor=report)
            out.write(
                ("\x1b[2J\x1b[H" if ansi else "\n")
                + display_text(frame, time.time())
                + "\n"
            )
            out.flush()
            finished.wait(1)


if __name__ == "__main__" and sys.argv[1:] == ["--display"]:
    console()
