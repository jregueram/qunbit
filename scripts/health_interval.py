"""Measure the paper service and its relay once from the Windows scheduled task."""
import json
import os
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
import time
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler

from backend.authority import exclusive
from scripts.specialized_maintenance import detached_env, specialized_operation

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/qunbit-v02"
LOCAL = "http://127.0.0.1:8765"
def configured_public(root=ROOT):
    from infrastructure.tailscale.bridge import valid_origin
    try:return valid_origin((Path(root)/"config/public-origin.txt").read_text("ascii").strip())
    except (OSError,ValueError):return None

PUBLIC = configured_public()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def config(origin):
    if not origin or origin not in (LOCAL, PUBLIC):
        return {}
    url = origin + "/api/config"
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(url, timeout=15) as response:
            if response.geturl() != url:
                return {}
            raw = response.read(8193)
        if len(raw) > 8192:
            return {}
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("origin") == origin and data.get("mode") == "paper":
            return data
    except (OSError, ValueError):
        pass
    return {}


def qpu_health(directory, now):
    names = ("study_health", "ibm_cycle_health", "dispatch_health")
    result = {"healthy": False, "states": {}}
    try:
        path = (directory / "qpu-expansion.sqlite3").resolve()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute("SELECT name, at, body FROM expansion_stats WHERE name IN (?,?,?)", names)
            for name, at, body in rows:
                age = now - float(at)
                state = json.loads(body).get("state")
                # Do not disclose raw provider details.
                result["states"][name] = {"age_seconds": round(age, 2),
                    "fresh": 0 <= age <= 300,
                    "state": state if state in ("ok", "cooldown", "error", "running", "busy", "deferred") else "other"}
        result["healthy"] = all(result["states"].get(n, {}).get("fresh") and
                               result["states"][n]["state"] not in ("error", "other") for n in names)
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, OverflowError):
        result["reason"] = "unavailable"
    return result


def ledger(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
        connection.execute("BEGIN")
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone():
            active=connection.execute("SELECT plan_sha,state FROM native_epoch WHERE id=1").fetchone()
            if active and active[1]=="operational_paper":
                row=connection.execute("SELECT id,started,finished,equity_usd,status FROM native_runtime_cycles WHERE epoch_sha=? AND finished IS NOT NULL ORDER BY id DESC LIMIT 1",(active[0],)).fetchone()
                if not row:raise ValueError("native cycle unavailable")
                cycle,start,at,equity,status=row
                halted=connection.execute("SELECT halted FROM native_control WHERE id=1 AND epoch_sha=?",(active[0],)).fetchone()
                if halted is None:raise ValueError("native control unavailable")
                fills=dict(connection.execute("SELECT json_extract(receipt,'$.fill.side'),count(*) FROM native_order_fills GROUP BY 1"))
                return dict(cycle=cycle,cycle_time=at,age_seconds=round(time.time()-at,2),cycle_ms=round((at-start)*1000,2),
                            equity_usd=float(equity) if equity is not None else None,reference="USD",status=status,
                            valuation_fresh=status=="observed" and equity is not None,halted=bool(halted[0]),executions=fills)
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
                     stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True, env=detached_env())


def sample(previous):
    now = time.time()
    local, remote = config(LOCAL), config(PUBLIC)
    issues, actions = [], []
    result = dict(at=now, engine=local.get("ai_engine_version"), release=local.get("release_version"),
                  allocation=local.get("allocation_profile"), relay_engine=remote.get("ai_engine_version"),
                  relay_online=remote.get("engine_connected") is True, gateway_origin=PUBLIC)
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
        if result["ledger"].get("reference")=="USD" and not result["ledger"].get("valuation_fresh"):
            issues.append("valoracion_nativa_no_disponible")
    except (OSError, sqlite3.Error, ValueError, TypeError):
        issues.append("diario_no_disponible")
    result["qpu_health"] = qpu_health(DATA, now)
    if not result["qpu_health"]["healthy"]:
        issues.append("qpu_observer_unhealthy")
    last = previous.get("last_repair", 0)
    engine_missing = not local and (DATA / "paper_v2.sqlite3").is_file()
    if now-last >= 900 and engine_missing and not (DATA / "maintenance-74.lock").exists():
        with specialized_operation(DATA / "maintenance-coordination", "recuperacion-monitor-30min") as gate:
            if not gate.acquired:
                result["repair_deferred"] = gate.reason
            elif (DATA / "maintenance-74.lock").exists():
                result["repair_deferred"] = "maintenance_marker"
            elif engine_missing and not config(LOCAL) and not running(DATA):
                start_module("backend.server", "--autonomous-paper")
                actions.append("arranque_motor_paper")
            if gate.acquired:
                result["repair_operation_id"] = gate.operation_id
    result.update(issues=issues, actions=actions, last_repair=now if actions else last)
    return result


def delivery_followup(root):
    from scripts import tablet_delivery
    try:
        if not tablet_delivery.pending(root):
            return None
        outcome = tablet_delivery.resume(root) or {}
        if outcome.get("deferred"):
            return {"state": "pendiente", "deferred": outcome["deferred"]}
        states = {name: item["state"] for name, item in outcome.items()
                  if name in tablet_delivery.TAILNET_TARGETS and isinstance(item, dict) and "state" in item}
        return {"state": "pendiente" if tablet_delivery.pending(root) else "comprobado",
                "devices": states}
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        return {"state": "incidencia", "error": type(error).__name__}


def main():
    folder = DATA / "monitor-30min"
    with exclusive(folder):
        latest = folder / "latest.json"
        try:
            previous = json.loads(latest.read_bytes())
        except (OSError, ValueError):
            previous = {}
        result = sample(previous)
        delivery = delivery_followup(ROOT)
        if delivery is not None:
            result["delivery"] = delivery
        line = json.dumps(result, ensure_ascii=True)
        temp = latest.with_suffix(".tmp")
        temp.write_text(line, "utf8")
        temp.replace(latest)
        with (folder / (time.strftime("%Y-%m", time.gmtime()) + ".jsonl")).open("a",encoding="utf8") as stream:
            stream.write(line+"\n")
        print(line)


if __name__ == "__main__":
    main()
