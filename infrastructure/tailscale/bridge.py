"""Local-only transport reusing the original gateway and connector validation."""
import argparse, asyncio, json, os, re, secrets, shutil, subprocess
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID
MAX_POST=360*1024+1024
MAX_PENDING=16
def valid_origin(value):
    url=urlsplit(value)
    if (url.scheme!="https" or url.username or url.password or url.port is not None
        or url.path or url.query or url.fragment
        or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.ts\.net",url.hostname or "")
        or value!="https://"+(url.hostname or "")):
        raise ValueError("Exact HTTPS MagicDNS node origin required")
    return value
def valid_message(message):
    if not isinstance(message,dict) or type(message.get("id")) is not str:return False
    try:return str(UUID(message["id"]))==message["id"]
    except (ValueError,AttributeError):return False
async def connected(origin,token,port,dispatcher,failure):
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed
    hostname=urlsplit(valid_origin(origin)).hostname
    async with connect(f"ws://{hostname}/connector",host="127.0.0.1",port=port,
                       additional_headers={"Authorization":"Bearer "+token},proxy=None,
                       compression=None,open_timeout=8,close_timeout=2,ping_interval=20,
                       ping_timeout=10,max_size=MAX_POST,max_queue=8) as ws:
        pending=set()
        async def answer(message):
            try:reply=await asyncio.to_thread(dispatcher,message)
            except Exception:reply=failure(message["id"],502,"Local engine request failed")
            try:await ws.send(json.dumps(reply,separators=(",",":"),allow_nan=False))
            except (ConnectionClosed,OSError):pass
        try:
            async for raw in ws:
                try:message=json.loads(raw) if isinstance(raw,str) else None
                except (ValueError,TypeError):message=None
                if not valid_message(message):
                    await ws.close(1008,"Invalid request")
                    break
                if len(pending)>=MAX_PENDING:
                    await ws.send(json.dumps(failure(message["id"],429,"Local engine busy")))
                    continue
                task=asyncio.create_task(answer(message))
                pending.add(task);task.add_done_callback(pending.discard)
        finally:
            if pending:await asyncio.gather(*pending,return_exceptions=True)
async def supervise(child,origin,token,port,dispatcher,failure):
    from websockets.exceptions import InvalidStatus,WebSocketException
    delay=1
    while child.poll() is None:
        try:
            await connected(origin,token,port,dispatcher,failure)
            delay=1
        except InvalidStatus as exc:
            if exc.response.status_code==403:
                raise RuntimeError("Local gateway refused authentication") from None
        except (OSError,TimeoutError,WebSocketException):pass
        if child.poll() is None:
            await asyncio.sleep(delay);delay=min(delay*2,15)
    raise RuntimeError("Local gateway exited")
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin",required=True)
    parser.add_argument("--android-directory",required=True,type=Path)
    parser.add_argument("--profile",required=True,type=Path)
    parser.add_argument("--port",type=int,default=8766)
    args=parser.parse_args()
    origin=valid_origin(args.origin)
    if not 1024<=args.port<=65535 or args.port==8765:raise ValueError("Invalid port")
    android=args.android_directory.resolve(strict=True)
    if not android.is_dir():raise ValueError("APK directory must exist")
    node=shutil.which("node")
    if not node:raise RuntimeError("Node required")
    from backend.authority import exclusive
    from infrastructure.render.connector import dispatch,failure
    token=secrets.token_urlsafe(32)
    env=dict(os.environ)
    for k in ("QUNBIT_MAINT_TOKEN","QUNBIT_OPERATION_TICKET","QUNBIT_OPERATION_ID","QUNBIT_CONNECTOR_TOKEN"):
        env.pop(k,None)
    env.update(QUNBIT_TAILNET_ORIGIN=origin,QUNBIT_TAILNET_GATEWAY_PORT=str(args.port),
               QUNBIT_TAILNET_ANDROID_DIRECTORY=str(android),QUNBIT_TAILNET_LOCAL_TOKEN=token)
    with exclusive(args.profile.resolve()):
        child=subprocess.Popen([node,str(Path(__file__).with_name("gateway.mjs").resolve(strict=True))],env=env)
        try:asyncio.run(supervise(child,origin,token,args.port,dispatch,failure))
        finally:
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=8)
                except subprocess.TimeoutExpired:child.kill();child.wait()
if __name__=="__main__":main()
