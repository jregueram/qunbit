"""Arranque de una única autoridad paper en un disco persistente de Render."""

import os
from pathlib import Path
import re
from waitress import create_server
from werkzeug.wrappers import Request, Response

from backend.server import runtime, serve


MOUNT = Path("/var/data/qunbit")
RENDER_ORIGIN = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.onrender\.com"
)
DATABASES = (
    "paper_v2.sqlite3",
    "identity.sqlite3",
    "agents.sqlite3",
    "agents-manifest.sqlite3",
)


def address(env):
    origin = env.get("RENDER_EXTERNAL_URL", "").removesuffix("/")
    if not RENDER_ORIGIN.fullmatch(origin):
        raise ValueError(
            "RENDER_EXTERNAL_URL debe ser el origen HTTPS asignado por Render"
        )
    if env.get("QUNBIT_PUBLIC_ORIGIN", origin).removesuffix("/") != origin:
        raise ValueError("El origen configurado no coincide con la URL del Web Service")
    port = int(env.get("PORT", "10000"))
    if not 1 <= port <= 65535:
        raise ValueError("Puerto del Web Service fuera de rango")
    return origin, port


def require_disk(mount, mountinfo):
    # mountinfo también identifica los bind mounts que Path.is_mount() puede omitir.
    for line in mountinfo.splitlines():
        left, _, right = line.partition(" - ")
        fields = left.split()
        filesystem = right.split()
        if len(fields) < 6 or fields[4] != mount.as_posix() or len(filesystem) < 3:
            continue
        writable = "rw" in fields[5].split(",") and "rw" in filesystem[2].split(",")
        if writable and filesystem[0] not in {"tmpfs", "ramfs", "overlay"}:
            return
    raise RuntimeError(f"Falta el disco persistente de lectura y escritura en {mount}")


@Request.application
def importing(req):
    if req.method == "GET" and req.path == "/healthz":
        return Response('{"status":"awaiting_import"}', mimetype="application/json")
    return Response(
        "Qunbit está esperando la restauración de la cartera.",
        status=503,
        headers={"Cache-Control": "no-store"},
    )


def run(mount, port):
    data = mount / "portfolio"
    if all((data / name).is_file() for name in DATABASES):
        with runtime(data, port, host="0.0.0.0") as (server, app):
            print(f"Qunbit paper | {app.settings.origin}", flush=True)
            serve(server)
        return
    print(
        "Qunbit espera la restauración de la cartera en el disco persistente.",
        flush=True,
    )
    server = create_server(
        importing,
        host="0.0.0.0",
        port=port,
        threads=2,
        connection_limit=32,
        channel_timeout=20,
        max_request_header_size=12288,
        max_request_body_size=8192,
        expose_tracebacks=False,
        ident="Qunbit",
    )
    try:
        serve(server)
    finally:
        server.close()
        server.task_dispatcher.shutdown()


def main():
    origin, port = address(os.environ)
    require_disk(MOUNT, Path("/proc/self/mountinfo").read_text(encoding="utf-8"))
    os.environ["QUNBIT_PUBLIC_ORIGIN"] = origin
    run(MOUNT, port)


if __name__ == "__main__":
    main()
