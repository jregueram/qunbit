"""Render deployed private control panel with read-only cluster data. Never authenticate a browser."""
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
sys.path.append(str(ROOT/".tools"/"browser-test"/"Lib"/"site-packages"))
from playwright.sync_api import sync_playwright
from backend.cluster_compute import status


def run():
    snap=status(ROOT/"data"/"qunbit-v02")
    base="http://127.0.0.1:8765"
    errors=[]
    def network(route):
        u=urlsplit(route.request.url)
        if route.request.method!="GET" or u.netloc!="127.0.0.1:8765":
            route.abort()
        elif u.path=="/api/cluster/status":
            route.fulfill(json=snap)
        elif u.path in ("/compute-center.html","/compute-center.js","/style.css","/community.css","/qunbit-logo-inverse.svg"):
            route.continue_()
        else:route.abort()
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True)
        try:
            for w,h in ((1440,900),(390,844)):
                page=browser.new_page(viewport={"width":w,"height":h})
                page.route("**/*",network)
                page.on("pageerror",lambda e:errors.append(str(e)))
                page.goto(base+"/compute-center.html",wait_until="networkidle",timeout=12000)
                assert not errors,errors
                assert page.locator("#learning article").count()==6
                assert page.locator("#nodes article").count()==len(snap["nodes"])
                assert "aceptados" in page.locator("#nodes").inner_text()
                assert "BTC/USD" in page.locator("#learning").inner_text()
                assert "undefined" not in page.locator("main").inner_text()
                width=page.evaluate("document.documentElement.scrollWidth")
                print(w,h,width,page.locator("#learning").count())
                assert width<=w+1
                page.close()
        finally:browser.close()


if __name__=="__main__":run()
