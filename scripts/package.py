"""Empaqueta el código del commit, el APK público y el portal mínimo de Render."""

import hashlib
import gzip
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZIP_DEFLATED
if __package__:
    from . import android_release
else:
    import android_release

ROOT = Path(__file__).resolve().parents[1]
APK = "qunbit-v1.1-beta-debug.apk"
GATEWAY = "qunbit-render-gateway.zip"
RELEASE = "qunbit-v1.1-beta.zip"
DASHBOARD = {
    "dashboard/" + name
    for name in (
        "index.html",
        "community.html",
        "mi-cuenta.html",
        "mi-cuenta.js",
        "aportacion.html",
        "aportacion.js",
        "community.js",
        "community.css",
        "qwen-peer.js",
        "app.js",
        "views.js",
        "personal.js",
        "personal.css",
        "markets.js",
        "style.css",
        "instrument.woff2",
        "plex.woff2",
        "qunbit-icon.png",
        "qunbit-logo.svg",
        "qunbit-logo-inverse.svg",
        "qunbit-symbol.svg",
        "licenses/IBMPlexMono-Web-OFL.txt",
        "licenses/InstrumentSans-OFL.txt",
    )
}
PORTAL = DASHBOARD | {
    "infrastructure/render/gateway/" + name
    for name in ("package.json", "package-lock.json", "server.mjs")
}


def check_path(name):
    p = PurePosixPath(name.lower())
    private = {
        "data",
        "dist",
        ".tools",
        ".git",
        ".venv",
        ".terraform",
        "__pycache__",
        "node_modules",
        ".ssh",
    }
    suffixes = (
        ".sqlite",
        ".sqlite3",
        ".db",
        ".jks",
        ".keystore",
        ".key",
        ".pem",
        ".dpapi",
        ".vault",
        ".p12",
        ".token",
        ".tfstate",
        ".tfstate.backup",
        ".tfvars",
        ".tfvars.json",
        ".pfx",
        ".log",
    )
    if (
        p.is_absolute()
        or "\\" in name
        or ".." in p.parts
        or bool(private.intersection(p.parts))
        or p.name in {
            "operaciones_qunbit.json", "informe_paper_manana.md",
            "spot_signal_incidents.json", "incidentes-repetidos.json",
        }
        or (p.name.startswith(".env") and name != ".env.example")
        or p.name.endswith(suffixes)
        or any(part.startswith((".tools-", ".venv-", "data-")) for part in p.parts)
    ):
        raise ValueError(f"Archivo privado inesperado: {name}")


def check_content(source, name):
    p = PurePosixPath(name.lower())
    raw = source.read(name)
    if p.suffix == ".gz":
        raw = gzip.decompress(raw)
    if re.search(rb"^-----BEGIN (?:OPENSSH |RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----\r?$", raw, re.M):
        raise ValueError(f"Material de clave privada inesperado: {name}")
    if p.suffix in {".py", ".pyw", ".js", ".mjs", ".java", ".ps1"}:
        # Sources and tests define the field names in private exported reports.
        return
    # Reconoce el informe del titular aunque se copie con otro nombre.
    markers = (
        b'"recibos_normalizados"', b'"saldo_abierto_al_corte"',
        b"# Informe privado de la cartera paper del titular",
    )
    wallet_export = b'"capital_movements"' in raw and b'"operations"' in raw
    if wallet_export or any(marker in raw for marker in markers):
        raise ValueError(f"Informe privado inesperado: {name}")


def verify_apk(apk, source):
    names = set(apk.namelist())
    if (
        not {"AndroidManifest.xml", "classes.dex", "resources.arsc"} <= names
        or apk.testzip()
    ):
        raise ValueError("APK incompleto o dañado")
    if any(
        "qunbit_lan_ca" in name.lower()
        or name.lower().endswith((".key", ".token", ".pem", ".p12"))
        for name in names
    ):
        raise ValueError("El APK de vinculación privada no es distribuible")
    if not PORTAL <= set(source.namelist()):
        raise ValueError("El commit carece de componentes del portal Render")
    for path in DASHBOARD:
        expected = source.read(path)
        actual = apk.read("assets/terminal/" + path.removeprefix("dashboard/"))
        if PurePosixPath(path).suffix in (".html", ".css", ".js", ".txt", ".svg"):
            expected = expected.replace(b"\r\n", b"\n")
            actual = actual.replace(b"\r\n", b"\n")
        if expected != actual:
            raise ValueError(f"El APK requiere recompilación: {path}")
    origin = source.read("config/public-origin.txt").strip()
    if origin and origin not in apk.read("classes.dex"):
        raise ValueError("El APK y el lanzador tienen orígenes diferentes")


def package(dist, source, revision):
    apk_path = dist / APK
    with ZipFile(apk_path) as apk:
        verify_apk(apk, source)
    metadata = android_release.describe(apk_path, source.read("config/public-origin.txt").decode("ascii").strip())
    prefix = android_release.DIRECTORY + "/"
    apk_entry = prefix + android_release.filename(metadata)
    for info in source.infolist():
        check_path(info.filename)
        if not info.is_dir():
            check_content(source, info.filename)
    with TemporaryDirectory(dir=dist) as temp:
        stage = Path(temp)
        with ZipFile(stage / GATEWAY, "w", ZIP_DEFLATED) as gateway:
            for name in sorted(PORTAL):
                gateway.writestr(name, source.read(name))
            gateway.writestr(prefix + "latest.json", android_release.encode(metadata))
            gateway.write(apk_path, apk_entry)
        with ZipFile(stage / RELEASE, "w", ZIP_DEFLATED) as out:
            for info in source.infolist():
                if not info.is_dir():
                    out.writestr(info.filename, source.read(info))
            out.writestr("REVISION.txt", revision + "\n")
            out.write(apk_path, "dist/" + APK)
            out.write(stage / GATEWAY, "dist/" + GATEWAY)
        with ZipFile(stage / RELEASE) as release, ZipFile(stage / GATEWAY) as gateway:
            if (
                release.testzip()
                or gateway.testzip()
                or set(gateway.namelist()) != PORTAL | {apk_entry, prefix + "latest.json"}
            ):
                raise ValueError("Falló la verificación de los paquetes")
            for artifact in (apk_path, stage / GATEWAY):
                if release.read("dist/" + artifact.name) != artifact.read_bytes():
                    raise ValueError("Artefacto dañado")
        lines = [
            hashlib.sha256(p.read_bytes()).hexdigest() + "  " + p.name
            for p in (stage / RELEASE, apk_path, stage / GATEWAY)
        ]
        (stage / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="ascii")
        for name in (GATEWAY, RELEASE, "SHA256SUMS.txt"):
            (stage / name).replace(dist / name)


def main():
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT).strip():
        raise SystemExit(
            "Antes de empaquetar registra los cambios del árbol de trabajo."
        )
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    raw = subprocess.check_output(
        ["git", "archive", "--format=zip", revision], cwd=ROOT
    )
    with ZipFile(io.BytesIO(raw)) as source:
        package(dist, source, revision)
    print(RELEASE, (dist / RELEASE).stat().st_size, "bytes", revision)


if __name__ == "__main__":
    main()
