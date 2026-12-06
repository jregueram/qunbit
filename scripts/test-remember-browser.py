"""Exercise the actual Qunbit relay and three cold starts of isolated Edge profiles."""

import asyncio
import os
import secrets
import socket
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

from playwright.async_api import async_playwright, expect
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from infrastructure.render.connector import connected_socket
from paper_trading.v2_engine import Engine


class Quiet(WSGIRequestHandler):
    def log(self,*args):
        pass


async def check_profiles(root, origin, password):
    async with async_playwright() as pw:
        for remember in (False, True):
            profile=root/("recordada" if remember else "temporal")
            async def start():
                return await pw.chromium.launch_persistent_context(str(profile),channel="msedge",headless=True,locale="es-ES")
            context=await start()
            try:
                page=await context.new_page()
                await page.add_init_script("""window.QunbitBiometric={
                    status:()=>"available",
                    enable:()=>{window.enrollmentRequested=true;},
                    forget:()=>{}
                }""")
                await page.goto(origin)
                await page.locator("#email").fill("owner@example.test")
                await page.locator("#password").fill(password)
                await expect(page.locator("#remember-login")).not_to_be_checked()
                if remember:
                    await page.locator("#remember-login").check()
                await page.locator("#bio-enroll").check()
                await page.locator("#auth-submit").click()
                await expect(page.locator("#access-msg")).to_contain_text("diálogo de Android")
                assert await page.evaluate("window.enrollmentRequested")
                await expect(page.locator("#terminal")).to_be_hidden()
                await page.evaluate("""status=>window.dispatchEvent(new CustomEvent("qunbit-biometric",
                    {detail:{status}}))""","enabled" if remember else "cancelled")
                await expect(page.locator("#terminal")).to_be_visible(timeout=20000)
                await page.goto(origin+"/community.html")
                if not remember:
                    await page.locator("#mode-register").click()
                    await page.locator("#member-nick").fill("member")
                await page.locator("#member-email").fill("member@example.test")
                await page.locator("#member-pass").fill(password)
                await expect(page.locator("#member-remember")).not_to_be_checked()
                if remember:
                    await page.locator("#member-remember").check()
                await page.locator("#enter").click()
                await expect(page.locator("#space")).to_be_visible(timeout=20000)
            finally:
                await context.close()
            context=await start()
            try:
                page=await context.new_page()
                await page.goto(origin)
                await expect(page.locator("#terminal" if remember else "#account-form")).to_be_visible(timeout=20000)
                await page.goto(origin+"/community.html")
                await expect(page.locator("#space" if remember else "#member-form")).to_be_visible(timeout=20000)
                if remember:
                    await page.locator("#leave").click()
                    await expect(page.locator("#member-form")).to_be_visible()
                    await page.goto(origin)
                    await expect(page.locator("#terminal")).to_be_visible()
                    await page.locator("#logout").click()
                    await expect(page.locator("#account-form")).to_be_visible()
            finally:
                await context.close()
            if remember:
                context=await start()
                try:
                    page=await context.new_page()
                    await page.goto(origin)
                    await expect(page.locator("#account-form")).to_be_visible()
                    await page.goto(origin+"/community.html")
                    await expect(page.locator("#member-form")).to_be_visible()
                finally:
                    await context.close()
            print("Verificado:", "30 días y cierre revocado" if remember else "sin recordar tras cierre del navegador")


async def main():
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        server=make_server("127.0.0.1",0,None,threaded=True,request_handler=Quiet)
        upstream=server.server_address[:2]
        settings=Settings("http://127.0.0.1:"+str(upstream[1]))
        password=secrets.token_urlsafe(27)
        accounts=Accounts(root/"identity.sqlite3",settings)
        _,token=accounts.email_register("owner@example.test",password)
        accounts.logout(token)
        roles=Registry(root/"agents.sqlite3")
        server.app=Application(settings,accounts,Engine(root,roles),roles)
        thread=threading.Thread(target=server.serve_forever)
        thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0));port=sock.getsockname()[1]
        origin=f"http://127.0.0.1:{port}"
        secret=secrets.token_urlsafe(32)
        code="""import {gateway} from './infrastructure/render/gateway/server.mjs';
        gateway(process.env.ORIGIN,process.env.TEST_TOKEN).listen(Number(process.env.PORT),'127.0.0.1');"""
        proc=await asyncio.create_subprocess_exec("node","--input-type=module","-e",code,cwd=ROOT,
                    env={**os.environ,"ORIGIN":origin,"PORT":str(port),"TEST_TOKEN":secret})
        async def connect():
            for _ in range(60):
                try:
                    return await connected_socket(f"ws://127.0.0.1:{port}/connector",secret,upstream)
                except OSError:
                    await asyncio.sleep(.2)
            raise RuntimeError("No arranca el gateway de prueba")
        connector=asyncio.create_task(connect())
        try:
            await check_profiles(root,origin,password)
        finally:
            connector.cancel()
            with suppress(asyncio.CancelledError):
                await connector
            proc.terminate()
            await proc.wait()
            server.shutdown()
            server.server_close()
            thread.join()


if __name__=="__main__":
    asyncio.run(main())
