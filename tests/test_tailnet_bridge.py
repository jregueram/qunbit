"""Verify the private transport without accessing the real ledger or account data."""
import asyncio, json, os, shutil, socket, subprocess, tempfile, time, unittest
from pathlib import Path
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from threading import Thread
from uuid import uuid4
from functools import partial
from websockets.asyncio.server import serve
from infrastructure.tailscale import bridge
from infrastructure.render.connector import dispatch,failure

ORIGIN="https://test-host.example-tailnet.ts.net"
HOST="test-host.example-tailnet.ts.net"
TOKEN="x"*43

class Validation(unittest.TestCase):
    def test_exact_origin(self):
        self.assertEqual(bridge.valid_origin(ORIGIN),ORIGIN)
        for value in ("http://test.ts.net","https://test.ts.net.evil.example",
                      "https://test.ts.net/path","https://a@b.ts.net",
                      "https://test.ts.net:443","https://test.ts.net?x=1",
                      "https://test.ts.net#x","https://TEST.ts.net"):
            with self.subTest(value=value),self.assertRaises(ValueError):
                bridge.valid_origin(value)
    def test_message_id(self):
        self.assertTrue(bridge.valid_message({"id":str(uuid4())}))
        for value in (None,[],{},{"id":1},{"id":"a"*36}):
            self.assertFalse(bridge.valid_message(value))

class Wire(unittest.IsolatedAsyncioTestCase):
    async def test_exact_host_auth_and_single_dispatch(self):
        calls=[]; ident=str(uuid4()); result=asyncio.get_running_loop().create_future()
        def fake(message):
            calls.append(message)
            return {"id":message["id"],"status":200,"type":"application/json","body":"e30="}
        async def handler(ws):
            try:
                self.assertEqual(ws.request.path,"/connector")
                self.assertEqual(ws.request.headers["Host"],HOST)
                self.assertEqual(ws.request.headers["Authorization"],"Bearer "+TOKEN)
                self.assertNotIn("Origin",ws.request.headers)
                self.assertEqual(ws.remote_address[0],"127.0.0.1")
                await ws.send(json.dumps({"id":ident,"method":"GET","path":"/api/config"}))
                reply=json.loads(await ws.recv())
                self.assertEqual(reply["id"],ident)
                self.assertEqual(reply["status"],200)
                await ws.close()
                result.set_result(True)
            except Exception as exc:
                if not result.done():result.set_exception(exc)
                raise
        async with serve(handler,"127.0.0.1",0) as listener:
            port=listener.sockets[0].getsockname()[1]
            await asyncio.wait_for(bridge.connected(ORIGIN,TOKEN,port,fake,failure),10)
            self.assertTrue(await result)
        self.assertEqual(len(calls),1)
    async def test_invalid_message_not_dispatched(self):
        calls=[]; result=asyncio.get_running_loop().create_future()
        async def handler(ws):
            await ws.send("{invalid")
            await ws.wait_closed()
            result.set_result(ws.close_code)
        async with serve(handler,"127.0.0.1",0) as listener:
            await asyncio.wait_for(bridge.connected(ORIGIN,TOKEN,listener.sockets[0].getsockname()[1],calls.append,failure),10)
            self.assertEqual(await result,1008)
        self.assertFalse(calls)

class LocalGateway(unittest.IsolatedAsyncioTestCase):
    async def test_real_gateway_private_session_and_origin(self):
        node=shutil.which("node")
        if not node:self.fail("Node required for private gateway acceptance")
        calls=[]
        class Engine(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def reply(self,status,data,headers=()):
                body=json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(body)))
                for k,v in headers:self.send_header(k,v)
                self.end_headers();self.wfile.write(body)
            def do_GET(self):
                calls.append((self.command,self.path,self.headers.get("Cookie")))
                if self.path=="/api/config":
                    self.reply(200,{"version":"1.1.0-beta.1","mode":"paper","owner_exists":True,
                                    "release_version":"2.0.0-beta.33","ai_engine_version":"2026.12.7.4"})
                elif self.path=="/api/state" and self.headers.get("Cookie")=="qunbit-session="+TOKEN:
                    self.reply(200,{"fixture":True})
                else:self.reply(401,{"error":"unauthorized"})
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                calls.append((self.command,self.path,self.headers.get("Origin")))
                if self.path=="/api/login":
                    self.reply(200,{"fixture":True},[("Set-Cookie","qunbit-session="+TOKEN+"; Path=/; Max-Age=43200; HttpOnly; SameSite=Lax")])
                else:self.reply(401,{"error":"unauthorized"})
        engine=ThreadingHTTPServer(("127.0.0.1",0),Engine)
        thread=Thread(target=engine.serve_forever,daemon=True);thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        child=None; peer=None
        def request(method,path,headers=None,body=None):
            conn=HTTPConnection("127.0.0.1",port,timeout=10)
            try:
                conn.request(method,path,body,{"Host":HOST,**(headers or {})})
                res=conn.getresponse();data=res.read()
                return res.status,data,res.getheader("Set-Cookie")
            finally:conn.close()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                folder=Path(tmp)
                (folder/"latest.json").write_text(json.dumps({"versionCode":84,"versionName":"2.0.0-beta.33","sha256":"0"*64,"size":3}))
                (folder/"qunbit-84.apk").write_bytes(b"apk")
                env=dict(os.environ,QUNBIT_TAILNET_ORIGIN=ORIGIN,QUNBIT_TAILNET_GATEWAY_PORT=str(port),
                         QUNBIT_TAILNET_ANDROID_DIRECTORY=tmp,QUNBIT_TAILNET_LOCAL_TOKEN=TOKEN)
                child=subprocess.Popen([node,str(Path(__file__).parents[1]/"infrastructure/tailscale/gateway.mjs")],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                for _ in range(80):
                    try:
                        if (await asyncio.to_thread(request,"GET","/healthz"))[0]==200:break
                    except OSError:pass
                    if child.poll() is not None:self.fail("Gateway failed to start")
                    await asyncio.sleep(.1)
                else:self.fail("Gateway not listening")
                peer=asyncio.create_task(bridge.connected(ORIGIN,TOKEN,port,partial(dispatch,upstream=engine.server_address),failure))
                status,data,_=await asyncio.to_thread(request,"GET","/api/config")
                self.assertEqual(status,200)
                self.assertTrue(json.loads(data)["engine_connected"])
                self.assertEqual(json.loads(data)["origin"],ORIGIN)
                self.assertEqual((await asyncio.to_thread(request,"GET","/api/state"))[0],401)
                self.assertEqual((await asyncio.to_thread(request,"GET","/api/config",{"Host":"foreign.invalid"}))[0],403)
                self.assertEqual((await asyncio.to_thread(request,"POST","/api/login",{"Origin":"https://foreign.invalid","Content-Type":"application/json"},"{}"))[0],403)
                status,_,cookie=await asyncio.to_thread(request,"POST","/api/login",{"Origin":ORIGIN,"Content-Type":"application/json"},json.dumps({"email":"fixture","password":"fixture"}))
                self.assertEqual(status,200)
                self.assertIn("__Host-qunbit-session="+TOKEN,cookie)
                for attribute in ("Secure","HttpOnly","SameSite=Lax","Path=/"):self.assertIn(attribute,cookie)
                status,data,_=await asyncio.to_thread(request,"GET","/api/state",{"Cookie":"__Host-qunbit-session="+TOKEN})
                self.assertEqual(status,200)
                self.assertTrue(json.loads(data)["fixture"])
                self.assertEqual((await asyncio.to_thread(request,"GET","/api/state",{"Cookie":"__Host-qunbit-community="+TOKEN}))[0],401)
                self.assertEqual((await asyncio.to_thread(request,"GET","/android/qunbit-84.apk"))[1],b"apk")
                self.assertEqual(len([c for c in calls if c[1]=="/api/login"]),1)
        finally:
            if child is not None and child.poll() is None:child.terminate();child.wait(timeout=10)
            if peer is not None:peer.cancel();await asyncio.gather(peer,return_exceptions=True)
            engine.shutdown();engine.server_close();thread.join(timeout=3)
