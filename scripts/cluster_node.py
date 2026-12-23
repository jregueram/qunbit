#!/usr/bin/env python3
"""Qunbit Compute native auxiliary client; HTTPS and fixed public kernels only."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from getpass import getpass
from http.client import HTTPSConnection
from multiprocessing import get_context
from contextlib import ExitStack
from concurrent.futures.process import BrokenProcessPool
import json
import os
import re
import platform
import subprocess
from pathlib import Path
import secrets
import socket
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler

ROOT = Path(os.environ.get("QUNBIT_COMPUTE_HOME", Path.home()/".config"/"qunbit-compute"))
CONFIG = ROOT/"node.json"
STATUS = ROOT/"status.json"
try:
    from . import quant_kernel, risk_kernel
except ImportError:
    import quant_kernel, risk_kernel
KINDS = {"public_return_summary_v1","public_history_5m_v1","public_news_overlap_v1",quant_kernel.KIND,risk_kernel.KIND}

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def origin(value):
    s=urlsplit(value.strip())
    if s.scheme!="https" or not s.hostname or s.username or s.password or s.query or s.fragment or s.path not in ("","/"):
        raise ValueError("Usa el origen HTTPS privado de Qunbit, sin ruta.")
    return s.scheme+"://"+s.netloc

def api(base, action, body):
    url=origin(base)+"/api/cluster/"+action
    req=Request(url,data=json.dumps(body,separators=(",",":")).encode(),
        headers={"Content-Type":"application/json","Origin":origin(base)},method="POST")
    opener=build_opener(NoRedirect(),HTTPSHandler(context=ssl.create_default_context()))
    with opener.open(req,timeout=12) as res:
        data=res.read(131073)
        if len(data)>131072: raise ValueError("Respuesta demasiado grande")
        return json.loads(data)

def atomic(path, obj):
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    if os.name!="nt": os.chmod(ROOT,0o700)
    tmp=path.with_suffix(".tmp")
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(obj,f,ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    if os.name!="nt": os.chmod(tmp,0o600)
    os.replace(tmp,path)

def pair(base,label):
    base=origin(base)
    if CONFIG.exists(): raise SystemExit("Ya existe una vinculacion. Revoca el nodo anterior antes de sustituirla.")
    code=getpass("Codigo de un solo uso del centro de control: ").strip()
    token=secrets.token_hex(32)
    result=api(base,"enroll",{"code":code,"credential":token,"label":label})
    atomic(CONFIG,{"origin":base,"credential":token,"id":result["id"],"profile":result["profile"]})
    print("Vinculacion confirmada:",result["id"],result["profile"])

def interactive():
    # Only idle time, never names, keystrokes or window titles. Unknown -> shared.
    try:
        if platform.system()=="Linux":
            raw=subprocess.check_output(["gdbus","call","--session","--dest","org.gnome.Mutter.IdleMonitor",
                "--object-path","/org/gnome/Mutter/IdleMonitor/Core","--method",
                "org.gnome.Mutter.IdleMonitor.GetIdletime"],timeout=.6,stderr=subprocess.DEVNULL,text=True)
            return int(re.search(r"uint64 ([0-9]+)",raw)[1])<120000
        if platform.system()=="Windows":
            import ctypes
            buf=(ctypes.c_uint32*2)(8,0)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(buf)):
                return ((ctypes.windll.kernel32.GetTickCount()-buf[1])&0xffffffff)<120000
        if platform.system()=="Darwin":
            raw=subprocess.check_output(["ioreg","-c","IOHIDSystem"],timeout=1,text=True)
            return int(re.search(r'"HIDIdleTime" = ([0-9]+)',raw)[1])<120000000000
    except (OSError,ValueError,TypeError,subprocess.SubprocessError,AttributeError):
        pass
    return True


def telemetry():
    try:
        import psutil
    except ImportError as e:
        raise RuntimeError("Instala python3-psutil (Debian) o psutil (Windows).") from e
    logical=os.cpu_count() or 1
    if hasattr(os,"sched_getaffinity"): logical=len(os.sched_getaffinity(0))
    b=psutil.sensors_battery() if hasattr(psutil,"sensors_battery") else None
    temp=None
    try:
        sensors=psutil.sensors_temperatures() if hasattr(psutil,"sensors_temperatures") else {}
        vals=[x.current for k,v in sensors.items() if any(q in k.lower() for q in ("coretemp","k10temp","cpu","x86_pkg","zenpower"))
              for x in v if 0<=x.current<=125]
        if vals:temp=round(max(vals))
    except (OSError,ValueError,AttributeError):
        pass
    return dict(threads=min(256,logical),free_mib=min(2097152,psutil.virtual_memory().available//1048576),
        temp_c=temp,plugged=b.power_plugged if b else None,
        battery_pct=round(b.percent) if b else None,cpu_pct=round(psutil.cpu_percent(interval=.15)),
        quant_grid_v1=True,risk_lab_v1=True,protocol=2,interactive=interactive(),
        ram_mib=min(2097152,psutil.virtual_memory().total//1048576),
        physical=min(256,psutil.cpu_count(logical=False) or logical),
        os=platform.system() if platform.system() in ("Windows","Linux","Darwin") else "other")

def solve(job):
    kind=job["kind"]; p=job["payload"]
    if kind not in KINDS or not isinstance(p,dict):raise ValueError("Tipo no permitido")
    if kind==risk_kernel.KIND:
        result=risk_kernel.solve(p)
    elif kind==quant_kernel.KIND:
        result=quant_kernel.solve(p)
    elif kind=="public_news_overlap_v1":
        rows=p.get("rows")
        if not isinstance(rows,list) or not 1<=len(rows)<=48:raise ValueError("Filas")
        if not all(isinstance(r,list) and 2<=len(r)<=25 and all(type(x) is int and 0<=x<=1152 for x in r)
                   and r[0]<32 and r[1:]==sorted(set(r[1:])) for r in rows):raise ValueError("Tokens")
        sets=[set(r[1:]) for r in rows]
        result=dict(articles=len(rows),similar_pairs=sum(5*len(a&b)>=3*len(a|b) for i,a in enumerate(sets) for b in sets[:i]),
                    topics=[sum(bool(r[0]&(1<<i)) for r in rows) for i in range(5)])
    else:
        v=p.get("returns_bp")
        lo,hi=(1,32) if kind=="public_return_summary_v1" else (32,141)
        if not isinstance(v,list) or not lo<=len(v)<=hi or not all(type(x) is int and abs(x)<=10000 for x in v):
            raise ValueError("Rendimientos")
        if kind=="public_return_summary_v1":
            result=dict(count=len(v),minimum_bp=min(v),maximum_bp=max(v),sum_bp=sum(v),positive=sum(x>0 for x in v))
        else:
            tail=len(v)-6
            found=[]
            for _ in range(5):
                i=min((i for i in range(tail-12) if all(abs(i-j)>=13 for j in found)),
                      key=lambda j:sum((v[j+k]-v[tail+k])**2 for k in range(6)),default=None)
                if i is None:break
                found.append(i)
            result=dict(starts=found,moments=[[sum(v[-n:]),sum(x*x for x in v[-n:])] for n in (6,12,24)])
    return dict(slot=job["slot"],id=job["id"],token=job["token"],result=result)

def measured(job):
    import psutil
    t=time.time()
    start=time.monotonic_ns()
    cpu=time.process_time_ns()
    item=solve(job)
    item["usage"]=dict(start=t,end=time.time(),cpu_us=(time.process_time_ns()-cpu)//1000,
        elapsed_us=(time.monotonic_ns()-start)//1000,rss_kib=psutil.Process().memory_info().rss//1024)
    return item


class Channel:
    """One verified HTTPS origin. Never follow redirects or replay a POST blindly."""
    def __init__(self,base):
        self.base=origin(base)
        u=urlsplit(self.base)
        self.conn=HTTPSConnection(u.hostname,u.port,timeout=12,context=ssl.create_default_context())

    def post(self,action,body):
        try:
            self.conn.request("POST","/api/cluster/"+action,
                json.dumps(body,separators=(",",":")).encode(),
                {"Content-Type":"application/json","Origin":self.base})
            response=self.conn.getresponse()
            data=response.read(131073)
            if len(data)>131072:raise ValueError("Oversized response")
            if response.status!=200:
                raise HTTPError(self.base,response.status,"cluster",{},None)
            return json.loads(data)
        except Exception:
            self.conn.close()
            raise


def low_priority():
    if hasattr(os,"nice"):
        os.nice(5)


def run_slot(job):
    return os.getpid(),measured(job)


def dispatch_lanes(pools,jobs):
    # Separate processes prevent the first fast worker taking all four slots.
    ids=[j["slot"] for j in jobs]
    if (len(set(ids))!=len(ids) or any(type(i) is not int or not 0<=i<len(pools) for i in ids)):
        raise ValueError("Invalid lease")
    pending=[pools[j["slot"]].submit(run_slot,j) for j in jobs]
    completed=[]
    for f in pending:
        try:completed.append(f.result(timeout=10))
        except BrokenProcessPool:raise
        except Exception:pass
    return [item for _,item in completed],len({pid for pid,_ in completed})


def run():
    cfg=json.loads(CONFIG.read_text(encoding="utf-8"))
    token=cfg["credential"]; base=origin(cfg["origin"])
    channel=Channel(base)
    done=set(); accepted=0; failures=0
    samples={}; reply=None; fast=False; lanes=peak=0
    workers=min(8,os.cpu_count() or 1)
    with ExitStack() as stack:
        pools=[stack.enter_context(ProcessPoolExecutor(max_workers=1,initializer=low_priority,
            mp_context=get_context("spawn"))) for _ in range(workers)]
        while True:
            try:
                if reply is None:
                    cap=dict(telemetry(),**samples)
                    if fast:cap["refill_v1"]=True
                    started=time.monotonic()
                    reply=channel.post("claim",dict(credential=token,capacity=cap))
                    samples["rtt_ms"]=min(60000,round((time.monotonic()-started)*1000))
                fast=reply.get("refill_v1") is True and reply["profile"]=="dedicated"
                jobs=reply["jobs"]
                if not isinstance(jobs,list) or len(jobs)>workers:raise ValueError("Lote fuera de capacidad")
                state=dict(connected=True,server=base,last_seen=time.time(),profile=reply["profile"],
                    state=reply["state"],slots=reply["slots"],capacity=cap,counts=reply.get("counts",{}),
                    version=reply.get("version"),client="0.6.0",refill=fast,accepted_session=accepted)
                nxt=None
                if jobs:
                    atomic(STATUS,dict(state,working=len(jobs)))
                    started=time.monotonic()
                    results,lanes=dispatch_lanes(pools,jobs)
                    peak=max(peak,lanes)
                    samples.update(last_batch_ms=min(60000,round((time.monotonic()-started)*1000)),
                                   last_batch_jobs=len(results))
                    if results:
                        body=dict(credential=token,results=results)
                        if fast and len(results)==len(jobs):
                            # Bound request rate even on a LAN. Sample again before the next grant.
                            time.sleep(max(0,.55-(time.monotonic()-started)))
                            cap=dict(telemetry(),**samples,refill_v1=True)
                            body["capacity"]=cap
                        started=time.monotonic()
                        receipt=channel.post("complete",body)
                        samples["rtt_ms"]=min(60000,round((time.monotonic()-started)*1000))
                        for row in receipt["receipts"]:
                            if row["accepted"] and row["id"] not in done:
                                accepted+=1; done.add(row["id"])
                        if len(done)>10000:done.clear()
                        nxt=receipt.get("next")
                failures=0
                atomic(STATUS,dict(state,working=0,last_seen=time.time(),accepted_session=accepted,
                                   processes_last=lanes,processes_peak=peak))
                delay=2 if fast and reply["slots"] else max(1,min(15,int(reply.get("poll_seconds",5))))
                reply=nxt
                if nxt is None:time.sleep(delay)
            except BrokenProcessPool:
                raise  # supervised restart, no orphaned pool
            except Exception as e:
                reply=None; fast=False; channel.conn.close()
                failures+=1
                code=e.code if isinstance(e,HTTPError) else None
                atomic(STATUS,dict(connected=False,last_seen=time.time(),
                    error="HTTP "+str(code) if code else type(e).__name__,accepted_session=accepted))
                if code==401:return
                time.sleep(60 if code==429 else min(60,2**min(failures,6)))

def main():
    parser=argparse.ArgumentParser()
    subs=parser.add_subparsers(dest="action",required=True)
    p=subs.add_parser("pair"); p.add_argument("origin"); p.add_argument("--name",default=socket.gethostname())
    subs.add_parser("run"); subs.add_parser("status")
    a=parser.parse_args()
    if a.action=="pair":pair(a.origin,a.name)
    elif a.action=="run":run()
    else:print(STATUS.read_text(encoding="utf-8") if STATUS.exists() else "Sin datos de conexion.")

if __name__=="__main__":
    main()
