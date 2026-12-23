"""Start the approved owner's engine gateway without an external relay."""
import json,os,socket,subprocess,time
from pathlib import Path
from http.client import HTTPConnection
from urllib.parse import urlsplit
from infrastructure.tailscale.bridge import valid_origin

def owner_profile(root,configured):
    """Owner identity is local approval + consistent private manifest, not connectivity."""
    root=Path(root)
    profile=root/".tools/qunbit-tailnet"
    try:
        origin=valid_origin(configured)
        plan=json.loads((root/".tools/approved-android.json").read_bytes())
        meta=json.loads((profile/"android/latest.json").read_bytes())
        if plan.get("channel")!="tailnet" or plan.get("origin")!=origin:
            return None
        if meta not in (plan["apk"],plan.get("previous")):
            return None
        if type(meta["versionCode"]) is not int or meta["versionCode"]<1:
            return None
        return profile
    except (OSError,ValueError,TypeError,KeyError):return None

def gateway_ready(origin):
    try:
        host=urlsplit(valid_origin(origin)).hostname
        conn=HTTPConnection("127.0.0.1",8766,timeout=2)
        try:
            conn.request("GET","/api/config",headers={"Host":host,"Connection":"close"})
            response=conn.getresponse()
            body=response.read(8193)
            if response.status!=200 or len(body)>8192:return False
            config=json.loads(body)
            return config.get("origin")==origin and config.get("mode")=="paper" and config.get("engine_connected") is True
        finally:conn.close()
    except (OSError,ValueError,KeyError):return False

def wait_ready(origin,child=None,timeout=20):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if gateway_ready(origin):return True
        if child is not None and child.poll() is not None:return False
        time.sleep(.25)
    return False

def start_if_configured(root,origin):
    root=Path(root)
    profile=owner_profile(root,origin)
    if profile is None:return False
    if gateway_ready(origin):return True
    # A running bridge owns this lock. Do not start a second gateway.
    from backend.authority import exclusive
    try:
        with exclusive(profile/"singleton"):pass
    except RuntimeError:return wait_ready(origin)
    try:
        with socket.create_connection(("127.0.0.1",8766),timeout=.5):pass
    except OSError:pass
    else:return wait_ready(origin)
    python=root/".venv/Scripts/python.exe"
    if not python.is_file():return False
    from backend.process_lifecycle import spawn
    from scripts.specialized_maintenance import detached_env
    try:
        with (profile/"gateway.log").open("ab") as log:
            child=spawn([str(python),"-B","-m","infrastructure.tailscale.bridge",
                         "--origin",origin,"--android-directory",str(profile/"android"),
                         "--profile",str(profile/"singleton")],cwd=root,env=detached_env(),
                        stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        return wait_ready(origin,child)
    except OSError:return False
