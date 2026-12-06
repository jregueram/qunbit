"""Deliver the exact signed APK approved locally on the HP and record its public receipt."""
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

from scripts import publish_android as release
from scripts.android_release import DIRECTORY, describe, filename, stage
from scripts.package import APK, DASHBOARD, PORTAL

ROOT = release.ROOT
APPROVED = ROOT / ".tools" / "approved-android.json"
RECEIPT = ROOT / "data" / "qunbit-v02" / "verified-android-release.json"


def portal_entry(work, path):
    """Return the exact blob ID or None when adding a previously absent portal file."""
    row = release.git(work, "ls-tree", "HEAD", "--", path)
    if not row:
        return None
    header, name = row.split("\t", 1)
    mode, kind, digest = header.split()
    if name != path or mode != "100644" or kind != "blob" or not re.fullmatch(r"[0-9a-f]{40}", digest):
        raise ValueError("Entrada de portal incompatible")
    return digest


def validate():
    plan = json.loads(APPROVED.read_bytes())
    source = Path(plan["source"]).resolve(strict=True)
    revision = plan["revision"]
    if not re.fullmatch(r"[0-9a-f]{40}",revision) or release.git(source,"rev-parse","HEAD") != revision:
        raise ValueError("Revisión Android distinta de la validada")
    if not source.is_relative_to(ROOT.parent) or source == ROOT:
        raise ValueError("Se necesita una fuente de compilación aislada junto al proyecto")
    if release.fingerprint(source) != plan["source_sha256"]:
        raise ValueError("Las fuentes ya no coinciden con la aprobación")
    if (source / "config/public-origin.txt").read_text().strip() != release.ORIGIN:
        raise ValueError("Origen público distinto del validado")
    apk = source / "dist" / APK
    meta = describe(apk,release.ORIGIN)
    if meta != plan["apk"]:
        raise ValueError("El APK no coincide con la firma, versión, tamaño y hash aprobados")
    with ZipFile(apk) as bundle:
        assets = {"dashboard/"+n[len("assets/terminal/"):] for n in bundle.namelist() if n.startswith("assets/terminal/")}
        if assets != DASHBOARD or not all(bundle.read("assets/terminal/"+n[len("dashboard/"):]) == (source/n).read_bytes() for n in assets):
            raise ValueError("Los recursos del APK difieren de la versión probada")
    return source,revision,apk,meta


def publish():
    remote=urlsplit(release.git(release.RELAY,"remote","get-url","--push","origin"))
    if (remote.scheme,remote.hostname,remote.path.removesuffix(".git")) != ("https","github.com","/saiopilatestudio/qunbit-relay"):
        raise ValueError("Canal de distribución incorrecto")
    with release.publish_lock(), TemporaryDirectory() as tmp:
        source,revision,apk,meta = validate()
        work=Path(tmp)/"relay"
        release.git(release.RELAY,"fetch","--quiet","origin","refs/heads/main:refs/remotes/origin/main")
        release.git(release.RELAY,"worktree","add","--quiet","--detach",str(work),"origin/main")
        try:
            previous=json.loads((work/DIRECTORY/"latest.json").read_bytes())
            gate=json.loads(APPROVED.read_bytes())
            if previous != meta:
                if previous != gate["previous"] or meta["versionCode"] <= previous["versionCode"]:
                    raise RuntimeError("El canal ha cambiado desde la validación. Revisa la siguiente entrega.")
                with ZipFile(work/DIRECTORY/filename(previous)) as installed, ZipFile(apk) as new:
                    natives={name for name in installed.namelist() if name.startswith("lib/")}
                    if not natives or any(installed.read(name)!=new.read(name) for name in natives):
                        raise RuntimeError("El runtime nativo difiere de la versión Android validada")
                # Never overwrite an independently updated public gateway.
                for path in PORTAL:
                    if portal_entry(work,path)!=gate["previous_portal"][path]:
                        raise RuntimeError("El portal cambió después de la validación: "+path)
                    shutil.copyfile(source/path,work/path)
                if stage(apk,work)!=meta:
                    raise RuntimeError("Los bytes preparados para el canal han cambiado")
                if validate()[3] != meta:
                    raise RuntimeError("La aprobación cambió durante el empaquetado")
                (work/release.SOURCE_RECEIPT).write_text(json.dumps(dict(sha256=gate["source_sha256"],revision=revision))+"\n","ascii")
                release.git(work,"add","--",*sorted(PORTAL),release.SOURCE_RECEIPT,DIRECTORY+"/latest.json")
                release.git(work,"add","-f","--",DIRECTORY+"/"+filename(meta))
                release.git(work,"commit","-m",f"Publica Qunbit Android {meta['versionName']} ({meta['versionCode']})")
                release.git(work,"push","--quiet","origin","HEAD:main")
            release.deploy(meta)
            if not release.verified_online(meta):
                raise RuntimeError("No se pudo verificar la descarga estable")
            from scripts.tablet_delivery import after_publish
            after_publish(ROOT, meta, apk)
            print(json.dumps(meta),flush=True)
        finally:
            release.git(release.RELAY,"worktree","remove","--force",str(work))


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        print(json.dumps(validate()[3]))
    elif not sys.argv[1:]:
        publish()
    else:
        raise SystemExit("Uso: python -m scripts.publish_verified_client [--check]")
