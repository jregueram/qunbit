"""Construye desde el PC el contexto privado mínimo que la VM necesita para Docker."""

import argparse
import ast
import gzip
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# Todos los demás datos del equipo, bases, configuraciones de identidad y claves
# quedan fuera del archivo. Cada entrada de app es necesaria en tiempo de ejecución.
FILES = (
    "agents/public_archive.json",
    "research_data/ecb_chf_eur_2024_2025.csv",
    "dashboard/index.html",
    "dashboard/qwen-peer.js",
    "dashboard/app.js",
    "dashboard/views.js",
    "dashboard/personal.js",
    "dashboard/personal.css",
    "dashboard/style.css",
    "dashboard/instrument.woff2",
    "dashboard/plex.woff2",
    "dashboard/qunbit-icon.png",
    "dashboard/qunbit-logo-inverse.svg",
    "dashboard/qunbit-logo.svg",
    "dashboard/qunbit-symbol.svg",
    "dashboard/licenses/IBMPlexMono-Web-OFL.txt",
    "dashboard/licenses/InstrumentSans-OFL.txt",
)
DEPLOY = (
    "Caddyfile",
    "Dockerfile",
    "requirements.lock",
    "qunbit.service",
    "qunbit-web-firewall.service",
    "install.sh",
)


def runtime_modules():
    pending = ["backend/server.py", "backend/identity.py"]
    included = set()
    while pending:
        relative = pending.pop()
        if relative in included:
            continue
        included.add(relative)
        tree = ast.parse((ROOT / relative).read_bytes())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.add(node.module)
                names.update(f"{node.module}.{a.name}" for a in node.names)
        for name in names:
            path = name.replace(".", "/") + ".py"
            if (ROOT / path).is_file():
                pending.append(path)
    return included


def package(target):
    paths = {f"app/{f}": ROOT / f for f in (*FILES, *runtime_modules())}
    paths.update({f: HERE / f for f in DEPLOY})
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as pending:
        temp = Path(pending.name)
    try:
        with (
            temp.open("wb") as stream,
            gzip.GzipFile(
                filename="", mode="wb", fileobj=stream, mtime=0
            ) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as archive,
        ):
            for name, file in sorted(paths.items()):
                body = file.read_bytes()
                if file.suffix in (
                    ".sh",
                    ".tf",
                    ".service",
                    ".py",
                    ".js",
                    ".css",
                    ".csv",
                    ".json",
                    ".lock",
                ) or file.name in ("Dockerfile", "Caddyfile"):
                    body = body.replace(b"\r\n", b"\n")
                info = tarfile.TarInfo(f"qunbit-service/{name}")
                info.mode = 0o755 if name == "install.sh" else 0o644
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        with tarfile.open(temp, "r:gz") as built:
            assert len(built.getmembers()) == len(paths)
            for item in built:
                assert (
                    item.isfile() and len(built.extractfile(item).read()) == item.size
                )
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    print(f"{target}\nSHA256 {hashlib.sha256(target.read_bytes()).hexdigest()}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--out", type=Path, default=ROOT / "dist/qunbit-oracle-service.tar.gz"
    )
    package(cli.parse_args().out)
