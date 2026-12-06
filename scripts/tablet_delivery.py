"""Deliver each verified stable Qunbit APK to enrolled Android devices over USB."""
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


def sync(root, serial, meta, run, verify, *, device_property="ro.product.device", expected="pipa"):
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
    if foreground:
        target("shell","am","start","-W","-n",PACKAGE+"/.TerminalActivity")
    return {"state":"installed","installed":code}



def sync_verified(root, name, serial, meta, run, verify, *, device_property, expected):
    """Audit the package manager and signed installed bytes; never replace an equal version."""
    from scripts.android_release import SIGNER
    receipt = root/"data/qunbit-v02/delivery-history"/f"{meta['versionCode']}-{meta['sha256']}-{name}.json"
    record = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    record.update(target=name, serial=serial, package=PACKAGE, publication=meta)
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
        if not any(line.split()==[serial,"device"] for line in run(root,"devices").splitlines()):
            return finish("waiting_usb")
        if target("shell","getprop",device_property).strip()!=expected:
            return finish("unexpected_device")
        current=snapshot()
        if current["versionCode"]<meta["versionCode"]:
            # Save the genuine pre-install state before invoking Android.
            record.setdefault("previous",current)
            record["attempted_at"]=time()
            atomic_file(receipt,body=record)
            result=sync(root,serial,meta,run,verify,device_property=device_property,expected=expected)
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
        return finish("retry")


def retry(root=ROOT):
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
        for name, prop, expected in devices:
            enrolled = root/f".tools/qunbit-{name}-serial.txt"
            if not enrolled.is_file():
                continue
            try:
                serial = enrolled.read_text(encoding="ascii").strip()
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", serial):
                    raise ValueError("Identificador de dispositivo inválido")
                result = sync_verified(root, name, serial, meta, adb, describe, device_property=prop, expected=expected)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result = {"state":"retry", "error":type(error).__name__}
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
                with urlopen("http://127.0.0.1:8765"+path,timeout=4) as response:
                    return json.load(response)
            config=get("/api/config")
            health=get("/healthz")
            server.update(effective=config.get("ai_engine_version"),mode=config.get("mode"),health=health.get("status"))
            if server["effective"] and server["effective"]==server["source_version"] and server["mode"]=="paper" and server["health"]=="ok":
                server["state"]="healthy"
        except (OSError,ValueError,KeyError) as error:
            server["last_error"]=type(error).__name__
        store("server",server)
        return {"desktop":desktop,"server":server}


def after_publish(root,meta,apk):
    record_release(root,meta,apk)
    try:
        retry(root)
        audit_host(root)
    except (OSError,RuntimeError,ValueError) as exc:
        print("Entrega USB pendiente de reintento:",type(exc).__name__,flush=True)


if __name__=="__main__":
    status=retry()
    audit_host()
    if status is not None:
        print(json.dumps(status))
