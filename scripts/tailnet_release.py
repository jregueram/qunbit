"""Verified private HTTPS releases; retain the normal maintenance fence and journal."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
from urllib.error import HTTPError
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler
from zipfile import ZipFile

from scripts import android_release, publish_android
from scripts.package import APK, DASHBOARD
from scripts.release_host import put, activate, config
from scripts.specialized_maintenance import specialized_operation
from scripts import release_transition as lifecycle, release_recovery

LEGACY=publish_android.ORIGIN
TAILSCALE=Path(r"C:\Program Files\Tailscale\tailscale.exe")

def origin_for(plan):
    origin=plan.get("origin","")
    u=urlsplit(origin)
    if (plan.get("channel")!="tailnet" or u.scheme!="https" or u.username or
        u.password or u.port is not None or u.path or u.query or u.fragment or
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net",u.hostname or "") or
        origin!="https://"+(u.hostname or "")):
        raise ValueError("Invalid pinned private origin")
    return origin

def load(path):return json.loads(Path(path).read_bytes())
def sha(path):
    with Path(path).open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def save(path,obj):put(path,(json.dumps(obj,sort_keys=True,indent=2)+"\n").encode())
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):return None
def fetch(origin,path,limit=8192):
    with build_opener(NoRedirect()).open(origin+path,timeout=15) as f:
        data=f.read(limit+1)
        if f.status!=200 or f.url!=origin+path or len(data)>limit:raise ValueError("Unexpected HTTPS response")
        return data
def private_config(origin):
    info=json.loads(fetch(origin,"/api/config"))
    if info.get("origin")!=origin or info.get("mode")!="paper" or info.get("engine_connected") is not True:
        raise ValueError("Private gateway is not connected to the paper engine")
    return info
def reconnected_config(origin):
    """The bridge can briefly return 502 while the restarted engine reconnects."""
    for attempt in range(6):
        try:
            return private_config(origin)
        except HTTPError as exc:
            if exc.code not in (502, 503, 504) or attempt == 5:
                raise
            exc.close()
            time.sleep(min(2 ** attempt, 8))

def full_download(origin,meta):
    path="/android/qunbit-"+str(meta["versionCode"])+".apk"
    with build_opener(NoRedirect()).open(origin+path,timeout=30) as f:
        if f.status!=200 or f.url!=origin+path:raise ValueError("Unexpected APK response")
        digest=hashlib.sha256();size=0
        while chunk:=f.read(1024*1024):
            size+=len(chunk)
            if size>meta["size"]:raise ValueError("Oversize APK")
            digest.update(chunk)
    if (size,digest.hexdigest())!=(meta["size"],meta["sha256"]):raise ValueError("Private APK bytes differ")
def verified_online(plan,meta):
    try:
        origin=origin_for(plan)
        if json.loads(fetch(origin,"/android/latest.json"))!=meta:return False
        full_download(origin,meta)
        return True
    except (OSError,ValueError,KeyError):return False
def describe_delivery(root,apk,legacy=LEGACY):
    """Previous signed packages remain verifiable during migration."""
    approved=root/".tools/approved-android.json"
    if not approved.is_file():return android_release.describe(apk,legacy)
    plan=load(approved)
    if plan.get("channel")!="tailnet":return android_release.describe(apk,legacy)
    origin=origin_for(plan)
    try:return android_release.describe(apk,origin)
    except ValueError:return android_release.describe(apk,legacy)

def validate_tailnet(root,origin):
    s=json.loads(subprocess.check_output([str(TAILSCALE),"status","--json"],timeout=20))
    if (s["BackendState"]!="Running" or not s["Self"]["Online"] or
        "https://"+s["Self"]["DNSName"].rstrip(".")!=origin):
        raise ValueError("HP tailnet identity not verified")
    serve=json.loads(subprocess.check_output([str(TAILSCALE),"serve","status","--json"],timeout=20))
    proxy=(serve.get("Web") or {}).get(urlsplit(origin).hostname+":443",{}).get("Handlers",{}).get("/",{}).get("Proxy")
    if any((serve.get("AllowFunnel") or {}).values()) or proxy not in ("http://127.0.0.1:8766","http://127.0.0.1:8766/"):
        raise ValueError("Expected private HTTPS proxy; never enable Funnel")
    return s
def device_reachable(root,serial,run):
    """Never install an origin-only build onto a device without a reachable private route."""
    try:
        plan=load(root/".tools/approved-android.json")
        origin=origin_for(plan)
        s=validate_tailnet(root,origin)
        ips=[ip for ip in s.get("TailscaleIPs",[]) if re.fullmatch(r"100\.\d{1,3}\.\d{1,3}\.\d{1,3}",ip)]
        if len(ips)!=1:return False
        output=run(root,"-s",serial,"shell","ping","-c","1","-W","3",ips[0],timeout=10)
        return "1 received" in output and "0% packet loss" in output
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):return False

def verify_candidate(root,plan):
    origin=origin_for(plan)
    source=Path(plan["source"]).resolve(strict=True)
    revision=plan["revision"]
    if not source.is_relative_to(root.parent) or source==root:raise ValueError("Expected isolated approved source")
    if not re.fullmatch(r"[a-f0-9]{40}",revision) or publish_android.git(source,"rev-parse","HEAD")!=revision or publish_android.git(source,"status","--porcelain"):
        raise ValueError("Candidate revision is not frozen")
    if publish_android.fingerprint(source)!=plan["source_sha256"] or (source/"config/public-origin.txt").read_text("ascii").strip()!=origin:
        raise ValueError("Candidate source fingerprint mismatch")
    apk=source/"dist"/APK
    meta=android_release.describe(apk,origin)
    if meta!=plan["apk"]:raise ValueError("Candidate APK metadata mismatch")
    predecessor=Path(plan["previous_source"]).resolve(strict=True)
    if not predecessor.is_relative_to(root.parent) or predecessor==root:raise ValueError("Invalid predecessor")
    if publish_android.git(predecessor,"rev-parse","HEAD")!=plan["previous_revision"]:raise ValueError("Predecessor source mismatch")
    old_apk=predecessor/"dist"/APK
    if android_release.describe(old_apk,plan["previous_origin"])!=plan["previous"]:raise ValueError("Predecessor APK mismatch")
    if meta["versionCode"]<=plan["previous"]["versionCode"]:raise ValueError("Release must advance")
    with ZipFile(old_apk) as old,ZipFile(apk) as new:
        libs={n for n in old.namelist() if n.startswith("lib/")}
        if not libs or libs!={n for n in new.namelist() if n.startswith("lib/")} or any(old.read(n)!=new.read(n) for n in libs):
            raise ValueError("Native runtime changed")
        assets={"dashboard/"+n.removeprefix("assets/terminal/") for n in new.namelist() if n.startswith("assets/terminal/")}
        if assets!=DASHBOARD or any(new.read("assets/terminal/"+n.removeprefix("dashboard/"))!=(source/n).read_bytes() for n in assets):
            raise ValueError("Dashboard resources differ")
    return source,revision,apk,meta

def publish(root,plan=None):
    """Resume only the exact approved private release; no Render push or downgrade."""
    from scripts import tablet_delivery
    from scripts.release_bootstrap import arm
    approval=root/".tools/approved-android.json"
    with specialized_operation(root/"data/qunbit-v02/maintenance-coordination","publicacion-tailnet") as gate:
        if not gate.acquired:return {"deferred":gate.reason}
        pinned=load(approval)
        if plan is not None and pinned!=plan:raise ValueError("Approval changed")
        plan=pinned
        origin=origin_for(plan)
        validate_tailnet(root,origin)
        # Pin the tools on the HP, including when invoked from an isolated checkout.
        android_release.ANDROID=root/".tools/android"
        source,revision,apk,meta=verify_candidate(root,plan)
        old=plan["previous"]
        path=root/"data/qunbit-v02/verified-android-release.json"
        current=load(path)
        if current not in (old,meta):raise ValueError("Local publication changed")
        directory=root/".tools/qunbit-tailnet/android"
        manifest=directory/"latest.json"
        advertised=load(manifest)
        if advertised not in (old,meta):raise ValueError("Private channel changed")
        live=private_config(origin)
        if live.get("release_version") not in (old["versionName"],meta["versionName"]):raise ValueError("Private engine version changed")
        if live.get("release_version")==old["versionName"] or current!=meta or advertised!=meta:
            lifecycle.capture_before(root,meta)
            arm(root,source,plan["previous_revision"],revision,meta)
            release_recovery.intent(root,meta,revision)
            target=directory/f"qunbit-{meta['versionCode']}.apk"
            if target.exists():
                if sha(target)!=meta["sha256"]:raise ValueError("Version code already refers to different bytes")
            else:
                with TemporaryDirectory(dir=directory) as tmp:
                    staged=Path(tmp)/target.name
                    shutil.copyfile(apk,staged)
                    if sha(staged)!=meta["sha256"]:raise ValueError("Staging hash mismatch")
                    staged.replace(target)
            full_download(origin,meta)
            print("PRIVATE_APK_DOWNLOAD_VERIFIED",meta["versionCode"],flush=True)
            result=activate(root,meta,source,plan["previous_revision"],revision,old["versionName"])
            if result=="waiting_safe_window":
                lifecycle.event(root,meta,"server","pending_safe_window",{"trigger":"tailnet_publish"})
                return {"pending":"waiting_safe_window"}
            live=reconnected_config(origin)
            if live.get("release_version")!=meta["versionName"] or config().get("release_version")!=meta["versionName"]:
                raise ValueError("Private gateway and HP disagree after activation")
            save(manifest,meta)
            if not verified_online(plan,meta):raise ValueError("Private publication not verified")
            print("PRIVATE_MANIFEST_VERIFIED",meta["versionCode"],flush=True)
            # The normal verified delivery path writes real publication and destination receipts.
            return tablet_delivery.after_publish(root,meta,apk)
        if not verified_online(plan,meta):raise ValueError("Private channel bytes not verified")
        devices=tablet_delivery.retry(root)
        host=tablet_delivery.audit_host(root)
        lifecycle.record_host_verified(root,meta,host)
        return {"android":devices,"host":host}
