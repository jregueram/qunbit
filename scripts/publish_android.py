"""Publish an approved Qunbit client from the signing HP and verify its public APK."""

import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from zipfile import ZipFile

from backend.authority import exclusive
from scripts.android_release import DIRECTORY, ROOT, filename, stage
from scripts.package import APK, DASHBOARD, PORTAL

PROFILE = ROOT / ".tools/qunbit-render"
RELAY = PROFILE / "source"
ORIGIN = "https://qunbit-relay.onrender.com"
SERVICE = "srv-dc8du0s9v7es738sjl7g"
SOURCE_RECEIPT = "android-release-source.json"
MANIFEST = "android/AndroidManifest.xml"
BUILD_SCRIPT = "scripts/build-android.py"


def git(repo, *args):
    # Git transport errors can include the credential-bearing remote URL.
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise RuntimeError(f"Git {args[0]} falló ({result.returncode}).")
    return result.stdout.strip()


def inputs(source):
    paths = {MANIFEST, BUILD_SCRIPT, "config/public-origin.txt", *PORTAL}
    for folder in ("android/res", "android/src"):
        paths.update(p.relative_to(source).as_posix() for p in (source / folder).rglob("*") if p.is_file())
    return sorted(paths)


def fingerprint(source):
    digest = hashlib.sha256()
    for name in inputs(source):
        digest.update(name.encode() + b"\0" + hashlib.sha256((source / name).read_bytes()).digest())
    return digest.hexdigest()


def versioned_manifest(xml, latest):
    current = re.search(r'android:versionCode="([0-9]+)"', xml)
    declared = re.search(r'android:versionName="([A-Za-z0-9._+-]{1,60})"', xml)
    if not current or not declared:
        raise ValueError("El manifiesto Android carece de una versión válida.")
    if int(current[1]) > latest["versionCode"]:
        return xml
    version = re.fullmatch(r"(.+-beta\.)([0-9]+)", latest["versionName"])
    if not version:
        raise ValueError("Indica en el manifiesto la versión de la nueva serie.")
    code = latest["versionCode"] + 1
    name = version[1] + str(int(version[2]) + 1)
    return xml.replace(current[0], f'android:versionCode="{code}"').replace(declared[0], f'android:versionName="{name}"')


def verified_online(meta):
    try:
        with urlopen(ORIGIN + "/android/latest.json", timeout=15) as stream:
            if json.load(stream) != meta:
                return False
        with urlopen(ORIGIN + "/android/qunbit.apk", timeout=30) as stream:
            if stream.url != ORIGIN + "/android/" + filename(meta):
                return False
            data = stream.read(meta["size"] + 1)
        return len(data) == meta["size"] and hashlib.sha256(data).hexdigest() == meta["sha256"]
    except (OSError, ValueError):
        return False


def deploy(meta):
    if verified_online(meta):
        return
    env = os.environ.copy()
    env["RENDER_CLI_CONFIG_DIR"] = (PROFILE / "current-cli.txt").read_text().strip()
    cli = ROOT / ".tools/render-cli/render.exe"
    subprocess.run([cli, "deploys", "create", SERVICE, "--confirm", "--wait", "-o", "json"],
                   env=env, check=True, stdout=subprocess.DEVNULL, timeout=900)
    for _ in range(12):
        if verified_online(meta):
            return
        time.sleep(5)
    raise RuntimeError("Render aún no devuelve el manifiesto y el APK esperados. Repite la entrega para verificarla.")


@contextmanager
def publish_lock():
    deadline = time.monotonic() + 1200
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(exclusive(PROFILE / "android-publish-lock"))
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(2)
        yield


def prepare(work, temp, previous, source_hash, source, revision):
    manifest = temp / "AndroidManifest.xml"
    manifest.write_text(versioned_manifest((source / MANIFEST).read_text("utf-8"), previous), "utf-8")
    subprocess.run([sys.executable, "-m", "unittest", "tests.test_render_release",
                    "infrastructure.render.test_gateway"], cwd=source, check=True)
    subprocess.run([sys.executable, source / BUILD_SCRIPT, "--origin", ORIGIN, "--manifest", manifest], cwd=source, check=True)
    apk = source / "dist" / APK
    with ZipFile(apk) as archive:
        bundled = {p.removeprefix("assets/terminal/") for p in archive.namelist() if p.startswith("assets/terminal/")}
        if bundled != {p.removeprefix("dashboard/") for p in DASHBOARD}:
            raise RuntimeError("Revisa la lista de recursos públicos del APK.")
        for name in DASHBOARD:
            if archive.read("assets/terminal/" + name.removeprefix("dashboard/")) != (source / name).read_bytes():
                raise RuntimeError(f"El APK y el panel difieren en {name}.")
    for name in PORTAL:
        shutil.copyfile(source / name, work / name)
    meta = stage(apk, work)
    if source_hash != fingerprint(source):
        raise RuntimeError("Las fuentes cambiaron durante la compilación. Repite la entrega cuando estén listas.")
    (work / SOURCE_RECEIPT).write_text(json.dumps({"sha256": source_hash, "revision": revision}) + "\n", "ascii")
    git(work, "add", "--", *sorted(PORTAL), SOURCE_RECEIPT, DIRECTORY + "/latest.json")
    git(work, "add", "-f", "--", DIRECTORY + "/" + filename(meta))
    git(work, "commit", "-m", f"Publica Qunbit Android {meta['versionName']} ({meta['versionCode']})")
    if revision:
        from scripts.release_recovery import intent
        intent(ROOT,meta,revision)
    git(work, "push", "--quiet", "origin", "HEAD:main")
    return meta


def publish(source=ROOT, revision=None):
    approval=ROOT/".tools/approved-android.json"
    if approval.is_file() and json.loads(approval.read_bytes()).get("channel")=="tailnet":
        raise RuntimeError("This HP uses the approved private Tailnet publisher")
    from scripts.specialized_maintenance import specialized_operation
    with specialized_operation(ROOT/"data/qunbit-v02/maintenance-coordination","publicacion-oficial") as gate:
        if not gate.acquired:
            raise RuntimeError("Publicación diferida: "+gate.reason)
        return _publish(source,revision)


def _publish(source=ROOT, revision=None):
    origin = (source / "config/public-origin.txt").read_text().strip()
    remote = urlsplit(git(RELAY, "remote", "get-url", "--push", "origin"))
    if origin != ORIGIN or (remote.scheme, remote.hostname, remote.path.removesuffix(".git")) != (
        "https", "github.com", "/saiopilatestudio/qunbit-relay"
    ):
        raise RuntimeError("El origen o el repositorio de publicación no coincide con Qunbit.")
    with publish_lock(), TemporaryDirectory() as temp_dir:
        temp = Path(temp_dir)
        work = temp / "release"
        git(RELAY, "fetch", "--quiet", "origin", "refs/heads/main:refs/remotes/origin/main")
        git(RELAY, "worktree", "add", "--quiet", "--detach", str(work), "origin/main")
        try:
            latest = json.loads((work / DIRECTORY / "latest.json").read_bytes())
            published_before = latest.copy()
            receipt = work / SOURCE_RECEIPT
            source_hash = fingerprint(source)
            last = json.loads(receipt.read_bytes()) if receipt.exists() else {}
            if revision and last.get("revision") and last["revision"] != revision:
                newer_published = subprocess.run(
                    ["git", "-C", ROOT, "merge-base", "--is-ancestor", revision, last["revision"]],
                    capture_output=True,
                )
                if newer_published.returncode == 0:
                    print("Una entrega posterior ya contiene este commit.")
                    return
            if last.get("sha256") != source_hash or (revision and last.get("revision") != revision):
                latest = prepare(work, temp, latest, source_hash, source, revision)
            target = ROOT / "dist" / f"Qunbit-{latest['versionName']}.apk"
            target.parent.mkdir(exist_ok=True)
            from scripts.release_transition import capture_before
            capture_before(ROOT,latest)
            deploy(latest)
            if not verified_online(latest):
                raise RuntimeError("No se pudo acreditar la descarga estable de todos los bytes")
            from scripts.tablet_delivery import after_publish
            after_publish(ROOT,latest,work/DIRECTORY/filename(latest),source=source,revision=revision,
                          previous=last.get("revision"),previous_name=published_before["versionName"])
            print(f"Publicado y verificado: {target.name} ({latest['versionCode']})\n{ORIGIN}/android/qunbit.apk", flush=True)
        finally:
            git(RELAY, "worktree", "remove", "--force", str(work))


def ready_revision(repo):
    if git(repo, "rev-parse", "--abbrev-ref", "HEAD") != "main":
        return None
    rev, *parents = git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    runtime = ("agents", "android", "backend", "brokers", "compliance", "config",
               "dashboard", "database", "digital_twin", "engines", "infrastructure",
               "learning", "paper_trading", "risk", "security", "shadow_trading", "strategies")
    changes = git(repo, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z",
                  *parents[:1], rev).split("\0")
    for path in changes:
        if path.startswith("extensions/hybrid/qunbit_extension/") or path in {
            BUILD_SCRIPT, "Qunbit.pyw", "requirements.txt", "extensions/hybrid/requirements.lock",
            "extensions/hybrid/forecast_worker.py", "scripts/install-hybrid.ps1",
        } or (
            path.split("/", 1)[0] in runtime and not path.endswith((".md", ".rst"))
            and not Path(path).name.startswith("test_")
        ):
            return rev
    return None


@contextmanager
def committed_source(repo, revision):
    with TemporaryDirectory() as temp_dir:
        source = Path(temp_dir) / "source"
        git(repo, "worktree", "add", "--quiet", "--detach", str(source), revision)
        tool_link = source / ".tools"
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(repo / ".tools"), str(tool_link))
            else:
                tool_link.symlink_to(repo / ".tools", target_is_directory=True)
            yield source
        finally:
            if tool_link.is_junction():
                tool_link.rmdir()
            elif tool_link.is_symlink():
                tool_link.unlink()
            git(repo, "worktree", "remove", "--force", str(source))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--from-commit", action="store_true", help="Publica el último commit funcional de main desde sus fuentes exactas.")
    args = cli.parse_args()
    if args.from_commit:
        revision = ready_revision(ROOT)
        if revision:
            with committed_source(ROOT, revision) as snapshot:
                publish(snapshot, revision)
    else:
        publish()
