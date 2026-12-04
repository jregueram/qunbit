"""Private controls for the Windows half-hour scheduler."""
import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Lock
from backend.identity import Denied
from scripts.codex_intervention import BASE, DEFAULTS, read, save

TASK="Qunbit - Intervencion Codex"
lock=Lock()


def invoke(command):
    return subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command","$ErrorActionPreference='Stop';"+command],
                          capture_output=True,text=True,timeout=12,check=True).stdout.strip()


def schedule_status():
    try:
        raw = invoke(
            f"$t=Get-ScheduledTask -TaskName '{TASK}';"
            "$next=($t | Get-ScheduledTaskInfo).NextRunTime;"
            "$epoch=if ($next -and $next.Year -gt 1970) { ([DateTimeOffset]$next).ToUnixTimeSeconds() };"
            "@{state=[string]$t.State;next=$epoch} | ConvertTo-Json -Compress"
        )
        return json.loads(raw)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"state": "Unknown", "next": None}


def panel():
    cfg=DEFAULTS|read("budget.json",{})
    with closing(sqlite3.connect((BASE/"history.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        history=[dict(id=i,started=t,state=s,tokens=k,summary=(BASE/f"reports/{i}.md").read_text(encoding="utf-8",errors="replace")[:2000]
                      if (BASE/f"reports/{i}.md").exists() else json.loads(r or "{}").get("reason",""),
                      error=json.loads(r or "{}").get("error")) for i,t,s,k,r in db.execute(
                          "SELECT id,started,state,tokens,report FROM cycles ORDER BY id DESC LIMIT 8")]
        week=db.execute("SELECT sum(called),sum(tokens) FROM cycles WHERE started>strftime('%s','now')-604800").fetchone()
    return dict(config=cfg,scheduler=schedule_status(),last=read("state.json",{}),history=history,weekly_calls=week[0],measured_tokens=week[1])


def control(body):
    with lock:
        cfg=DEFAULTS|read("budget.json",{})
        action=body.get("action")
        if action in ("pause","resume") and set(body)=={"action"}:
            cfg["enabled"]=action=="resume"
        elif action=="run" and set(body)=={"action"} and cfg["enabled"]:
            invoke("Start-ScheduledTask -TaskName '"+TASK+"'")
        elif action=="settings" and set(body)=={"action","minutes","weekly_calls"}:
            minutes,weekly=body["minutes"],body["weekly_calls"]
            if type(minutes)!=int or minutes not in (30,60,120) or type(weekly)!=int or not 0<=weekly<=336:
                raise Denied(400,"Intervalo o presupuesto fuera de rango")
            invoke(f"$t=New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes {minutes});Set-ScheduledTask -TaskName '{TASK}' -Trigger $t | Out-Null")
            cfg.update(minutes=minutes,weekly_calls=weekly)
        else:
            raise Denied(400,"Acción no disponible")
        save("budget.json",cfg)
    return {"ok":True}
