"""Install a verified, committed HP release while preserving the paper ledger and desktop session."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import uuid
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen
from scripts.release_transition import capture_before, digest, event


RUNTIME={"agents","backend","brokers","compliance","config","dashboard","database",
         "digital_twin","engines","extensions","infrastructure","learning","paper_trading",
         "risk","scripts","security","shadow_trading","strategies"}
LAUNCHERS={"Qunbit.pyw","InvestAI.pyw","requirements.txt"}
REVISION=re.compile(r"[a-f0-9]{40}")
PENDING={
    "compute-queue":("SELECT count(*) FROM jobs WHERE finished IS NULL AND min(expires,lease_until)>?",),
    "universe-strategy":("SELECT count(*) FROM opportunity_rechecks WHERE closed IS NULL AND deadline>?",),
    "qwen-final":("SELECT count(*) FROM model_reviews WHERE expires>? AND finished IS NULL",
                  "SELECT count(*) FROM peer_consensus WHERE expires>? AND finished IS NULL",
                  "SELECT count(*) FROM decision_history WHERE json_extract(body,'$.action')='pass' AND json_extract(body,'$.pretrade_consensus.expires')>?"),
}


def put(path,body):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(body); f.flush();os.fsync(f.fileno());tmp=Path(f.name)
    try:
        os.replace(tmp,path)
    finally:
        tmp.unlink(missing_ok=True)


def git(source,*args,check=True):
    proc=subprocess.run(["git","-C",str(source),*args],capture_output=True,check=check)
    return proc.stdout if proc.returncode==0 else None


def config():
    for attempt in range(3):
        try:
            with urlopen("http://127.0.0.1:8765/api/config",timeout=3) as stream:
                return json.load(stream)
        except (OSError,ValueError):
            if attempt==2 or not active_port():return {}
            time.sleep(.5*(attempt+1))


def active_port():
    try:
        with socket.create_connection(("127.0.0.1",8765),timeout=1):
            return True
    except OSError:
        return False


def idle(root):
    now=time.time()
    for name,queries in PENDING.items():
        uri=(root/f"data/qunbit-v02/{name}.sqlite3").resolve().as_uri()+"?mode=ro"
        with closing(sqlite3.connect(uri,uri=True,timeout=5)) as db:
            if any(db.execute(q,(now,)).fetchone()[0] for q in queries):
                return False
    return True


def powershell(code,root):
    from scripts.specialized_maintenance import detached_env
    # No title, account name, URL, arbitrary input or credential is interpolated into a command.
    return subprocess.run(["powershell.exe","-NoProfile","-NonInteractive","-Command",code],
                          cwd=root,env=detached_env(),check=True,capture_output=True,timeout=30).stdout


def stop(root):
    powershell("$p=@(Get-Process -Name pythonw -ErrorAction SilentlyContinue | Where-Object {$_.MainWindowTitle -match '^Qunbit'});"
               "if ($p.Count -ne 1 -or !$p[0].CloseMainWindow()) {throw 'No se puede cerrar por la vía normal'}",root)
    until=time.monotonic()+70
    while active_port() and time.monotonic()<until:
        time.sleep(.5)
    if active_port():
        raise RuntimeError("El anterior servidor sigue activo")


def start(root):
    powershell("Start-Process -WorkingDirectory (Get-Location).Path -FilePath '.\\.venv\\Scripts\\pythonw.exe' "
               "-ArgumentList @('Qunbit.pyw','--abrir-panel')",root)


def install_plan(root,source,previous,revision,meta):
    # Retain the previous source pin even after an interrupted activation. Both are immutable commits.
    if not REVISION.fullmatch(revision) or not REVISION.fullmatch(previous):
        raise ValueError("Se necesitan ambas revisiones inmutables del HP")
    if git(source,"rev-parse","HEAD").decode().strip()!=revision:
        raise ValueError("La revisión de staging ha cambiado")
    if git(source,"status","--porcelain").strip():
        raise ValueError("Staging contiene cambios sin congelar")
    git(source,"merge-base","--is-ancestor",previous,revision)
    changes=git(source,"diff","--no-renames","--name-only","-z",previous,revision).decode().split("\0")
    files={}
    normalize=lambda b:b.replace(b"\r\n",b"\n") if b is not None else None
    for name in sorted(filter(None,changes)):
        if not (name.split("/")[0] in RUNTIME or name in LAUNCHERS):continue
        if Path(name).is_absolute() or ".." in Path(name).parts:raise ValueError("Ruta de entrega no válida")
        destination=root/name
        current=destination.read_bytes() if destination.exists() else None
        prior=git(source,"show",previous+":"+name,check=False)
        new=git(source,"show",revision+":"+name,check=False)
        staged=(source/name).read_bytes() if (source/name).is_file() else None
        if normalize(new)!=normalize(staged) or normalize(current) not in (normalize(prior),normalize(new)):
            raise ValueError("Cambio local independiente pendiente de reconciliación en "+name)
        files[name]=(current,staged)
    if not files:raise ValueError("La entrega no tiene cambios de runtime en el HP")
    folder=root/".tools/qunbit-release"/("rollback-"+str(meta["versionCode"])+"-"+meta["sha256"][:12])
    manifest=folder/"host-plan.json"
    if manifest.is_file():
        old=json.loads(manifest.read_bytes())
        if old["from"]!=previous or old["to"]!=revision:raise ValueError("El respaldo pertenece a otra entrega")
    else:
        saved={}
        for name,(contents,new) in files.items():
            if contents is not None:put(folder/"files"/name,contents)
            saved[name]=hashlib.sha256(contents).hexdigest() if contents is not None else None
        put(manifest,json.dumps({"from":previous,"to":revision,"files":saved},sort_keys=True).encode())
    return folder,files


def verify_snapshot(directory, manifest):
    for name, expected in manifest.items():
        path=directory/name
        if not path.resolve().is_relative_to(directory.resolve()) or not path.is_file():
            raise ValueError("Respaldo incompleto: "+name)
        if path.stat().st_size!=expected["size"] or digest(path)!=expected["sha256"]:
            raise ValueError("Huella de respaldo incorrecta: "+name)


def backup_one(path,dest):
    """Allow SQLite to recover a hot journal only during offline maintenance."""
    uri=path.resolve(strict=True).as_uri()
    with closing(sqlite3.connect(dest)) as target:
        for attempt in range(2):
            try:
                with closing(sqlite3.connect(uri+"?mode=ro",uri=True,timeout=10)) as db:
                    db.backup(target,pages=4096,sleep=.02)
                break
            except sqlite3.OperationalError as exc:
                if (attempt or active_port() or
                    getattr(exc,"sqlite_errorcode",0)&255 != sqlite3.SQLITE_READONLY):
                    raise
                # mode=rw cannot create a missing source. No custom journal edits.
                with closing(sqlite3.connect(uri+"?mode=rw",uri=True,timeout=10)) as recovery:
                    recovery.execute("PRAGMA schema_version").fetchone()
        if target.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
            raise ValueError("Invalid SQLite snapshot: "+path.name)


def backup_databases(root,folder):
    data=root/"data/qunbit-v02"
    complete=folder/"databases"
    sealed=complete/".generation.json"
    if sealed.is_file():
        result=json.loads(sealed.read_bytes())
        verify_snapshot(complete,result)
    else:
        if complete.exists():
            # An interrupted legacy copy has no generation seal. Retain it offline.
            os.replace(complete,folder/("incomplete-"+uuid.uuid4().hex))
        result={}
        folder.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder,prefix=".snapshot-") as temp:
            generation=Path(temp)/"databases"
            generation.mkdir()
            for path in sorted(data.rglob("*.sqlite3")):
                rel=path.relative_to(data)
                if "delivery-history" in rel.parts or "maintenance-coordination" in rel.parts:
                    continue
                if path.is_symlink() or not path.resolve().is_relative_to(data.resolve()):
                    raise ValueError("Archivo de estado externo")
                dest=generation/rel
                dest.parent.mkdir(parents=True,exist_ok=True)
                backup_one(path,dest)
                result[rel.as_posix()]=dict(sha256=digest(dest),size=dest.stat().st_size)
            if not result:
                raise ValueError("No se encontraron bases operativas para respaldar")
            put(generation/".generation.json",json.dumps(result,sort_keys=True).encode())
            # One rename publishes the complete generation, even across a host restart.
            os.replace(generation,complete)
    put(folder/"databases.json",json.dumps(result,sort_keys=True).encode())
    return len(result)


def changed_campaign_files(root,folder,files):
    originals=json.loads((folder/"host-plan.json").read_bytes())["files"]
    changed={}
    for name,(_,target) in files.items():
        path=root/name
        current=path.read_bytes() if path.exists() else None
        actual=hashlib.sha256(current).hexdigest() if current is not None else None
        if actual==originals[name]:
            continue
        if current!=target:
            raise RuntimeError("Cambio independiente durante la recuperación: "+name)
        changed[name]=target
    return changed


def changed_runtime_files(root,folder,files,revision):
    """A pre-publication recovery bootstrap is compatible with both host versions."""
    changed=changed_campaign_files(root,folder,files)
    pin=folder/"bootstrap-plan.json"
    if not pin.is_file():
        return changed
    bootstrap=json.loads(pin.read_bytes())
    if bootstrap.get("revision")!=revision:
        raise ValueError("La preparación del recuperador pertenece a otra versión")
    from scripts.release_bootstrap import RECOVERY_CODE
    for name,checksum in bootstrap["files"].items():
        if name not in RECOVERY_CODE or name not in files or files[name][1] is None or hashlib.sha256(files[name][1]).hexdigest()!=checksum:
            raise ValueError("Preparación del recuperador distinta de la revisión aprobada")
        if name in changed and hashlib.sha256(changed[name]).hexdigest()==checksum:
            del changed[name]
    return changed


def restore_files(root,folder,installed=None):
    data=json.loads((folder/"host-plan.json").read_bytes())["files"]
    if installed is not None:
        data={name:data[name] for name in installed}
        for name,content in installed.items():
            dest=root/name
            if (dest.read_bytes() if dest.exists() else None)!=content:
                raise RuntimeError("Edición externa detectada antes del retorno de "+name)
    for name,expected in data.items():
        if expected is not None and digest(folder/"files"/name)!=expected:
            raise ValueError("La huella de la copia de retorno no coincide")
    for name,expected in data.items():
        if expected is None:(root/name).unlink(missing_ok=True)
        else:put(root/name,(folder/"files"/name).read_bytes())


def fresh_owner_requested(root,meta,revision):
    p=root/".tools/approved-android.json"
    if not p.is_file():return False
    approval=json.loads(p.read_bytes())
    return (approval.get("revision")==revision and approval.get("apk")==meta and
            approval.get("owner_paper_reset")=={"capital_usd":"100.00","scope":"owner","archive_history":True})

def owner_epoch_committed(root):
    path=root/"data/qunbit-v02/paper_v2.sqlite3"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='native_epoch'").fetchone():
            return False
        row = db.execute("SELECT plan_json FROM native_epoch WHERE id=1 AND state='operational_paper'").fetchone()
        approval = root/".tools/approved-android.json"
        rotation = json.loads(approval.read_bytes()).get("owner_rollover") if approval.is_file() else None
        if row and rotation:
            plan = json.loads(row[0])
            return (plan.get("rollover_request") == rotation["request_id"] and
                    plan.get("previous_owner_epoch") == rotation["expected_epoch"])
        return bool(row)

def activate_fresh_owner(root,meta,revision,gate,folder):
    if not fresh_owner_requested(root,meta,revision):return False
    if not (folder/"databases/.generation.json").is_file():raise RuntimeError("owner_reset_backup_missing")
    if owner_epoch_committed(root):
        from paper_trading.native_owner_activation import admit
        if not admit(root/"data/qunbit-v02/paper_v2.sqlite3"):raise RuntimeError("owner_reset_epoch_invalid")
        return True
    rotation = json.loads((root/".tools/approved-android.json").read_bytes()).get("owner_rollover")
    command = ["scripts.native_owner_cutover","--start-fresh-100-usd"]
    if rotation:
        command = ["scripts.rotate_owner_paper","--request-id",rotation["request_id"],
                   "--expected-owner-epoch",rotation["expected_epoch"]]
    p=subprocess.run([sys.executable,"-m",*command],
                     cwd=root,env=gate.child_env(),capture_output=True,timeout=120)
    put(folder/"owner-reset-output.txt",p.stdout+b"\n"+p.stderr)
    if p.returncode:raise RuntimeError("owner_reset_failed:"+str(p.returncode))
    result=json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
    if rotation:
        if not (owner_epoch_committed(root) and result["status"]=="committed" and
                result["cash"]==[["kraken","USD","100.00"]] and not any(result["counts"].values())):
            raise RuntimeError("owner_rollover_postcondition")
        event(root,meta,"server","owner_fresh_paper_verified",{"epoch":result["epoch"],
              "reference":"USD","capital":"100.00","archive_sha256":result["archive_sha256"]})
        return True
    if not (owner_epoch_committed(root) and result.get("fresh_campaign") and result.get("source_preserved")
            and result.get("positions")==0 and result.get("equity_usd")=="100.00"):
        raise RuntimeError("owner_reset_postcondition")
    event(root,meta,"server","owner_fresh_paper_verified",{"reference":"USD","capital":"100.00",
          "positions":0,"epoch":result["verification"]["epoch_sha256"],"history_fills":result["history_fills"]})
    return True

def activate(root,meta,source,previous,revision,previous_name):
    from scripts.specialized_maintenance import specialized_operation
    with specialized_operation(root/"data/qunbit-v02/maintenance-coordination","despliegue-hp") as gate:
        if not gate.acquired:raise RuntimeError("Entrega HP diferida: "+gate.reason)
        now=config()
        if now and (now.get("mode")!="paper" or now.get("release_version") not in (previous_name,meta["versionName"])):
            raise ValueError("El servidor activo no corresponde a las revisiones aprobadas")
        folder,files=install_plan(root,source,previous,revision,meta)
        reset=fresh_owner_requested(root,meta,revision)
        if now.get("release_version")==meta["versionName"] and all(old==new for old,new in files.values()):
            if not reset or owner_epoch_committed(root):return "already_current"
        from scripts.release_recovery import latest_event
        started=latest_event(root,meta,"server","activation_started") or {}
        campaign_started=started.get("backup")==folder.name and started.get("previous")==previous_name
        if not now:
            if active_port() or not campaign_started:
                raise RuntimeError("Recuperar el servidor anterior antes de aplicar esta entrega")
            if not (folder/"databases"/".generation.json").is_file() and changed_runtime_files(root,folder,files,revision):
                raise RuntimeError("Existen cambios de código previos al sellado del respaldo")
        if now.get("release_version")==meta["versionName"] and not campaign_started:
            raise RuntimeError("El código activo de la versión anunciada no coincide con la campaña")
        capture_before(root,meta)
        if now:
            until=time.monotonic()+160
            while not idle(root):
                if time.monotonic()>until:return "waiting_safe_window"
                time.sleep(1)
            event(root,meta,"server","activation_started",dict(previous=previous_name,backup=folder.name,operation=gate.operation_id))
            stop(root)
        try:
            backup_databases(root,folder)
            for name,(old,new) in files.items():
                current=(root/name).read_bytes() if (root/name).exists() else None
                if current not in (old,new):
                    raise RuntimeError("Edición detectada antes de actualizar "+name)
                if current==new:continue
                if new is None:(root/name).unlink(missing_ok=True)
                else:put(root/name,new)
                if ((root/name).read_bytes() if (root/name).exists() else None)!=new:raise RuntimeError("Cambio concurrente en "+name)
            activate_fresh_owner(root,meta,revision,gate,folder)
        except BaseException:
            if reset and owner_epoch_committed(root):
                # The new ledger is durable; the previous engine may no longer
                # write it. Keep new code and recover only the new service.
                if not active_port():start(root)
                raise
            restore_files(root,folder,changed_runtime_files(root,folder,files,revision))
            if not active_port():start(root)
            raise
        if not active_port():start(root)
        until=time.monotonic()+135
        while time.monotonic()<until:
            live=config()
            if (live.get("mode"),live.get("release_version"))==("paper",meta["versionName"]):
                event(root,meta,"server","activation_complete",{"version":meta["versionName"],"engine":live.get("ai_engine_version"),"backup":folder.name})
                return "updated"
            time.sleep(1)
        # The release must not undo any financial row. Restore only the tracked source
        # and only if no independent edit, reservation or live order intervened.
        live=config()
        if active_port() and (not live or live.get("mode")!="paper" or not idle(root)):
            raise RuntimeError("Proceso nuevo sin salud acreditada; se conserva para reconciliación segura")
        if reset and owner_epoch_committed(root):
            raise RuntimeError("Native owner epoch committed; do not restore legacy runtime")
        if active_port():stop(root)
        restore_files(root,folder,changed_runtime_files(root,folder,files,revision))
        if not active_port():start(root)
        event(root,meta,"server","source_rollback",{"expected_previous":previous_name,"ledger_restored":False})
        raise RuntimeError("El nuevo proceso no alcanzó la versión prevista; se restauraron sus archivos anteriores")
