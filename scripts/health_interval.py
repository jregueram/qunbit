"""Measure the paper service and its relay once from the Windows scheduled task."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import time
from urllib.request import urlopen

from backend.authority import exclusive

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/qunbit-v02"
PROFILE = ROOT / ".tools/qunbit-render"
LOCAL = "http://127.0.0.1:8765"
PUBLIC = "https://qunbit-relay.onrender.com"


def config(origin):
    try:
        with urlopen(origin + "/api/config", timeout=15) as response:
            data = json.loads(response.read(8193))
        if data.get("origin") == origin and data.get("mode") == "paper":
            return data
    except (OSError, ValueError):
        pass
    return {}


def ledger(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        connection.execute("BEGIN")
        cycle, at, equity, ms = connection.execute(
            "SELECT id, at, equity, duration_ms FROM cycles ORDER BY id DESC LIMIT 1"
        ).fetchone()
        held = connection.execute("SELECT halted FROM portfolio LIMIT 1").fetchone()[0]
        fills = {}
        for table in ("fills", "market_fills"):
            for side, count in connection.execute("SELECT side, count(*) FROM " + table + " GROUP BY side"):
                fills[side] = fills.get(side, 0) + count
    return dict(cycle=cycle, cycle_time=at, age_seconds=round(time.time()-at,2),
                cycle_ms=round(ms,2), equity_chf=equity/100, halted=bool(held), executions=fills)


def running(directory):
    try:
        with exclusive(directory):
            return False
    except RuntimeError:
        return True


def start_module(module, *args):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen([sys.executable, "-m", module, *args], cwd=ROOT,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def sample(previous):
    now = time.time()
    local, remote = config(LOCAL), config(PUBLIC)
    issues, actions = [], []
    result = dict(at=now, engine=local.get("ai_engine_version"), release=local.get("release_version"),
                  allocation=local.get("allocation_profile"), relay_engine=remote.get("ai_engine_version"),
                  relay_online=remote.get("engine_connected") is True)
    if not local:
        issues.append("motor_sin_respuesta")
    if local and local.get("allocation_profile") != "autonomous_paper":
        issues.append("perfil_paper_inesperado")
    if not result["relay_online"]:
        issues.append("pasarela_desconectada")
    elif result["relay_engine"] != result["engine"]:
        issues.append("versiones_sin_conciliar")
    try:
        result["ledger"] = ledger(DATA / "paper_v2.sqlite3")
        if result["ledger"]["age_seconds"] > 180:
            issues.append("ciclo_antiguo")
        if result["ledger"]["halted"]:
            issues.append("pausa_activa")
    except (OSError, sqlite3.Error, ValueError, TypeError):
        issues.append("diario_no_disponible")
    last = previous.get("last_repair", 0)
    if now-last >= 900 and issues and not (DATA / "maintenance-74.lock").exists():
        if not local and not running(DATA) and (DATA / "paper_v2.sqlite3").is_file():
            start_module("backend.server", "--autonomous-paper")
            actions.append("arranque_motor_paper")
        if local and not result["relay_online"] and all((PROFILE / n).is_file() for n in ("origin.txt","device.token")):
            if running(PROFILE):
                (PROFILE / "reconnect.request").touch()
                actions.append("solicitud_reconexion")
            else:
                start_module("infrastructure.render.connector", "run")
                actions.append("arranque_conector")
    result.update(issues=issues, actions=actions, last_repair=now if actions else last)
    return result


def main():
    folder = DATA / "monitor-30min"
    with exclusive(folder):
        latest = folder / "latest.json"
        try:
            previous = json.loads(latest.read_bytes())
        except (OSError, ValueError):
            previous = {}
        result = sample(previous)
        line = json.dumps(result, ensure_ascii=True)
        temp = latest.with_suffix(".tmp")
        temp.write_text(line, "utf8")
        temp.replace(latest)
        with (folder / (time.strftime("%Y-%m", time.gmtime()) + ".jsonl")).open("a",encoding="utf8") as stream:
            stream.write(line+"\n")
        print(line)


if __name__ == "__main__":
    main()
