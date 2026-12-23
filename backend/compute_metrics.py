"""Low-frequency, private, read-only measurements for the owner panel."""
import ctypes
import json
import os
import shutil
import subprocess
import time
from urllib.request import urlopen

from scripts.compute_campaign import evaluate

_prior=None


def measurements():
    global _prior
    data={"threads":os.cpu_count(),"temperature":None,"npu_load":None,"energy_kwh":None}
    if os.name=="nt":
        memory=(ctypes.c_ulonglong*8)()
        memory[0]=ctypes.sizeof(memory)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
            data.update(ram_mib=memory[1]>>20,free_mib=memory[2]>>20)
        counter=[ctypes.c_ulonglong() for _ in range(3)]
        if ctypes.windll.kernel32.GetSystemTimes(*(ctypes.byref(n) for n in counter)):
            idle,k,u=(n.value for n in counter)
            if _prior and k+u>_prior[1]:
                data["cpu_pct"]=round(100*(1-(idle-_prior[0])/(k+u-_prior[1])),1)
            _prior=(idle,k+u)
    if shutil.which("nvidia-smi"):
        try:
            fields="name,memory.total,memory.used,temperature.gpu,utilization.gpu,power.draw,power.limit"
            line=subprocess.check_output(["nvidia-smi","--query-gpu="+fields,"--format=csv,noheader,nounits"],
                text=True,timeout=3,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).splitlines()[0]
            name,ram,used,temp,gpu,w,limit=line.split(", ")
            data.update(gpu=name,vram_mib=int(ram),used_mib=int(used),temperature=int(temp),gpu_pct=int(gpu))
            if 0<float(w)<=float(limit):data["gpu_w"]=float(w)
        except (OSError,subprocess.SubprocessError,ValueError,IndexError):pass
    try:
        with urlopen("http://127.0.0.1:11434/api/ps",timeout=1) as res:
            data["ollama"]=[{"model":x["model"],"vram_mib":x.get("size_vram",0)//1048576}
                            for x in json.loads(res.read(100000))["models"]]
    except (OSError,ValueError,TypeError,KeyError):pass
    return data


def guarded_period(root, state):
    """Only reconciled automatic episodes beginning after a flat cutover."""
    from decimal import Decimal
    from pathlib import Path
    from scripts.compute_campaign import metrics
    path = Path(root)/"entry-guard19-start.json"
    if not path.is_file():
        return None
    try:
        start = json.loads(path.read_text(encoding="utf8"))
        if (start["epoch"] != state["epoch"] or start["cycle"] > state["cycle"]
                or start["at"] > state["at"]):
            return None
        eligible = [x["net_usd"] for x in state["episodes"]
                    if x["automatic"] and x["start"] >= start["at"]]
        result = metrics(eligible)
        recovered = (not state["open_positions"] and result["wins"] >= 3
                     and result["net_usd"] > 0
                     and Decimal(state["cash_usd"]) > Decimal(state["initial_usd"]))
        return dict(result, since=start["at"], initial_cash=start["cash_usd"],
                    campaign_start=state["initial_usd"], recovered=recovered)
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
        return None


def panel(root):
    from scripts.compute_baseline import read
    from contextlib import closing
    data=measurements()
    state=evaluate(root)
    data["paper"]=dict(state["all"],guard19=guarded_period(root,state),cash_usd=state["cash_usd"],positions=len(state["open_positions"]),
                       fees=state["fees"],fx_fee_usd=state["fx_fee_usd"])
    with closing(read(root,"agent-advisory")) as db:
        data["active_roles"],data["completed_24h"]=db.execute("""SELECT count(distinct role),count(*)
            FROM role_receipts WHERE finished>? AND state='completed'""",(time.time()-86400,)).fetchone()
    with closing(read(root,"native-horizons-v95")) as db:
        data["recent"]=[dict(minutes=h//60,n=n,priced=m,mae_pp=round(e*100,5) if m else None)
          for h,n,m,e in db.execute("""SELECT horizon,count(*),count(realized),avg(abs(realized-predicted))
            FROM (SELECT horizon,realized,predicted FROM forecasts ORDER BY rowid DESC LIMIT 12000)
            GROUP BY horizon""")]
    return data

