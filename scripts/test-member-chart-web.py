"""Browser regression for the shared owner/member equity chart, isolated paper fixtures."""
import json
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler,make_server
from playwright.sync_api import expect,sync_playwright

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agents.registry import Registry
from backend.identity import Accounts,Settings
from backend.server import Application
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from paper_trading.v2_stream import WS_SOURCE

class Quiet(WSGIRequestHandler):
    def log_message(self,*_):pass

def run():
    with TemporaryDirectory() as temp, make_server("127.0.0.1",0,None,handler_class=Quiet) as server,sync_playwright() as pw:
        data=Path(temp);origin=f"http://127.0.0.1:{server.server_port}"
        settings=Settings(origin);accounts=Accounts(data/"identity.sqlite3",settings)
        roles=Registry(data/"agents.sqlite3");engine=Engine(data,roles)
        app=Application(settings,accounts,engine,roles)
        now=[1800000000.0]
        app.community.clock=lambda:now[0]
        server.set_app(app)
        Thread(target=server.serve_forever,daemon=True).start()
        browser=pw.chromium.launch(channel="msedge",headless=True)
        errors=[]
        try:
            for index,viewport in enumerate(({"width":390,"height":844},{"width":360,"height":800})):
                context=browser.new_context(viewport=viewport,device_scale_factor=2,has_touch=True,is_mobile=True,locale="es-ES")
                page=context.new_page()
                page.on("pageerror",lambda err:errors.append(str(err)))
                capital=(index+1)*10000
                creds=dict(email=f"member-{index}@example.invalid",password=secrets.token_urlsafe(24))
                r=page.request.post(origin+"/api/community/register",data=creds,headers={"Origin":origin})
                assert r.ok,r.status
                r=page.request.post(origin+"/api/community/capital",data={"capital_cents":capital},headers={"Origin":origin})
                assert r.ok,r.status
                page.goto(origin+"/mi-cuenta.html#cartera")
                card=page.locator("#content .capital-sheet")
                expect(card).to_be_visible(timeout=15000)
                expect(card.locator(".capital-title")).to_have_text("Patrimonio")
                canvas=card.locator("canvas")
                expect(canvas).to_be_visible()
                assert canvas.evaluate("(c)=>c.width>0 && c.height>0")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                expect(card.locator(".capital-plot-key")).to_contain_text("1 lecturas")
                now[0]+=31
                book=Book(Decimal("10"),Decimal("10"),Decimal("1000"),Decimal("1000"),now[0],now[0],now[0])
                with closing(sqlite3.connect(engine.db)) as db,db:
                    db.execute("INSERT INTO cycles(at,source,books,equity,decisions,duration_ms) VALUES(?,?,?,1000000,'{}',1)",(now[0],WS_SOURCE,json.dumps({"BTC":book.record()})))
                r=page.request.post(origin+"/api/community/allocation",data={"asset":"BTC","percent":100,"request_id":"00000000-0000-4000-8000-00000000000"+str(index)},headers={"Origin":origin})
                assert r.ok,r.status
                page.reload()
                expect(card.locator(".capital-plot-key")).to_contain_text("2 lecturas",timeout=15000)
                expect(card.locator(".capital-net")).to_contain_text("Resultado neto")
                assert page.request.get(origin+"/api/state").status==401
                page.get_by_role("button",name="Salir",exact=True).click()
                expect(page.locator("#gate")).to_be_visible()
                expect(card).to_have_count(0)
                context.close()
            assert not errors,errors
            print("MEMBER_CHART_WEB_OK: two isolated mobile viewports, real points, canvas and logout")
        finally:
            browser.close()
            server.shutdown()

if __name__=="__main__":run()
