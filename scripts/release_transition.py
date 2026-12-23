"""Durable evidence for a specific signed release; observations never fabricate transitions."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from urllib.request import urlopen


def event(root, meta, target, phase, evidence, *, once=True):
    if not re.fullmatch(r"[a-f0-9]{64}",meta["sha256"]) or type(meta["versionCode"]) is not int:
        raise ValueError("Release identity is incomplete")
    folder = root / "data/qunbit-v02/delivery-history"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "transitions.sqlite3"
    now = time.time()
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS events (
                   id INTEGER PRIMARY KEY, version INTEGER NOT NULL, sha TEXT NOT NULL,
                   target TEXT NOT NULL, phase TEXT NOT NULL, utc TEXT NOT NULL, at REAL NOT NULL, evidence TEXT NOT NULL,
                   unique_once TEXT UNIQUE)""")
        value=(meta["versionCode"],meta["sha256"],target,phase)
        key="/".join(map(str,value)) if once else None
        changed=db.execute("INSERT INTO events(version,sha,target,phase,utc,at,evidence,unique_once) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(unique_once) DO NOTHING",
            (*value,datetime.fromtimestamp(now,timezone.utc).isoformat(),now,
             json.dumps(evidence,sort_keys=True,ensure_ascii=True,allow_nan=False),key))
        return bool(changed.rowcount)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def snapshot(root):
    from scripts.package import DASHBOARD
    def file_hashes(names):
        hashes={n:digest(root/n) if (root/n).is_file() else None for n in sorted(names)}
        return {"files":hashes,"sha256":hashlib.sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()}
    desk=file_hashes(set(DASHBOARD)|{"Qunbit.pyw","InvestAI.pyw"})
    if os.name=="nt":
        try:
            p=subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",
                    "@(Get-Process -Name pythonw -ErrorAction SilentlyContinue | Where-Object {$_.MainWindowTitle -match '^Qunbit' -and $_.Responding}).Count"],
                    check=True,capture_output=True,text=True,timeout=8)
            desk["responsive_windows"]=int(p.stdout.strip())
        except (OSError,ValueError,subprocess.SubprocessError):
            desk["responsive_windows"]=None
    server=file_hashes({"backend/server.py"})
    try:
        with urlopen("http://127.0.0.1:8765/api/config",timeout=4) as stream:
            cfg=json.load(stream)
        with urlopen("http://127.0.0.1:8765/healthz",timeout=4) as stream:
            server["health"]=json.load(stream).get("status")
        server.update(engine=cfg.get("ai_engine_version"),version=cfg.get("release_version"),mode=cfg.get("mode"))
    except (OSError,ValueError,KeyError) as err:
        server["error"]=type(err).__name__
    return {"desktop":desk,"server":server}


def capture_before(root,meta):
    states=snapshot(root)
    for key,observed in states.items():
        event(root,meta,key,"before",observed)
    return states


def record_host_verified(root,meta,host):
    observed=snapshot(root)
    for key,ok in (("desktop","files_verified"),("server","healthy")):
        info=(host or {}).get(key,{})
        if info.get("state")!=ok:continue
        if key=="desktop" and "responsive_windows" in observed[key] and observed[key]["responsive_windows"]!=1:continue
        if key!="server" or observed[key].get("version")==meta["versionName"]:
            event(root,meta,key,"verified",dict(observed[key],audit=info))


def android_health(root,meta,serial,observed_at,run):
    """Use the app's signed-in report and package/process observations without launching UI."""
    package="ch.investai.terminal"
    try:
        pid=(run(root,"-s",serial,"shell","pidof",package,timeout=5) or "").strip()
        process_running=bool(re.fullmatch(r"[0-9]+(?: [0-9]+)*",pid))
    except (OSError,subprocess.SubprocessError,ValueError):
        process_running=None
    import hmac
    import secrets
    challenge=secrets.token_hex(32)
    proof=None
    for command in (("service",package+"/.PeerService"),(package+"/.TerminalActivity",)):
        if process_running is not True:break
        try:
            output=run(root,"-s",serial,"shell","dumpsys","activity",*command,"qunbit-usb-proof",challenge,timeout=5)
            match=re.search(r"(?m)^\s*QUNBIT_USB_PROOF=([a-f0-9]{64})\s*$",output)
            if match:
                proof=match[1]
                break
        except (OSError,subprocess.SubprocessError,ValueError):
            pass
    authenticated=False
    found=None
    if proof is not None:
        try:
            repo=(root/"data/qunbit-v02/qwen-devices.sqlite3").resolve()
            with closing(sqlite3.connect(repo.as_uri()+"?mode=ro",uri=True,timeout=2)) as conn:
                rows=conn.execute("SELECT device,max(reported) FROM android_versions WHERE code=? AND version=? AND reported BETWEEN ? AND ? GROUP BY device",
                    (meta["versionCode"],meta["versionName"],observed_at-900,observed_at))
                for device,reported in rows:
                    expected=hmac.new(device.encode("ascii"),("Qunbit USB health v1:"+challenge).encode("ascii"),hashlib.sha256).hexdigest()
                    if hmac.compare_digest(expected,proof):
                        authenticated=True
                        found=reported
                        break
        except (OSError,sqlite3.Error,TypeError,ValueError,UnicodeError):
            pass
    return {"process_running":process_running,"authenticated_report":authenticated,
            "usb_installation_challenge":proof is not None,"reported_at":found,"observed_at":observed_at}


def notice(root,meta,target,reason):
    if not event(root,meta,target,"manual_notice",{"reason":reason}):
        return
    # A stable local notice survives a closed desktop. A passive Windows balloon is optional.
    from scripts.tablet_delivery import atomic_file
    folder=root/"data/qunbit-v02/delivery-history"
    name=f"{meta['versionCode']}-{meta['sha256']}-{target}-notice.json"
    atomic_file(folder/name,body=dict(target=target,version=meta["versionName"],reason=reason,observed_at=time.time()))
    if os.name=="nt":
        # Only fixed target labels and integer version codes enter the shell.
        label={"tablet":"Xiaomi","redmi":"Redmi","desktop":"HP","server":"HP"}.get(target,"Qunbit")
        message=f"Qunbit {int(meta['versionCode'])}. Revisa la entrega en {label}."
        command=("Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;"
                 "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
                 "$n.Visible=$true;$n.ShowBalloonTip(6000,'Qunbit','"+message+"',[System.Windows.Forms.ToolTipIcon]::Info);"
                 "Start-Sleep -Seconds 7;$n.Dispose()")
        try:
            subprocess.Popen(["powershell.exe","-NoProfile","-NonInteractive","-Command",command],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        except OSError:
            pass
