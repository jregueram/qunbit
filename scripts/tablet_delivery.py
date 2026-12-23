"""Track verified Android releases using the owner's selected transport."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import time

from backend.authority import exclusive
from scripts.android_release import describe
from scripts.package import APK

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "ch.investai.terminal"
ORIGIN = "https://qunbit-relay.onrender.com"
TAILNET_TARGETS = {
    "tablet": "Xiaomi 23043RP34G",
    "redmi": "Redmi 25028RN03Y",
    "samsung": "samsung SM-S942B",
}


def atomic_file(target, *, source=None, body=None):
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        pending = Path(tmp) / "pending"
        if source is None:
            pending.write_bytes(json.dumps(body, ensure_ascii=True).encode("ascii"))
        else:
            shutil.copyfile(source, pending)
        pending.replace(target)


def record_release(root, meta, signed_apk):
    """Both publishers call this after checking the public manifest and full download."""
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,60}", meta["versionName"]):
        raise ValueError("Nombre de versión inválido")
    with signed_apk.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != meta["sha256"] or signed_apk.stat().st_size != meta["size"]:
            raise ValueError("El paquete preparado no coincide con la descarga verificada")
    for target in (root/"dist"/f"Qunbit-{meta['versionName']}.apk", root/"dist"/APK):
        if target.resolve() != signed_apk.resolve():
            atomic_file(target, source=signed_apk)
    atomic_file(root/"data/qunbit-v02/verified-android-release.json", body=meta)


def adb(root, *args, timeout=30):
    exe = root/".tools/android/usb/platform-tools/adb.exe"
    return subprocess.run([str(exe), *args], check=True, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).stdout


def sync(root, serial, meta, run, verify, *, device_property="ro.product.device", expected="pipa", restore_foreground=True):
    code = meta["versionCode"]
    listing = run(root, "devices").splitlines()
    if not any(line.split() == [serial, "device"] for line in listing):
        return {"state":"waiting_usb"}
    def target(*args, timeout=30):
        return run(root, "-s", serial, *args, timeout=timeout)
    if target("shell","getprop",device_property).strip() != expected:
        return {"state":"unexpected_device"}
    def version():
        output = target("shell","dumpsys","package",PACKAGE)
        match = re.search(r"(?m)^\s*versionCode=(\d+)\b", output)
        return int(match[1]) if match else None
    installed = version()
    if installed is None:
        return {"state":"package_missing"}
    if installed >= code:
        return {"state":"installed" if installed == code else "newer_installed", "installed":installed}
    artifact = root/"dist"/f"Qunbit-{meta['versionName']}.apk"
    if verify(artifact, ORIGIN) != meta:
        raise ValueError("El archivo local no corresponde al paquete firmado en el canal estable")
    activities = target("shell","dumpsys","activity","activities")
    foreground = any(PACKAGE+"/" in line and re.search("topResumedActivity|mResumedActivity|ResumedActivity:",line)
                     for line in activities.splitlines())
    result = target("install","-r",str(artifact),timeout=180)
    if "Success" not in result.splitlines() or version() != code:
        return {"state":"pending_android_confirmation","installed":version()}
    if foreground and restore_foreground:
        target("shell","am","start","-W","-n",PACKAGE+"/.TerminalActivity")
    return {"state":"installed","installed":code}



def sync_verified(root, name, serial, meta, run, verify, *, device_property, expected):
    """Audit the package manager and signed installed bytes; never replace an equal version."""
    from scripts.android_release import SIGNER
    receipt = root/"data/qunbit-v02/delivery-history"/f"{meta['versionCode']}-{meta['sha256']}-{name}.json"
    record = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    record.pop("serial",None)
    record.update(target=name,package=PACKAGE,publication=meta)
    def finish(state, installed=None):
        record.update(state=state, observed_at=time())
        atomic_file(receipt, body=record)
        return dict(state=state, **({"installed":installed} if installed is not None else {}))
    def target(*args, timeout=30):
        return run(root, "-s", serial, *args, timeout=timeout)
    def snapshot(*, force=False):
        info=target("shell","dumpsys","package",PACKAGE)
        code=re.search(r"(?m)^\s*versionCode=(\d+)\b",info)
        version_name=re.search(r"(?m)^\s*versionName=(.+)$",info)
        updated=re.search(r"(?m)^\s*lastUpdateTime=(.+)$",info)
        if not code or not version_name or not updated:
            raise ValueError("Package manager did not report complete identity")
        paths=target("shell","pm","path",PACKAGE).strip().splitlines()
        if len(paths)!=1 or not paths[0].startswith("package:"):
            raise ValueError("Expected one installed base APK")
        identity=dict(path=paths[0][8:],last_update_time=updated[1].strip(),
                      versionCode=int(code[1]),versionName=version_name[1].strip())
        cached=record.get("verified_package",{})
        if not force and cached.get("identity")==identity and time()-cached.get("verified_at",0)<3600 and cached.get("signer")==SIGNER:
            actual=cached["metadata"]
        else:
            with TemporaryDirectory() as tmp:
                apk=Path(tmp)/"installed.apk"
                target("pull",identity["path"],str(apk),timeout=120)
                actual=verify(apk,ORIGIN)
            if actual["versionCode"]!=identity["versionCode"] or actual["versionName"]!=identity["versionName"]:
                raise ValueError("Package manager and signed APK disagree")
            record["verified_package"]=dict(identity=identity,metadata=actual,signer=SIGNER,verified_at=time())
        record["effective"]=actual
        return actual
    try:
        connected={parts[0]:parts[1] for line in run(root,"devices").splitlines() if len(parts:=line.split())==2}
        if connected.get(serial)=="unauthorized":
            return finish("usb_authorization_required")
        if connected.get(serial)!="device":
            return finish("waiting_usb")
        if target("shell","getprop",device_property).strip()!=expected:
            return finish("unexpected_device")
        current=snapshot()
        if current["versionCode"]<meta["versionCode"]:
            # Save the genuine pre-install state before invoking Android.
            record.setdefault("previous",current)
            record["attempted_at"]=time()
            atomic_file(receipt,body=record)
            result=sync(root,serial,meta,run,verify,device_property=device_property,expected=expected,restore_foreground=False)
            current=snapshot(force=True)
            if current==meta:
                record.setdefault("completed_at",time())
            elif result["state"]!="installed":
                return finish(result["state"],current["versionCode"])
        try:
            activities=target("shell","dumpsys","activity","activities")
            record["foreground"]=any(PACKAGE+"/" in line and "topResumedActivity" in line for line in activities.splitlines())
        except (OSError,ValueError,subprocess.SubprocessError):
            record["foreground"]=None
        if current==meta:
            if record.get("previous") and record["previous"]["versionCode"]<meta["versionCode"]:
                record.setdefault("completed_at",time())
            return finish("installed",current["versionCode"])
        if current["versionCode"]>meta["versionCode"]:
            return finish("newer_installed",current["versionCode"])
        return finish("hash_mismatch" if current["versionCode"]==meta["versionCode"] else "pending_android_confirmation",current["versionCode"])
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
        record["last_error"]=type(error).__name__
        if isinstance(error,subprocess.CalledProcessError):
            detail=str(error.stdout or "")+str(error.stderr or "")
            if any(reason in detail for reason in ("INSTALL_FAILED_USER_RESTRICTED","INSTALL_CANCELED_BY_USER")):
                return finish("pending_android_confirmation")
        return finish("retry")


def tailnet_only(root):
    """Owner-selected distribution policy, independent of any previous release."""
    path=root/"data/qunbit-v02/android-delivery-policy.json"
    if not path.is_file():
        return False
    return json.loads(path.read_bytes()).get("transport")=="tailnet_only"


def tailnet_receipts(root,meta):
    """Read authenticated app reports; never infer installation from availability."""
    from contextlib import closing
    import sqlite3
    from scripts import release_transition as lifecycle
    data=root/"data/qunbit-v02"
    result={}
    dbpath=data/"qwen-devices.sqlite3"
    rows=[]
    if dbpath.is_file():
        with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='android_versions'").fetchone():
                rows=db.execute("SELECT name,code,version,reported FROM android_versions ORDER BY reported DESC").fetchall()
    for target,label in TAILNET_TARGETS.items():
        matches=[r for r in rows if r[0].casefold()==label.casefold()]
        # Duplicate labels cannot reliably identify one installation.
        row=matches[0] if len(matches)==1 else None
        state={"state":"waiting_tailnet_report","versionCode":meta["versionCode"],"transport":"tailnet_only"}
        if len(matches)>1:
            state["state"]="ambiguous_tailnet_report"
        if row:
            _,code,version,reported=row
            state.update(installed_reported=code,version_reported=version,reported_at=reported)
            if code==meta["versionCode"] and version==meta["versionName"]:
                state["state"]="app_reported"
                # A session-authenticated report proves the observed app version;
                # it is not an independent hash of the installed APK.
                if "sha256" in meta:
                    lifecycle.event(root,meta,target,"app_reported",{"versionCode":code,"versionName":version,"reported_at":reported,"transport":"tailnet_only"})
            elif code>meta["versionCode"]:
                state["state"]="newer_reported"
        status=data/f"verified-{target}-install.json"
        old=json.loads(status.read_bytes()) if status.is_file() else {}
        if state!={k:v for k,v in old.items() if k!="changed_at"}:
            atomic_file(status,body=dict(state,changed_at=time()))
        result[target]=state
    return result


def retry(root=ROOT):
    from scripts.specialized_maintenance import specialized_operation
    if not (root/"data/qunbit-v02/verified-android-release.json").is_file():
        return
    with specialized_operation(root/"data/qunbit-v02/maintenance-coordination","distribucion-android") as gate:
        if not gate.acquired:
            return {"deferred":gate.reason}
        return _retry(root)


def _retry(root):
    data = root/"data/qunbit-v02"
    release = data/"verified-android-release.json"
    if not release.is_file():
        return
    devices = (
        ("tablet", "ro.product.device", "pipa"),
        ("redmi", "ro.product.model", "25028RN03Y"),
    )
    results = {}
    with exclusive(root/".tools/qunbit-tablet-delivery-lock"):
        meta = json.loads(release.read_bytes())
        if tailnet_only(root):
            return tailnet_receipts(root,meta)
        for name, prop, expected in devices:
            enrolled = root/f".tools/qunbit-{name}-serial.txt"
            if not enrolled.is_file():
                continue
            try:
                serial = enrolled.read_text(encoding="ascii").strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", serial):
                    raise ValueError("Identificador de dispositivo inválido")
                approval=root/".tools/approved-android.json"
                plan=json.loads(approval.read_bytes()) if approval.is_file() else {}
                verifier=describe
                if plan.get("channel")=="tailnet" and plan.get("apk")==meta:
                    from scripts.tailnet_release import describe_delivery,device_reachable
                    if not device_reachable(root,serial,adb):
                        results[name]={"state":"waiting_tailnet","versionCode":meta["versionCode"]}
                        continue
                    verifier=lambda apk,origin:describe_delivery(root,apk,origin)
                result = sync_verified(root, name, serial, meta, adb, verifier, device_property=prop, expected=expected)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result = {"state":"retry", "error":type(error).__name__}
            if "sha256" in meta:
                from scripts import release_transition as lifecycle
                if result["state"]=="installed":
                    stamp=time()
                    health=lifecycle.android_health(root,meta,serial,stamp,adb)
                    path=data/"delivery-history"/f"{meta['versionCode']}-{meta['sha256']}-{name}.json"
                    last=json.loads(path.read_bytes()) if path.is_file() else {}
                    last["health"]=health
                    atomic_file(path,body=last)
                    lifecycle.event(root,meta,name,"signed_package_verified",{"installed":result.get("installed"),"sha256":meta["sha256"]})
                    if health["authenticated_report"]:
                        lifecycle.event(root,meta,name,"app_reported",health)
                elif result["state"] in ("pending_android_confirmation","hash_mismatch","usb_authorization_required","unexpected_device"):
                    lifecycle.notice(root,meta,name,result["state"])
            result["versionCode"] = meta["versionCode"]
            status = data/f"verified-{name}-install.json"
            old = json.loads(status.read_bytes()) if status.is_file() else {}
            if result != {key:value for key,value in old.items() if key!="changed_at"}:
                atomic_file(status, body=dict(result, changed_at=time()))
            results[name] = result
    return results or None



def audit_host(root=ROOT):
    """Record the installed HP dashboard and effective paper server without restarting either."""
    from urllib.request import urlopen
    from zipfile import ZipFile
    from scripts.package import DASHBOARD
    data=root/"data/qunbit-v02"
    release=data/"verified-android-release.json"
    if not release.is_file():
        return
    with exclusive(root/".tools/qunbit-tablet-delivery-lock"):
        meta=json.loads(release.read_bytes())
        history=data/"delivery-history"
        prefix=f"{meta['versionCode']}-{meta['sha256']}-"
        def store(name, result):
            path=history/(prefix+name+".json")
            old=json.loads(path.read_bytes()) if path.is_file() else {}
            # Never infer a previous deployment from the advertised APK.
            record=dict(old,target=name,publication=meta,observed_at=time(),**result)
            atomic_file(path,body=record)
            return result
        publish_path=history/(prefix+"publication.json")
        old=json.loads(publish_path.read_bytes()) if publish_path.is_file() else {}
        atomic_file(publish_path,body=dict(old,target="publication",publication=meta,
                     local_receipt_mtime=release.stat().st_mtime,observed_at=time()))
        desktop={"state":"pending"}
        try:
            apk=root/"dist"/f"Qunbit-{meta['versionName']}.apk"
            with apk.open("rb") as stream:
                if hashlib.file_digest(stream,"sha256").hexdigest()!=meta["sha256"]:
                    raise ValueError("Desktop comparison requires the verified APK")
            def norm(path,body):
                return body.replace(b"\r\n",b"\n") if Path(path).suffix.lower() in {".html",".css",".js",".txt",".svg",".pyw"} else body
            with ZipFile(apk) as bundle:
                mismatch=[name for name in sorted(DASHBOARD) if
                    not (root/name).is_file() or norm(name,(root/name).read_bytes())!=norm(name,bundle.read("assets/terminal/"+name.removeprefix("dashboard/")))]
            desktop.update(files=len(DASHBOARD),mismatches=mismatch)
            approval=root/".tools/approved-android.json"
            if approval.is_file():
                plan=json.loads(approval.read_bytes())
                source=Path(plan["source"])
                if plan.get("apk")==meta and source.is_relative_to(root.parent):
                    desktop["launchers"]={name:(root/name).is_file() and (source/name).is_file() and
                        norm(name,(root/name).read_bytes())==norm(name,(source/name).read_bytes())
                        for name in ("Qunbit.pyw","InvestAI.pyw")}
            if not mismatch and desktop.get("launchers") and all(desktop["launchers"].values()):
                desktop.update(state="files_verified",effective=meta["versionName"])
        except (OSError,ValueError,KeyError) as error:
            desktop["last_error"]=type(error).__name__
        store("desktop",desktop)
        server={"state":"pending"}
        try:
            source=(root/"backend/server.py").read_text(encoding="utf-8")
            match=re.search(r'AI_ENGINE_VERSION = "([^"]+)"',source)
            server["source_version"]=match[1] if match else None
            def get(path):
                for attempt in range(2):
                    try:
                        with urlopen("http://127.0.0.1:8765"+path,timeout=4) as response:
                            return json.load(response)
                    except TimeoutError:
                        if attempt:raise
            config=get("/api/config")
            health=get("/healthz")
            server.update(effective=config.get("ai_engine_version"),mode=config.get("mode"),health=health.get("status"))
            approve=root/".tools/approved-android.json"
            if approve.is_file():
                gate=json.loads(approve.read_bytes())
                if gate.get("apk")==meta:
                    approved=Path(gate["source"]).resolve()/"backend/server.py"
                    if not approved.resolve().is_relative_to(root.parent.resolve()) or approved.read_text("utf-8")!=source:
                        raise ValueError("El motor instalado difiere de las fuentes aprobadas")
                    server["source_approved"]=True
            if server["effective"] and server["effective"]==server["source_version"] and server["mode"]=="paper" and server["health"]=="ok" and config.get("release_version")==meta["versionName"]:
                server["state"]="healthy"
        except (OSError,ValueError,KeyError) as error:
            server["last_error"]=type(error).__name__
        store("server",server)
        return {"desktop":desktop,"server":server}


def after_publish(root,meta,apk,*,source=None,revision=None,previous=None,previous_name=None):
    from scripts import release_transition as lifecycle
    from scripts.specialized_maintenance import specialized_operation
    with specialized_operation(root/"data/qunbit-v02/maintenance-coordination","pospublicacion") as gate:
        if not gate.acquired:
            raise RuntimeError("Distribución diferida: "+gate.reason)
        lifecycle.event(root,meta,"publication","full_download_verified",{"trigger":"official_publish","size":meta["size"],"operation":gate.operation_id})
        record_release(root,meta,apk)
        # Android receives the signed update immediately, even if the HP must wait for a live paper review.
        try:
            devices=retry(root)
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            lifecycle.event(root,meta,"android","retry_needed",{"error":type(exc).__name__})
            devices={"pending":type(exc).__name__}
        if source is not None and revision and previous and previous_name:
            from scripts.release_host import activate
            host_action=activate(root,meta,source,previous,revision,previous_name)
            if host_action=="waiting_safe_window":
                lifecycle.event(root,meta,"server","pending_safe_window",{"trigger":"official_publish"})
        host=audit_host(root)
        lifecycle.record_host_verified(root,meta,host)
        return {"android":devices,"host":host}


def pending(root=ROOT):
    """Read-only. An old stable release without an official lifecycle never creates a pending campaign."""
    from contextlib import closing
    import sqlite3
    data=root/"data/qunbit-v02"
    signed=data/"verified-android-release.json"
    journal=data/"delivery-history/transitions.sqlite3"
    if not journal.is_file():return False
    meta=json.loads(signed.read_bytes()) if signed.is_file() else {}
    from scripts.release_recovery import unconfirmed
    if unconfirmed(root,meta):return True
    with closing(sqlite3.connect(journal.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        latest=db.execute("SELECT version,sha FROM events WHERE target='publication' AND phase='full_download_verified' ORDER BY id DESC LIMIT 1").fetchone()
        if latest and (latest[0]>meta.get("versionCode",0) or latest[0]==meta.get("versionCode") and latest[1]!=meta.get("sha256")):return True
        if not meta:return False
        phases=set(db.execute("SELECT target,phase FROM events WHERE version=? AND sha=?",(meta["versionCode"],meta["sha256"])))
    if ("publication","full_download_verified") not in phases:return False
    required={("desktop","verified"),("server","verified")}
    if tailnet_only(root):
        # Private clients report through their signed-in session, without USB enrollment.
        required.update((target,"app_reported") for target in TAILNET_TARGETS)
    else:
        for target in ("tablet","redmi"):
            if (root/f".tools/qunbit-{target}-serial.txt").is_file():
                required.add((target,"app_reported"))
                required.add((target,"signed_package_verified"))
    return not required.issubset(phases)


def receipts_only(root, plan, meta):
    """Retry authenticated reports only after this exact private release was verified."""
    if not meta or plan.get("apk")!=meta or not tailnet_only(root):
        return False
    from scripts.release_recovery import latest_event
    for target,phase in (("publication","full_download_verified"),("server","verified"),("desktop","verified")):
        if latest_event(root,meta,target,phase) is None:
            return False
    from scripts.tailnet_release import origin_for, fetch
    manifest=root/".tools/qunbit-tailnet/android/latest.json"
    if not manifest.is_file() or json.loads(manifest.read_bytes())!=meta:
        return False
    return json.loads(fetch(origin_for(plan),"/android/latest.json"))==meta


def resume(root=ROOT):
    """Recover a verified publication on the next existing audit without re-publishing."""
    from scripts import release_transition as lifecycle
    from scripts.specialized_maintenance import specialized_operation
    signed=root/"data/qunbit-v02/verified-android-release.json"
    if not pending(root):return
    with specialized_operation(root/"data/qunbit-v02/maintenance-coordination","recuperacion-entrega") as gate:
        if not gate.acquired:return {"deferred":gate.reason}
        if not pending(root):return
        meta=json.loads(signed.read_bytes()) if signed.is_file() else {}
        from scripts.release_recovery import unconfirmed
        intention=unconfirmed(root,meta)
        chosen=root/".tools/approved-android.json"
        if chosen.is_file():
            plan=json.loads(chosen.read_bytes())
            if plan.get("channel")=="tailnet":
                if not intention:
                    try:
                        matched=receipts_only(root,plan,meta)
                    except OSError as exc:
                        return {"deferred":type(exc).__name__}
                    if matched:
                        return retry(root)
                from scripts.tailnet_release import publish
                return publish(root,plan)
        if intention:
            if not chosen.is_file():raise RuntimeError("La intención de publicación no tiene aprobación local")
            expected=json.loads(chosen.read_bytes())
            if expected["apk"]!=intention["meta"] or expected["revision"]!=intention["revision"]:
                raise ValueError("La publicación interrumpida no coincide con la aprobación vigente")
            if meta and meta not in (expected["previous"],expected["apk"]):
                raise RuntimeError("El predecesor local ha cambiado independientemente")
            from scripts import publish_android as release
            if not release.verified_online(expected["apk"]):
                return {"pending":"public_download_unconfirmed"}
            apk=Path(expected["source"])/"dist"/APK
            if describe(apk,ORIGIN)!=expected["apk"]:raise ValueError("APK de recuperación distinto de la descarga")
            lifecycle.event(root,expected["apk"],"publication","full_download_verified",
                            {"trigger":"recovery_public_download","operation":gate.operation_id,"size":expected["apk"]["size"]})
            record_release(root,expected["apk"],apk)
            meta=expected["apk"]
        if chosen.is_file():
            plan=json.loads(chosen.read_bytes())
            approved=plan["apk"]
            if approved.get("versionCode",0)>meta.get("versionCode",0):
                from contextlib import closing
                import sqlite3
                from scripts import publish_android as release
                journal=root/"data/qunbit-v02/delivery-history/transitions.sqlite3"
                if journal.is_file():
                    with closing(sqlite3.connect(journal.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                        published=db.execute("SELECT 1 FROM events WHERE version=? AND sha=? AND phase='full_download_verified' AND target='publication'",(approved["versionCode"],approved["sha256"])).fetchone()
                    if published and release.verified_online(approved):
                        apk=Path(plan["source"])/"dist"/APK
                        if describe(apk,ORIGIN)!=approved:raise ValueError("Copia local de recuperación distinta")
                        record_release(root,approved,apk)
                        meta=approved
            if not meta:return
            if plan.get("apk")==meta and plan.get("previous_revision"):
                from scripts.release_host import activate, config
                if config().get("release_version")!=meta["versionName"]:
                    activate(root,meta,Path(plan["source"]),plan["previous_revision"],plan["revision"],plan["previous"]["versionName"])
        devices=retry(root)
        host=audit_host(root)
        lifecycle.record_host_verified(root,meta,host)
        return devices


if __name__=="__main__":
    status=resume()
    if status is not None:
        print(json.dumps(status))
