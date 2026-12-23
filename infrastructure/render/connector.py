"""Conector saliente del HP para el portal Qunbit en Render Free."""

import argparse
import asyncio
import base64
import json
import os
import random
import re
import secrets
import socket
import time
from contextlib import closing
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from backend.authority import exclusive

PROFILE = Path(__file__).resolve().parents[2] / ".tools" / "qunbit-render"
UPSTREAM = ("127.0.0.1", 8765)
READS = {
    "/api/" + p
    for p in ("config", "me", "state", "stats", "orders", "agents", "news", "watch","markets",
              "learning/evidence", "hybrid/capabilities", "quantum/orchestration", "committee/opportunities", "codex-cycle", "qwen")
}
READS.update(("/api/personal-finance", "/api/community/finance"))
READS.update("/api/community/" + name for name in ("me", "feed", "ranking", "paper-chart"))
WRITES = {
    "/api/" + p
    for p in ("codex-cycle", "qwen", "export/json", "login", "logout", "control", "paper-fund", "watch", "watch/refresh","market-order/preview","market-order/execute")
}
WRITES.update(("/api/personal-finance", "/api/community/finance"))
WRITES.update(
    "/api/community/" + name
    for name in ("register", "login", "logout", "like", "post", "allocation", "capital")
)
CONTRIBUTION_ENROLL = "/api/contributions/enroll"
CONTRIBUTION_WORK = {"/api/contributions/" + name for name in ("claim", "complete", "revoke", "stats")}
CONTRIBUTION_WORK.update("/api/cluster/" + name for name in ("enroll", "claim", "complete"))
READS.add("/api/cluster/status")
WRITES.update(("/api/cluster/pair", "/api/cluster/control"))
READS.add("/api/contributions/report")
READS.add("/api/contributions/totals")
WRITES.add("/api/contributions/report")
WRITES.update(CONTRIBUTION_WORK | {CONTRIBUTION_ENROLL})
PUBLIC_ACCOUNT = {"/api/community/" + name for name in ("email/verify","password/request","password/reset")}
READS.add("/api/community/email/status")
WRITES.update(PUBLIC_ACCOUNT | {"/api/community/email/request"})
OPENS_SESSION = {"/api/login", "/api/community/login", "/api/community/register"}
PHOTO = re.compile(r"/api/(?:news|community)/photo/[a-f0-9]{64}", re.ASCII)
FINANCE_MONTH = re.compile(r"/api/(?:personal-finance|community/finance)\?month=[0-9]{4}-(?:0[1-9]|1[0-2])", re.ASCII)
MARKET_PAGE = re.compile(r"/api/markets\?page=[1-9][0-9]{0,3}&q=(?:[a-f0-9]{2}){0,96}&category=[a-z_]{1,32}&status=[a-z_]{1,32}(?:&view=(?:assets|products))?",re.ASCII)
MEMBER_FEED = re.compile(
    r"/api/community/feed\?nickname=[a-z0-9][a-z0-9_]{2,31}", re.ASCII
)
COMMUNITY_POST_LIMIT = 360 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}", re.ASCII)
IDENTIFIER = re.compile(r"[a-f0-9-]{36}", re.ASCII)
RECONNECT_FILE = "reconnect.request"
# The relay can sleep after fifteen minutes without user traffic. Discard a
# silent local socket even if Windows still reports it as ESTABLISHED.
IDLE_LEASE_SECONDS = 17 * 60


def suspended_seconds():
    if os.name == "nt":
        import ctypes

        awake_ticks = ctypes.c_uint64()
        kernel = ctypes.windll.kernel32
        kernel.GetTickCount64.restype = ctypes.c_uint64
        if kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake_ticks)):
            return kernel.GetTickCount64() / 1000 - awake_ticks.value / 10_000_000
    elif hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    return time.time() - time.monotonic()


def reconnect_stamp(profile):
    try:
        return (profile / RECONNECT_FILE).stat().st_mtime_ns
    except FileNotFoundError:
        return None


def transport_options(ws):
    # Kernel TCP probes detect broken network paths without WebSocket messages
    # or HTTP visits that would keep a free Render instance running.
    sock = ws.transport.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for option, value in (("TCP_KEEPIDLE", 45), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, option):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, option), value)
    except OSError:
        pass


def log_event(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message, flush=True)


async def monitor_transport(ws, last_request, profile, *, interval=2):
    previous_sleep = suspended_seconds()
    marker = reconnect_stamp(profile)
    previous_tick = time.monotonic()
    while True:
        await asyncio.sleep(interval)
        now = time.monotonic()
        slept = suspended_seconds()
        if abs(slept - previous_sleep) > 2 or now - previous_tick > max(30, 4 * interval):
            reason = "Reanudación del HP"
        elif reconnect_stamp(profile) != marker:
            reason = "Reconexión solicitada por el escritorio"
        elif now - last_request() >= IDLE_LEASE_SECONDS:
            reason = "Canal sin peticiones durante diecisiete minutos"
        else:
            previous_sleep, previous_tick = slept, now
            continue
        log_event(reason + "; se renueva el transporte")
        ws.transport.abort()
        return


def valid_origin(origin):
    if not re.fullmatch(
        r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.onrender\.com", origin
    ):
        raise ValueError("Se requiere el dominio HTTPS asignado al servicio Render")
    return origin


def awake(origin):
    # Render responde robots.txt en su borde mientras el servicio duerme.
    # Sólo una instancia que ya esté despierta puede devolver esta cabecera propia.
    with closing(HTTPSConnection(urlsplit(origin).hostname, timeout=5)) as http:
        http.request("GET", "/robots.txt", headers={"User-Agent": "Qunbit-PC/1.0.0-beta.1"})
        with http.getresponse() as res:
            return res.status == 200 and res.getheader("X-Qunbit-Gateway") == "1"


def failure(identifier, status, message):
    data = json.dumps({"error": message}).encode()
    return {
        "id": identifier,
        "status": status,
        "type": "application/json",
        "body": base64.b64encode(data).decode("ascii"),
    }


def dispatch(message, upstream=UPSTREAM):
    identifier = message["id"]
    method = message.get("method")
    path = message.get("path")
    session = message.get("session")
    if not isinstance(path, str) or not (
        (
            method == "GET"
            and (path in READS or PHOTO.fullmatch(path) or MEMBER_FEED.fullmatch(path) or MARKET_PAGE.fullmatch(path) or FINANCE_MONTH.fullmatch(path))
        )
        or (method == "POST" and path in WRITES)
    ):
        return failure(identifier, 404, "Recurso desconocido")
    if not isinstance(session, str) or (session and not TOKEN.fullmatch(session)):
        return failure(identifier, 401, "Sesión inválida")
    if path != "/api/config" and path not in OPENS_SESSION and path not in CONTRIBUTION_WORK and path not in PUBLIC_ACCOUNT and not session:
        return failure(identifier, 401, "Inicia sesión con tu correo y contraseña")
    host = f"{upstream[0]}:{upstream[1]}"
    headers = {"Host": host, "Accept": "application/json", "Connection": "close"}
    social = path.startswith("/api/community/") or (path in (CONTRIBUTION_ENROLL,"/api/contributions/totals") and message.get("member_enroll") is True)
    cookie = "qunbit-community" if social else "qunbit-session"
    if session and path not in CONTRIBUTION_WORK and path not in PUBLIC_ACCOUNT:
        headers["Cookie"] = f"{cookie}={session}"
    body = None
    if method == "POST":
        if type(message.get("payload")) is not dict:
            return failure(identifier, 400, "Se requiere JSON")
        body = json.dumps(
            message["payload"],
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        if len(body) > (
            COMMUNITY_POST_LIMIT if path == "/api/community/post" else 8192
        ):
            return failure(identifier, 413, "Petición demasiado grande")
        headers.update({"Content-Type": "application/json", "Origin": f"http://{host}"})
    try:
        with closing(HTTPConnection(*upstream, timeout=7)) as http:
            http.request(method, path, body, headers)
            with http.getresponse() as res:
                mime = (
                    (res.getheader("Content-Type") or "").split(";")[0].strip().lower()
                )
                image = bool(PHOTO.fullmatch(path) and res.status == 200)
                limit = 2097152
                kinds = ("application/json",)
                if image:
                    limit = 256 * 1024 if social else 512000
                    kinds = (
                        ("image/jpeg",)
                        if social
                        else ("image/jpeg", "image/png", "image/webp")
                    )
                if mime not in kinds:
                    return failure(identifier, 502, "Tipo de respuesta inesperado")
                data = res.read(limit + 1)
                if len(data) > limit:
                    return failure(identifier, 502, "Respuesta demasiado grande")
                reply = {
                    "id": identifier,
                    "status": res.status,
                    "type": mime,
                    "body": base64.b64encode(data).decode("ascii"),
                }
                if path in OPENS_SESSION and res.status == 200:
                    cookies = SimpleCookie()
                    for key, value in res.getheaders():
                        if key.lower() == "set-cookie":
                            cookies.load(value)
                    issued = cookies.get(cookie)
                    if not issued or not TOKEN.fullmatch(issued.value):
                        return failure(
                            identifier, 502, "Sesión de Qunbit no disponible"
                        )
                    reply["session"] = issued.value
                    ages = {"": None, "43200": 43200, "2592000": 2592000}
                    age = issued["max-age"]
                    if age not in ages:
                        return failure(identifier, 502, "Duración de sesión no válida")
                    reply["sessionAge"] = ages[age]
                return reply
    except OSError, HTTPException:
        return failure(identifier, 503, "No se pudo consultar Qunbit en el HP")


async def connected_socket(uri, token, upstream=UPSTREAM, *, profile=PROFILE):
    async with connect(
        uri,
        additional_headers={"Authorization": "Bearer " + token},
        ping_interval=None,
        compression=None,
        proxy=None,
        open_timeout=8,
        close_timeout=2,
        max_size=COMMUNITY_POST_LIMIT + 1024,
        max_queue=8,
    ) as ws:
        transport_options(ws)
        log_event("Canal autenticado con la pasarela")
        last_request = time.monotonic()
        guard = asyncio.create_task(monitor_transport(ws, lambda: last_request, profile))
        pending = set()

        async def answer(message):
            try:
                reply = await asyncio.to_thread(dispatch, message, upstream)
            except TypeError, ValueError, UnicodeError, HTTPException:
                reply = failure(message["id"], 400, "Petición no válida")
            try:
                await ws.send(json.dumps(reply, separators=(",", ":")))
            except OSError, WebSocketException:
                pass

        try:
            async for raw in ws:
                last_request = time.monotonic()
                message = json.loads(raw)
                if not isinstance(message, dict) or not IDENTIFIER.fullmatch(
                    str(message.get("id", ""))
                ):
                    await ws.close(1008, "Mensaje incorrecto")
                    break
                if len(pending) >= 16:
                    await ws.send(
                        json.dumps(failure(message["id"], 429, "Motor ocupado"))
                    )
                    continue
                task = asyncio.create_task(answer(message))
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            guard.cancel()
            await asyncio.gather(guard, return_exceptions=True)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)


async def serve(origin, token):
    wait = 2
    while True:
        start = time.monotonic()
        try:
            if not await asyncio.to_thread(awake, origin):
                await asyncio.sleep(5 + random.random() * 2)
                continue
            await connected_socket(
                "wss://" + urlsplit(origin).hostname + "/connector", token
            )
        except InvalidStatus as exc:
            if exc.response.status_code == 403:
                raise SystemExit(
                    "Render rechazó la credencial del conector. Revisa la configuración."
                ) from None
        except OSError, HTTPException, WebSocketException, TimeoutError, ValueError:
            pass
        if time.monotonic() - start > 60:
            wait = 2
        await asyncio.sleep(wait + random.random())
        wait = min(wait * 2, 30)


def prepare_token():
    PROFILE.mkdir(mode=0o700, parents=True, exist_ok=True)
    token_file = PROFILE / "device.token"
    if not token_file.exists():
        with open(
            os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "w",
            encoding="ascii",
        ) as f:
            f.write(secrets.token_urlsafe(32))


def configure(origin):
    valid_origin(origin)
    prepare_token()
    origin_file = PROFILE / "origin.txt"
    temporary = PROFILE / ("origin-" + secrets.token_hex(8) + ".tmp")
    temporary.write_text(origin, encoding="ascii")
    temporary.replace(origin_file)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(dest="action", required=True)
    cli.add_parser("prepare")
    cli.add_parser("configure").add_argument("--origin", required=True)
    cli.add_parser("run")
    args = parser.parse_args()
    if args.action == "prepare":
        prepare_token()
        print("Credencial del conector preparada en el perfil privado.")
        return
    if args.action == "configure":
        configure(args.origin)
        print("Origen y credencial del equipo preparados.")
        return
    origin = valid_origin((PROFILE / "origin.txt").read_text(encoding="ascii").strip())
    token = (PROFILE / "device.token").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Credencial local inválida")
    with exclusive(PROFILE):
        asyncio.run(serve(origin, token))


if __name__ == "__main__":
    main()
