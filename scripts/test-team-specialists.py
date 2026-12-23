"""Exercise the two owner views offline, with no login, no requests and no wallet writes."""
from pathlib import Path
import sys
import time
import sqlite3
from contextlib import closing

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.append(str(ROOT/".tools/browser-test/Lib/site-packages"))
from playwright.sync_api import sync_playwright
from backend import compute_team, qwen_peer
from agents.registry import Registry


def run():
    root=ROOT/"data/qunbit-v02"
    with closing(sqlite3.connect((root/"qwen-devices.sqlite3").as_uri()+"?mode=ro",uri=True)) as db:
        owner=db.execute("SELECT owner FROM devices ORDER BY last_seen DESC LIMIT 1").fetchone()[0]
    now=time.time()
    data=compute_team.snapshot(root,owner,qwen_peer.compute_share(root,owner,now),now)
    reg=object.__new__(Registry)
    reg.path=root/"agents.sqlite3"
    agents=reg.list()
    assert len(agents)==40 and not data["omitted_devices"]
    assert data["totals_5m"]["tasks"]==sum(r["window_5m"]["tasks"] for r in data["devices"])+data["unattributed_5m"]["tasks"]
    assert sum(data["kinds_5m"].values())==data["totals_5m"]["tasks"]
    js=(ROOT/"dashboard/app.js").read_text(encoding="utf-8")
    widget=js[js.index("  function teamCapacitySection"):js.index("  function computeShareWidget")]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel="msedge",headless=True)
        try:
            for width in (390,800,1440):
                errors=[]
                page=browser.new_page(viewport=dict(width=width,height=960))
                page.route("**/*",lambda req:req.abort())
                page.on("pageerror",lambda e:errors.append(str(e)))
                page.set_content('<html lang="es" data-theme="dark"><main></main></html>')
                for f in ["style.css","personal.css"]:page.add_style_tag(path=ROOT/"dashboard"/f)
                page.add_script_tag(path=ROOT/"dashboard/views.js")
                page.add_script_tag(content="const node=UI.node;"+widget)
                page.evaluate("""([data,agents])=>{
                    const w=teamCapacitySection();
                    document.querySelector('main').append(w.section);
                    w.section.style.maxWidth="360px";
                    w.draw(data);
                    const a=UI.agentsView({agents,opened:new Set(),onFilter(){},state:{},
                      committeePanel: document.createElement('div')});
                    document.querySelector('main').append(a);
                    a.querySelectorAll('details').forEach(x=>x.open=true)
                }""",[data,agents])
                assert page.locator(".agent-row").count()==40
                assert page.locator(".team-device-row").count()==len(data["devices"])
                body=page.locator(".team-capacity").inner_text()
                assert "Tareas por minuto" in body and "undefined" not in body and "NaN" not in body
                assert page.locator(".team-capacity").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
                assert not errors,errors
                print(width,len(agents),data["registered_devices"],data["totals_5m"]["tasks"],
                      sum(a["specialist"] is not None for a in agents))
                page.close()
        finally:
            browser.close()


if __name__=="__main__":
    run()

