"""UI regression for model attribution, read-only skill lookups and measured compute."""
from collections import Counter
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

base = spec_from_file_location("browser_fixture", Path(__file__).with_name("test-team-chat-browser.py"))
fixture = module_from_spec(base)
base.loader.exec_module(fixture)
from playwright.sync_api import expect

NOW = 1796530200
SAMPLE = dict(left="mexc:INXUSDT", right="other:INXUSDT", quote="USDT", left_spread_bps=4.2,
              right_spread_bps=5.0, difference_bps=0.8, comparison="same_pair", receipt="f"*64)


def benchmark():
    return dict(state="running", measured_at=NOW, window_seconds=2, window_count=1234,
                per_second=617, rolling_60s=420, last_5m_count=1200, same_pair_count_5m=124,
                cross_asset_count_5m=1076, sources=["Mercado A", "Mercado B"], products=34,
                oldest_source_at=NOW-37, newest_source_at=NOW-8, sample=SAMPLE,
                target_per_second=2000, processed_seconds_5m=12)


def main():
    with TemporaryDirectory() as work, fixture.sync_playwright() as pw:
        registry = fixture.Registry(Path(work)/"agents.sqlite3", quantum_profile="local_research")
        try:
            books = fixture.Frames()
            engine = fixture.Engine(work, registry, feed=books, clock=lambda: books.now)
            engine.step()
            state, stats, agents = engine.state(), engine.stats(), registry.list()
        finally:
            registry.close()
        for a in agents:
            a["ai_advisory"] = dict(assigned_model="modelo-asignado", specialist="verification",
                     state="pending", receipt=None, latest_source_cycle="120")
        agents[0]["ai_advisory"]["receipt"] = dict(state="completed", cycle="119", check_version="specialist-evidence-v1",
                     grounding="supported", source_at="2026-12-06T02:14:00Z", requested_model="modelo-asignado",
                     actual_model="modelo-real", summary="Informe validado de la prueba.", finished=NOW-900)
        agents[1]["ai_advisory"]["receipt"] = dict(state="completed",actual_model="historico",summary="no mostrar",finished=NOW-800)
        agents[-1].pop("ai_advisory")
        outcome = {"mode": "running", "old": False, "review": False, "offer":"expired_without_result"}
        requests = Counter()
        with pw.chromium.launch(channel="msedge", headless=True) as browser:
            page = browser.new_page(viewport={"width": 1152, "height": 720}, service_workers="block")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def route(r):
                u = urlsplit(r.request.url)
                if u.netloc != "qunbit.test":
                    return r.abort()
                if not u.path.startswith("/api/"):
                    p = fixture.ROOT/"dashboard"/(u.path.strip("/") or "index.html")
                    return r.fulfill(path=p) if p.is_file() else r.abort()
                data = {"config": {"engine_connected": True, "mode": "paper"},
                        "me": {"email": "agente@example.test"}, "state": state, "stats": stats,
                        "agents": agents, "watch": [], "personal-finance": {"accounts": [], "movements": [],
                        "plans": [], "currencies": {"CHF": 2}}, "markets": {"items": [], "total": 0}}.get(u.path[5:], {})
                if u.path == "/api/qwen":
                    body = r.request.post_data_json or {}
                    action = body.get("action")
                    requests[action] += 1
                    if action in ("role_skills","installed_skills"):
                        data = {"state":"ready","checked_at":NOW,"skills":[{"name":"auditor",
                            "state":"integrated","reason":"Analiza la evidencia del rol."},
                            {"name":"lectura","state":"missing","reason":"Falta el proveedor.",
                             "missing":["paquete-ejemplo"]}]}
                        if action == "installed_skills":
                            data["counts"] = {"integrated":1,"on_demand":0,"inventory_only":0,"ineligible":1}
                        if body.get("role") == 13:
                            data["skills"].append({"name":"diagnose-gateway","state":"on_demand",
                                 "native_roles":[13],"reason":"Solicitud expresa."})
                    elif action in ("role_skill_receipt","run_role_skill"):
                        assert body.get("role") == 13 and body.get("skill") == "diagnose-gateway"
                        if not requests["run_role_skill"]:
                            data = {"state":"never","receipt":None}
                        else:
                            done = action == "role_skill_receipt"
                            data = {"state":"completed" if done else "running", "receipt":{
                                "id":"recibo-verificado","role":13,"skill":"diagnose-gateway", "started":NOW,
                                "native_command":"openclaw config validate --json",
                                "finished":NOW+1 if done else None, "result":{"valid":True} if done else None}}
                    elif action == "activity":
                        if "before" in body:
                            data = {"items":[{"id":"opinions-402","at":NOW-9,"kind":"opinions",
                                "title":"Segunda opinión de Qwen","detail":"El modelo no pudo responder. Esta comparación sirve para evaluar el modelo."}],"next":None}
                        else:
                            item = {"id":"opinions-500","at":NOW,"kind":"opinions","title":"Revisión previa del HP","detail":"Revisión registrada."}
                            if outcome["review"]:
                                item["routing_evidence"]={"policy":"hp-specialists-on-demand-v1","state":"ready","observed":2,"requested_roles":[13,24],
                                    "roles_verified":1,"queued_roles":[],"digest":"be"*32,"participants":[
                                      {"model":"modelo-X","kind":"reasoning","origin":"historical","roles":[13]},
                                      {"model":"índice-Y","kind":"embedding","origin":"retrieval","roles":[13]}]}
                            data={"items":[item],"next":[NOW,"opinions",500]}
                    elif action == "compute_share":
                        if outcome["mode"] == "failed":
                            return r.fulfill(status=503, json={"error":"Sin conexión de prueba"})
                        metric = dict(benchmark(),state=outcome["mode"])
                        data = {"as_of":NOW+(120 if outcome["old"] else 0), "devices":[{"name":"HP · servidor",
                            "pct":None,"last_at":NOW-900,"last_seq":400,"last_ms":1234,"last_pct":100}]}
                        if outcome["mode"] != "legacy":
                            data["market_comparisons"] = metric
                            data.update(window_s=300)
                            data["devices"].append({"name":"Xiaomi de prueba","online":True,"ms":0,"pct":0,
                                "paper":{"window_count":0,"last":{"seq":15,"duration_ms":1200,"finished":NOW-601},
                                        "last_offer":{"seq":17,"issued":NOW-130,"expires":NOW-80,"state":outcome["offer"],
                                                      "observation": {"status":outcome["offer"],"received":NOW-70,"duration_ms":11544}
                                                       if outcome["offer"] in ("abstained","late","error") else None}},
                                "general":{"window_count":1,"last":{"id":"g1","instrument":"BTC/CHF","source":"Kraken","finished":NOW-120}}})
                            data["devices"].append({"name":"Móvil de prueba","online":False,"ms":0,"pct":None,
                                "paper":{"window_count":0,"last":None},"general":{"window_count":0,"last":None}})
                    else:
                        data = {"items":[],"devices":[],"chat":[],"busy":False,"rules":[],"audit":{},
                                "jobs":[],"proposals":[],"decisions":[],"recent":[]}
                return r.fulfill(json=data)

            page.route("**/*", route)
            page.goto("https://qunbit.test/#agentes")
            rows = page.locator(".analyst-list > .agent-row[data-id]")
            expect(rows).to_have_count(40, timeout=15000)
            assert requests["role_skills"] == requests["installed_skills"] == 0
            page.get_by_role("searchbox", name="Buscar agente").fill("modelo-real")
            expect(rows).to_have_count(1)
            rows.first.locator("summary").first.click()
            panel = rows.first.locator(".agent-advisory")
            for value in ["modelo-real","modelo-asignado","119","120","Informe validado"]:
                expect(panel).to_contain_text(value)
            row_skills = rows.first.locator(".agent-skills")
            row_skills.locator("summary").click()
            expect(row_skills).to_contain_text("paquete-ejemplo")
            page.evaluate("dispatchEvent(new Event('online'))")
            expect(rows.first.locator(".agent-skills[open]")).to_contain_text("paquete-ejemplo")
            assert requests["role_skills"] == 1
            inventory = page.locator('[data-agent-skills="all"]')
            inventory.locator("summary").click()
            expect(inventory).to_contain_text("Integrada en el rol")
            assert requests["installed_skills"] == 1
            page.get_by_role("searchbox", name="Buscar agente").fill("")
            expect(rows).to_have_count(40)
            rows.nth(1).locator("summary").first.click()
            expect(rows.nth(1).locator(".agent-advisory")).to_contain_text("Todavía no consta")
            expect(rows.nth(1).locator(".agent-advisory")).to_contain_text("histórica")
            expect(rows.nth(1).locator(".agent-advisory")).not_to_contain_text("no mostrar")
            native = rows.nth(12)
            native.locator("summary").first.click()
            native.locator(".agent-skills > summary").click()
            expect(native.locator(".agent-native-check")).to_contain_text("Sin comprobaciones anteriores")
            assert requests["run_role_skill"] == 0
            native.get_by_role("button", name="Ejecutar comprobación").click()
            expect(native.locator(".agent-native-check")).to_contain_text("recibo-verificado")
            expect(native.locator(".agent-native-check")).to_contain_text("Configuración válida",timeout=12000)
            assert requests["run_role_skill"] == 1
            rows.last.locator("summary").first.click()
            expect(rows.last.locator(".agent-advisory")).to_contain_text("todavía no ha enviado")
            for width in [390, 800, 1152]:
                page.set_viewport_size({"width":width, "height":720})
                assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 1, ("agentes",width)
            page.evaluate("location.hash = '#resumen'")
            activity=page.locator("#qwen-widget .qwen-feed")
            expect(activity.locator("ol")).to_contain_text("Revisión previa del HP")
            activity.get_by_role("button",name="Ver actividad anterior").click()
            expect(activity.locator("ol")).to_contain_text("Revisión registrada en el HP")
            expect(activity.locator("ol")).not_to_contain_text("Segunda opinión de Qwen")
            outcome["review"]=True
            page.evaluate("dispatchEvent(new Event('online'))")
            details=activity.locator("ol .proposal-participants")
            expect(details).to_have_count(1)
            details.locator("summary").click()
            expect(details).to_contain_text("Contexto de un ciclo anterior")
            expect(details.locator("li")).to_have_count(2)
            expect(details).to_contain_text("Memoria")
            expect(activity.locator("[role=status]")).to_contain_text("Actividad actualizada")
            section = page.locator(".market-compute")
            expect(section).to_contain_text("En marcha")
            expect(section.locator("dd").first).to_have_text("617 /s")
            expect(section).to_contain_text("Activos distintos")
            expect(section).to_contain_text("hace 8 s")
            section.locator("summary").click()
            expect(section).to_contain_text("f"*64)
            expect(page.locator(".compute-share")).to_contain_text("Ronda 400")
            tablet=page.locator(".compute-share li").filter(has_text="Xiaomi de prueba")
            expect(tablet).to_contain_text("Conectado")
            paper=tablet.locator(".device-metrics > div").filter(has_text="Revisiones paper")
            general=tablet.locator(".device-metrics > div").filter(has_text="Cálculos generales")
            expect(paper.locator("dd")).to_have_text("0 en 5 min")
            expect(paper).to_contain_text("Ronda 15")
            expect(paper).to_contain_text("hace 10 min")
            expect(general.locator("dd")).to_have_text("1 en 5 min")
            expect(general).to_contain_text("BTC/CHF · Kraken · hace 2 min")
            expect(tablet.locator("progress")).to_have_count(0)
            expect(tablet).to_contain_text("Revisión 17 vencida sin resultado recibido")
            for status,label in (("abstained","con abstención comunicada"),("late","con respuesta fuera de plazo"),("error","con respuesta inválida o error local")):
                outcome["offer"]=status
                expect(tablet).to_contain_text("Revisión 17 "+label,timeout=12000)
                expect(tablet).to_contain_text("11,54 s de inferencia")
                expect(paper.locator("dd")).to_have_text("0 en 5 min")
                expect(tablet.locator("progress")).to_have_count(0)
            phone=page.locator(".compute-share li").filter(has_text="Móvil de prueba")
            expect(phone).to_contain_text("Sin conexión reciente")
            expect(phone.locator("dd").first).to_have_text("0 en 5 min")
            for width in [390,800,1152]:
                page.set_viewport_size({"width":width,"height":720})
                assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 1, ("cómputo",width)
                assert tablet.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
            
            for mode, old, expected in [("running",True,"Última medición guardada"),
                                        ("no_fresh_data",False,"Esperando cotizaciones recientes"),
                                        ("failed",False,"Sin conexión con el medidor"),
                                        ("legacy",False,"Medidor sin datos")]:
                outcome.update(mode=mode, old=old)
                expect(section.locator(".market-compute-status")).to_contain_text(expected, timeout=15000)
                if mode == "failed":
                    expect(tablet).to_contain_text("Conexión sin confirmar")
                    expect(general.locator("dd")).to_have_text("1 en 5 min")
                    expect(page.locator(".compute-share")).to_contain_text("última lectura")
                if mode in ("failed","legacy"):
                    expect(section.locator("dd")).to_have_count(0)
            page.evaluate("location.hash='#inicio'")
            outcome.update(mode="running",old=False)
            expect(page.locator(".market-compute")).to_contain_text("Comparaciones por segundo", timeout=15000)
            assert not errors, errors
            print("PASS: 40 roles, fuente y ciclo reales, modelo de reserva, skills bajo demanda con comprobación y recibo, sesión antigua, tres anchuras, dos vistas y cuatro estados del medidor.", flush=True)


if __name__ == "__main__":
    main()
