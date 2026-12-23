"""Read-only measurements for the seven-day paper trial; Windows runs this every 5 minutes."""
import datetime as dt
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import time
from contextlib import closing
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data/qunbit-v02"
REPORTS = ROOT / "data/weekly-operations-20261204"


def read(name, statement, params=()):
    uri = (DATA / name).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        return db.execute(statement, params).fetchall()


def sample():
    now = time.time()
    result = {"at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
              "free_gib": round(shutil.disk_usage(ROOT).free / 2**30, 1)}
    try:
        with urlopen("http://127.0.0.1:8765/healthz", timeout=4) as response:
            result["healthy"] = json.load(response).get("status") == "ok"
    except (OSError, ValueError):
        result["healthy"] = False
    if not result["healthy"]:
        # Leave a slow or occupied listener alone; the engine also holds its own singleton lock.
        with socket.socket() as probe:
            probe.settimeout(2)
            if probe.connect_ex(("127.0.0.1", 8765)) == 10061:
                subprocess.Popen([str(ROOT/".venv/Scripts/pythonw.exe"), "-m", "backend.server",
                                  "--autonomous-paper"], cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
                result["recovery"] = "paper_start_requested"
    queries = {
        "scan": ("paper_v2.sqlite3", "SELECT cycle,at,feasible FROM scans ORDER BY cycle DESC LIMIT 1"),
        "wallet": ("paper_v2.sqlite3", "SELECT asset,units FROM wallet WHERE units!=0"),
        "venues": ("paper_v2.sqlite3", """SELECT substr(market_key,1,instr(market_key,':')-1),side,count(*),sum(fee)
            FROM market_fills WHERE origin='automatic' GROUP BY 1,2"""),
        "core": ("paper_v2.sqlite3", "SELECT side,count(*),sum(fee) FROM fills GROUP BY side"),
        "peers": ("qwen-devices.sqlite3", "SELECT substr(device,-6),max(last_seen) FROM devices GROUP BY device"),
        "measured_votes": ("qwen-final.sqlite3", """SELECT substr(device,-6),count(*),sum(inference_ms)
            FROM peer_timings WHERE inference_ms IS NOT NULL GROUP BY device"""),
    }
    for key, args in queries.items():
        try:
            result[key] = read(*args)
        except sqlite3.Error as exc:
            result[key + "_error"] = str(exc)
    if result.get("scan"):
        result["scan_age_s"] = round(now-result["scan"][0][1])
    return result


if __name__ == "__main__":
    REPORTS.mkdir(exist_ok=True, parents=True)
    with (REPORTS/"checks.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(sample(), ensure_ascii=False) + "\n")
