import asyncio
import base64
import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
import unittest
from contextlib import closing, suppress
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus
from werkzeug.serving import WSGIRequestHandler, make_server

from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from infrastructure.render.connector import connected_socket, dispatch, monitor_transport, RECONNECT_FILE
from paper_trading.v2_engine import Engine
from paper_trading.v2_stream import WS_SOURCE
from tests.test_v2_engine import Advisor, Frames

ROOT = Path(__file__).resolve().parents[2]
PHOTO_ID = "a" * 64


class Quiet(WSGIRequestHandler):
    def log(self, *args):
        pass


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    async def test_silent_connector_revalidates_on_resume_idle_and_desktop_request(self):
        for scenario in ("resume", "idle", "desktop"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                profile = Path(temp)
                ws = Mock()
                ticks = [1, 5] if scenario == "resume" else [1, 1, 1, 1]
                with patch("infrastructure.render.connector.suspended_seconds", side_effect=ticks):
                    with patch("infrastructure.render.connector.IDLE_LEASE_SECONDS", 0 if scenario == "idle" else 3600):
                        last_request = time.monotonic()
                        task = asyncio.create_task(monitor_transport(
                            ws, lambda: last_request, profile, interval=.02
                        ))
                        await asyncio.sleep(.005)
                        if scenario == "desktop":
                            (profile / RECONNECT_FILE).touch()
                        await asyncio.wait_for(task, timeout=1)
                ws.transport.abort.assert_called_once_with()
                ws.send.assert_not_called()

    async def test_real_gateway_cookie_stats_photo_and_reconnection(self):
        if (
            not shutil.which("node")
            or not (ROOT / "infrastructure/render/gateway/node_modules/ws").is_dir()
        ):
            self.skipTest(
                "Instala Node y ejecuta npm ci --prefix infrastructure/render/gateway"
            )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = Path(temp.name)
        engine_http = make_server(
            "127.0.0.1", 0, None, threaded=True, request_handler=Quiet
        )
        local_address = engine_http.server_address[:2]
        settings = Settings("http://127.0.0.1:" + str(local_address[1]))
        accounts = Accounts(store / "identity.sqlite3", settings)
        password = secrets.token_urlsafe(24)
        accounts.email_register("test@example.com", password)
        roles = Registry(store / "agents.sqlite3")
        image = (ROOT / "dashboard/qunbit-icon.png").read_bytes()
        roles.news_photo = lambda name: (
            ("image/png", image) if name == PHOTO_ID else None
        )
        frames = Frames()
        frames.source = WS_SOURCE
        engine = Engine(store, Advisor(), feed=frames, clock=lambda: frames.now)
        for _ in range(3):
            frames.now += 1
            engine.step()
        engine_http.app = Application(settings, accounts, engine, roles)
        thread = threading.Thread(target=engine_http.serve_forever)
        thread.start()
        self.addCleanup(engine_http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(engine_http.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        uri = f"ws://127.0.0.1:{port}/connector"
        token = secrets.token_urlsafe(32)
        downloads = store / "android"
        downloads.mkdir()
        apk = b"public test artifact"
        manifest = {"versionCode": 12, "versionName": "test", "size": len(apk), "sha256": hashlib.sha256(apk).hexdigest()}
        (downloads / "latest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (downloads / "qunbit-12.apk").write_bytes(apk)
        code = """import {gateway} from './infrastructure/render/gateway/server.mjs';
        gateway(process.env.ORIGIN,process.env.TEST_TOKEN,new URL(process.env.DOWNLOADS)).listen(Number(process.env.PORT),'127.0.0.1');"""
        proc = await asyncio.create_subprocess_exec(
            "node",
            "--input-type=module",
            "-e",
            code,
            cwd=ROOT,
            env={
                **os.environ,
                "ORIGIN": origin,
                "PORT": str(port),
                "TEST_TOKEN": token,
                "DOWNLOADS": downloads.as_uri() + "/",
            },
        )

        async def stop_gateway():
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()

        self.addAsyncCleanup(stop_gateway)

        def request(path, method, payload, cookie, req_origin):
            with closing(HTTPConnection("127.0.0.1", port, timeout=12)) as http:
                body = None if payload is None else json.dumps(payload)
                hdr = {"Cookie": cookie}
                if method == "POST":
                    hdr.update(
                        {
                            "Origin": req_origin or origin,
                            "Content-Type": "application/json",
                        }
                    )
                http.request(method, path, body, hdr)
                with http.getresponse() as res:
                    return res.status, dict(res.getheaders()), res.read()

        async def req(path, method="GET", payload=None, cookie="", req_origin=None):
            return await asyncio.to_thread(
                request, path, method, payload, cookie, req_origin
            )

        for _ in range(60):
            try:
                await req("/healthz")
                break
            except OSError:
                await asyncio.sleep(0.1)
        with self.assertRaises(InvalidStatus):
            async with connect(
                uri, additional_headers={"Authorization": "Bearer wrong"}, proxy=None
            ):
                pass
        self.assertEqual((await req("/robots.txt"))[1]["X-Qunbit-Gateway"], "1")
        self.assertIn(b"Qunbit", (await req("/"))[2])
        status, headers, body = await req("/android/latest.json")
        self.assertEqual((status, headers["Cache-Control"], json.loads(body)), (200, "no-store", manifest))
        status, headers, _ = await req("/android/qunbit.apk")
        self.assertEqual((status, headers["Location"]), (307, "/android/qunbit-12.apk"))
        status, headers, body = await req("/android/qunbit-12.apk")
        self.assertEqual((status, headers["Content-Type"], body), (200, "application/vnd.android.package-archive", apk))
        self.assertIn("immutable", headers["Cache-Control"])
        status, headers, body = await req("/android/qunbit-12.apk", method="HEAD")
        self.assertEqual((status, int(headers["Content-Length"]), body), (200, len(apk), b""))
        for path in ("/android/qunbit-123.apk", "/android/../package.json", "/android/qunbit-12.apk?anything"):
            self.assertEqual((await req(path))[0], 404)
        self.assertEqual((await req("/android/latest.json", "POST", {}))[0], 404)
        initial = json.loads((await req("/api/config"))[2])
        self.assertEqual(initial["origin"], origin)
        self.assertFalse(
            initial["registration_available"] or initial["engine_connected"]
        )
        self.assertEqual((await req("/api/register", "POST", {}))[0], 403)
        self.assertEqual(
            (await req("/api/control", "POST", {"action": "halt"}))[0], 401
        )
        self.assertEqual((await req("/api/news/photo/" + PHOTO_ID))[0], 401)
        self.assertEqual((await req("/api/community/ranking"))[0], 401)
        search_path="/api/markets?page=1&q=657468&category=all&status=all"
        self.assertEqual((await req(search_path))[0],401)
        self.assertEqual((await req("/api/markets?category=bad&url=foreign"))[0],404)
        self.assertEqual(
            (await req("/api/login", "POST", {}, req_origin="https://invalid.example"))[
                0
            ],
            403,
        )
        self.assertEqual((await req("/api/state?url=https://invalid.example"))[0], 404)

        async def stop(task):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        cold = asyncio.create_task(req("/api/config"))
        await asyncio.sleep(.1)
        device = asyncio.create_task(connected_socket(uri, token, local_address))
        self.addAsyncCleanup(stop, device)
        self.assertTrue(json.loads((await cold)[2])["engine_connected"])
        self.assertEqual(
            (
                await req(
                    "/api/login",
                    "POST",
                    {"email": "test@example.com", "password": "invalid"},
                )
            )[0],
            401,
        )
        status, hdr, _ = await req(
            "/api/login", "POST", {"email": "test@example.com", "password": password}
        )
        self.assertEqual(status, 200)
        live = json.loads((await req("/api/config"))[2])
        self.assertTrue(live["owner_exists"] and live["engine_connected"])
        self.assertFalse(live["registration_available"] or live["google_available"])
        issued = hdr["Set-Cookie"]
        for attr in ("__Host-qunbit-session=", "HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(attr, issued)
        session = issued.split(";")[0]
        self.assertEqual((await req("/api/export/json","POST",{"kind":"learning"}))[0],401)
        code,_,meta=await req("/api/export/json","POST",{"kind":"learning"},session)
        self.assertEqual(code,200)
        manifest=json.loads(meta)
        code,_,piece=await req("/api/export/json","POST",{"id":manifest["id"],"offset":0},session)
        self.assertEqual(code,200)
        self.assertEqual(json.loads(base64.b64decode(json.loads(piece)["data"]))["mode"],"paper")
        for path in ("/api/committee/opportunities", "/api/learning/evidence"):
            self.assertEqual((await req(path))[0], 401)
            self.assertEqual((await req(path,cookie=session))[0], 200)
        self.assertEqual(json.loads((await req(search_path,cookie=session))[2])["matches"],0)
        self.assertEqual(json.loads((await req(search_path+"&view=products",cookie=session))[2])["view"],"products")
        self.assertEqual((await req(search_path+"&view=whatever",cookie=session))[0],404)
        self.assertEqual((await req("/api/community/feed", cookie=session))[0], 401)
        new_user = {
            "email": "player@example.org",
            "nickname": "player",
            "password": secrets.token_urlsafe(24),
        }
        self.assertEqual(
            (
                await req(
                    "/api/community/register",
                    "POST",
                    new_user,
                    req_origin="https://invalid.example",
                )
            )[0],
            403,
        )
        status, hdr, _ = await req("/api/community/register", "POST", new_user, session)
        self.assertEqual(status, 200)
        cookie = hdr["Set-Cookie"]
        for attr in ("__Host-qunbit-community=", "HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(attr, cookie)
        member = cookie.split(";")[0]
        self.assertEqual((await req("/api/state", cookie=member))[0], 401)
        self.assertEqual(
            (await req("/api/control", "POST", {"action": "halt"}, member))[0], 401
        )
        self.assertEqual(
            (await req("/api/community/me", cookie=session + "; " + member))[0], 200
        )
        status, _, data = await req(
            "/api/community/login",
            "POST",
            {"email": new_user["email"], "password": new_user["password"]},
        )
        self.assertEqual((status, json.loads(data)["nickname"]), (200, "player"))
        with io.BytesIO() as raw:
            Image.effect_noise((160, 160), 45).save(raw, "PNG")
            encoded = base64.b64encode(raw.getvalue()).decode()
        self.assertGreater(len(encoded), 16384)
        status, _, data = await req(
            "/api/community/post",
            "POST",
            {"text": "Foto", "image_base64": encoded},
            session + "; " + member,
        )
        self.assertEqual(status, 200)
        post_id = json.loads(data)["id"]
        self.assertEqual(
            (
                await req(
                    "/api/community/like",
                    "POST",
                    {"post_id": post_id, "liked": True},
                    member,
                )
            )[0],
            200,
        )
        row = json.loads((await req("/api/community/feed", cookie=member))[2])["items"][
            0
        ]
        self.assertEqual((row["likes"], row["liked"]), (1, True))
        self.assertEqual((await req(row["image_url"], cookie=session))[0], 401)
        status, hdr, data = await req(row["image_url"], cookie=member)
        self.assertEqual(
            (status, hdr["Content-Type"], hdr["Cache-Control"]),
            (200, "image/jpeg", "private, max-age=900"),
        )
        self.assertTrue(row["image_url"].endswith(hashlib.sha256(data).hexdigest()))
        self.assertEqual((await req("/api/community/ranking", cookie=member))[0], 200)
        self.assertEqual(
            (await req("/api/community/like", "POST", {"liked": "x" * 9000}, member))[
                0
            ],
            413,
        )
        self.assertEqual(
            (await req("/api/community/post", "POST", {"text": "x" * 370000}, member))[
                0
            ],
            413,
        )
        result = json.loads((await req("/api/stats", cookie=session))[2])["lifetime"]
        self.assertGreater(result["opportunity_count"], 0)
        self.assertEqual(engine.stats()["lifetime"], result)
        photo_path = "/api/news/photo/" + PHOTO_ID
        status, hdr, actual = await req(photo_path, cookie=session)
        self.assertEqual(
            (status, hdr["Content-Type"], hdr["Cache-Control"], actual),
            (200, "image/png", "private, max-age=900", image),
        )
        status, _, _ = await req("/api/control", "POST", {"action": "halt"}, session)
        self.assertEqual(status, 200)
        self.assertTrue(engine.state()["halted"])
        await stop(device)
        for _ in range(20):
            if not json.loads((await req("/api/config"))[2])["engine_connected"]:
                break
            await asyncio.sleep(0.05)
        self.assertFalse(json.loads((await req("/api/config"))[2])["engine_connected"])
        waiting = asyncio.create_task(req("/api/stats", cookie=session))
        await asyncio.sleep(0.1)
        # An authorized connector can replace the apparently OPEN socket left
        # by a sleeping PC. An in-flight request on that socket is never resent.
        old = await connect(uri, additional_headers={"Authorization": "Bearer " + token}, proxy=None)
        previous = json.loads(await asyncio.wait_for(old.recv(), 3))
        self.assertEqual(previous["path"], "/api/stats")
        next_device = asyncio.create_task(connected_socket(uri, token, local_address))
        self.addAsyncCleanup(stop, next_device)
        self.assertEqual((await waiting)[0], 503)
        await asyncio.wait_for(old.wait_closed(), 3)
        self.assertEqual(json.loads((await req("/api/stats",cookie=session))[2])["lifetime"], result)
        self.assertEqual((await req("/api/community/me", cookie=member))[0], 200)
        status, hdr, _ = await req(
            "/api/community/logout", "POST", {}, session + "; " + member
        )
        self.assertEqual(status, 200)
        self.assertIn("__Host-qunbit-community=;", hdr["Set-Cookie"])
        self.assertEqual((await req("/api/community/me", cookie=member))[0], 401)
        self.assertEqual((await req("/api/stats", cookie=session))[0], 200)
        self.assertEqual((await req("/api/logout", "POST", {}, session))[0], 200)
        self.assertEqual((await req("/api/stats", cookie=session))[0], 401)
        await stop(next_device)
        # A healthy gateway and authenticated WebSocket alone cannot confirm
        # that the HP's HTTP authority is reachable.
        with socket.socket() as not_listening:
            not_listening.bind(("127.0.0.1", 0))
            offline = asyncio.create_task(connected_socket(uri, token, not_listening.getsockname()))
            try:
                status, _, serialized = await req("/api/config")
                self.assertEqual(status, 200)
                self.assertIs(json.loads(serialized)["engine_connected"], False)
                self.assertEqual((await req("/healthz"))[0], 200)
            finally:
                await stop(offline)
        for path in (
            "/api/register",
            "/api/state?other=1",
            "https://invalid.example/",
            "/api/news/photo/../state",
        ):
            self.assertEqual(
                dispatch(
                    {
                        "id": "fixture",
                        "method": "POST",
                        "path": path,
                        "payload": {},
                        "session": "",
                    },
                    local_address,
                )["status"],
                404,
            )


if __name__ == "__main__":
    unittest.main()
