"""E2E Qunbit: WSGI, SQLite, libros controlados, Google simulado y dos clientes Edge."""

import argparse
import json
import re
import secrets
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import parse_qs, urlsplit, urlencode
from wsgiref.simple_server import make_server, WSGIRequestHandler
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.identity import Accounts, Settings
from backend.server import Application
from paper_trading.v2_engine import Engine
from agents.registry import Registry
from agents import editorial
from agents.sources import fetch, headlines, RSS
from decimal import Decimal
from datetime import datetime, timezone
from paper_trading.v2_market import Book, PAIRS


class Books:
    source = "Libros sintéticos de prueba del terminal"

    def __init__(self):
        self.t = time.time()

    def mids(self):
        return dict(
            BTC=Decimal(60000),
            ETH=Decimal(2000),
            EUR=Decimal(".95"),
            USD=Decimal(".85"),
        )

    def warmup(self):
        return {
            k: [
                (
                    int(self.t // 300) * 300 - 300 * (7 - i),
                    str(v * Decimal(90 + i) / 100),
                )
                for i in range(8)
            ]
            for k, v in self.mids().items()
        }

    def snapshot(self):
        return {
            a: Book(
                v * Decimal(".9999"),
                v * Decimal("1.0001"),
                Decimal(1000),
                Decimal(1000),
                self.t,
                self.t,
            )
            for a, v in self.mids().items()
        }


class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class FixtureSources:
    """Alimenta el parser de noticias con un registro controlado sin acceso externo."""

    def __init__(self, now):
        when = datetime.fromtimestamp(now - 120, timezone.utc).isoformat()
        self.records = {
            "news": {
                "timestamp": now - 30,
                "data": [
                    {
                        "title": "El BCE analiza la inflación",
                        "url": "https://www.ecb.europa.eu/press/",
                        "published": when,
                    }
                ],
            },
            "editorial": {
                "timestamp": now - 30,
                "data": [
                    {
                        "title": f"Mercados financieros de prueba {index}",
                        "url": f"https://www.bbc.com/news/articles/fixture-{index}",
                        "summary": "Resumen controlado del artículo.",
                        "published_at": when,
                        "thumbnail": f"https://ichef.bbci.co.uk/news/fixture-{index}.jpg",
                    }
                    for index in (1, 2)
                ],
            },
        }

    def schedule(self):
        pass


def public_widget_preview(browser, session, origin, output, directory):
    """Vista de una cartera temporal con cotizaciones públicas. No lee la cartera del propietario."""
    directory.mkdir()
    registry = Registry(directory / "agents.sqlite3", quantum_profile="local_research")
    engine = Engine(directory, registry)
    registry.enable_public_sources()
    try:
        engine.start()
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            time.sleep(1)
            if engine.state()["cycle"] >= 80:
                break
    finally:
        engine.close()
        registry.close()
    state, stats = engine.state(), engine.stats()
    assert "Kraken" in state["source"] and len(stats["equity"]) >= 2
    assert stats["throughput"]["opportunity_count"] > 0
    frozen = {"state": state, "stats": stats, "agents": registry.list()}
    # Dos navegadores muestran exactamente la misma observación después de detener el ensayo.
    with browser.new_context(
        storage_state=session.storage_state(), locale="es-CH"
    ) as preview:

        def replay_snapshot(route):
            route.fulfill(
                json=frozen[urlsplit(route.request.url).path.rsplit("/", 1)[-1]]
            )

        for key in frozen:
            preview.route("**/api/" + key, replay_snapshot)
        page = preview.new_page()
        for width, name in [(1440, "pc"), (1024, "tablet")]:
            page.set_viewport_size({"width": width, "height": 920})
            page.goto(origin + "/#resumen")
            expect(page.locator(".capital-sheet canvas")).to_be_visible(timeout=12000)
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            for selector, widget in [
                (".capital-sheet", "patrimonio"),
                (".scan-card", "actividad"),
            ]:
                page.locator(selector).screenshot(
                    path=str(output / f"qunbit-{widget}-kraken-{name}.png")
                )


def run(public_news=False, public_widgets=False):
    output = ROOT / ".tools/design-preview"
    output.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory(dir=ROOT / ".tools") as tmp,
        make_server("127.0.0.1", 0, None, handler_class=Quiet) as server,
        sync_playwright() as pw,
    ):
        root = Path(tmp)
        origin = "http://127.0.0.1:" + str(server.server_port)
        email = "qunbit-testing@gmail.com"
        pwd = secrets.token_urlsafe(27)
        cfg = Settings(origin, "test-client", "fixture", email)
        claims = {
            "aud": cfg.client_id,
            "email": email,
            "sub": "offline-test",
            "iss": "https://accounts.google.com",
            "email_verified": True,
        }
        accounts = Accounts(root / "accounts.sqlite3", cfg, exchange=lambda *_: claims)
        roles = Registry(root / "agents.sqlite3")
        feed = Books()
        roles.source_cache = FixtureSources(feed.t)
        # Los textos de este boletín controlado ya están escritos en castellano.
        for sample in roles.source_cache.records.values():
            for article in sample["data"]:
                for key in ("title", "summary"):
                    if key in article:
                        roles.spanish.entries[article[key]] = article[key]
        engine = Engine(root, roles, feed=feed, clock=lambda: feed.t)
        for _ in range(5):
            feed.t += 2
            engine.step()
        site = Application(cfg, accounts, engine, roles)

        def local_provider_bridge(environ, start_response):
            def intercept(status, headers, exc_info=None):
                out = []
                for name, val in headers:
                    if name.lower() == "location" and val.startswith(
                        "https://accounts.google.com/o/oauth2/"
                    ):
                        query = parse_qs(urlsplit(val).query)
                        claims["nonce"] = query["nonce"][0]
                        val = (
                            origin
                            + "/auth/google/callback?"
                            + urlencode(
                                {"state": query["state"][0], "code": "test-only"}
                            )
                        )
                    out.append((name, val))
                return start_response(status, out, exc_info)

            return site(environ, intercept)

        server.set_app(local_provider_bridge)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 850}, locale="es-CH"
            )
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            ctx.route("https://accounts.google.com/**", lambda r: r.abort())
            good_photo = "/api/news/photo/" + editorial.photo_id(
                "https://ichef.bbci.co.uk/news/fixture-1.jpg"
            )
            broken_photo = "/api/news/photo/" + editorial.photo_id(
                "https://ichef.bbci.co.uk/news/fixture-2.jpg"
            )
            ctx.route(
                "**" + good_photo,
                lambda route: route.fulfill(
                    path=ROOT / "dashboard/qunbit-icon.png", content_type="image/png"
                ),
            )
            ctx.route(
                "**" + broken_photo, lambda route: route.fulfill(status=404, body="")
            )
            page.goto(origin)
            expect(page.locator("#google")).to_have_attribute("aria-disabled", "false")
            page.evaluate("document.fonts.ready")
            expect(page.locator("#auth-title")).to_have_css("font-weight", "700")
            expect(page.locator("#auth-submit")).to_have_css(
                "background-color", "rgb(196, 255, 36)"
            )
            page.screenshot(path=str(output / "qunbit-acceso.png"))
            page.locator("#google").click()
            expect(page.locator("#auth-title")).to_have_text("Crear tu cuenta")
            page.locator("#password").fill(pwd)
            page.locator("#auth-submit").click()
            expect(page.locator("#terminal")).to_be_visible()
            expect(page.locator("#title")).to_have_text("Inicio")
            page.locator('nav a[href="#inversion"]').click()
            expect(page.locator(".portfolio-value")).to_be_visible()
            expect(page.locator(".capital-sheet")).to_have_css("color", "rgb(255, 255, 255)")
            assert "linear-gradient" in page.locator(".capital-sheet").evaluate(
                "(node) => getComputedStyle(node).backgroundImage"
            )
            expect(page.locator(".capital-sheet canvas")).to_have_attribute(
                "aria-label", "Puntos de patrimonio en CHF"
            )
            expect(page.locator(".capital-net")).to_contain_text("% del capital")
            expect(page.locator(".capital-plot-key")).to_contain_text(
                str(len(engine.stats()["equity"])) + " lecturas"
            )
            expect(page.locator(".signal-tape > li")).to_have_count(
                len(engine.state()["decisions"])
            )
            rejection_total = sum(
                sum(a["rejected"].values()) for a in engine.state()["screen"].values()
            )
            if rejection_total:
                visible_count = (
                    page.locator(".filter-caption").inner_text().split(" ")[0]
                )
                assert (
                    int("".join(c for c in visible_count if c.isdigit()))
                    == rejection_total
                )
            expect(page.locator(".agent-matrix > span")).to_have_count(
                len(roles.list())
            )
            trade_totals = engine.stats()["activity"]
            sides = page.locator(".trade-split .metric-val")
            expect(sides.nth(0)).to_have_text(
                str(sum(row["buys"] for row in trade_totals))
            )
            expect(sides.nth(1)).to_have_text(
                str(sum(row["sells"] for row in trade_totals))
            )
            page.evaluate("document.fonts.ready")
            page.screenshot(path=str(output / "qunbit-resumen.png"))
            original_viewport = page.viewport_size
            for width,height,device in ((1440,1000,"pc"),(1024,768,"tablet")):
                page.set_viewport_size({"width":width,"height":height})
                expect(page.locator(".capital-sheet canvas")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                contrast = page.locator(".qunbit-board .section:not(.control-card) > h2").evaluate_all(r"""heads => {
                  const luma = color => {
                    const rgb=color.match(/[0-9.]+/g).slice(0,3).map(v=>Number(v)/255)
                      .map(v=>v<=0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4);
                    return 0.2126*rgb[0]+0.7152*rgb[1]+0.0722*rgb[2];
                  };
                  return heads.map(h=>{
                    const box=h.parentElement, style=getComputedStyle(box);
                    const stops=style.backgroundImage.match(/rgb\([^)]*\)/g)||[style.backgroundColor];
                    const text=luma(getComputedStyle(h).color);
                    const ratio=Math.min(...stops.map(stop=>{
                      const bg=luma(stop); return (Math.max(bg,text)+.05)/(Math.min(bg,text)+.05);
                    }));
                    return {name:h.textContent,ratio,fits:h.getBoundingClientRect().right<=box.getBoundingClientRect().right+1};
                  });
                }""")
                assert contrast and all(h["ratio"]>=4.5 and h["fits"] for h in contrast), contrast
                path = ROOT / "dist" / f"Qunbit-panel-{device}.png"
                path.parent.mkdir(exist_ok=True)
                page.screenshot(path=str(path), animations="disabled")
            page.set_viewport_size(original_viewport)
            if public_widgets:
                public_widget_preview(
                    browser, ctx, origin, output, root / "public-market-preview"
                )
            expect(
                page.get_by_text("Actividad algorítmica", exact=True)
            ).to_be_visible()
            expect(page.get_by_text("Ejecuciones/s", exact=True)).to_be_visible()
            expect(
                page.get_by_text("Productos de mercado/s", exact=True)
            ).to_be_visible()
            if "filled" in engine.state()["decisions"].values():
                expect(
                    page.get_by_text("Orden ejecutada", exact=True).first
                ).to_be_visible()
            assert (
                page.locator("#terminal").get_by_text("Simulación", exact=True).count()
                == 0
            )
            assert "Autorizar" not in page.locator("#terminal").inner_text()
            assert (
                "Parlamento" not in " ".join(page.locator("nav").all_inner_texts())
                and "Laboratorio" not in " ".join(page.locator("nav").all_inner_texts())
            )
            page.locator('a[href="#estadisticas"]').click()
            expect(page.locator("canvas")).to_have_count(3)
            for c in page.locator("canvas").all():
                assert c.evaluate("c=>c.width>1&&c.height>1")
            page.locator("canvas").first.press("ArrowLeft")
            page.screenshot(path=str(output / "qunbit-estadisticas.png"))
            page.locator('a[href="#noticias"]').click()
            expect(
                page.get_by_role("link", name="El BCE analiza la inflación")
            ).to_have_attribute("href", "https://www.ecb.europa.eu/press/")
            lead = page.locator(".news-lead")
            expect(lead.locator("a")).to_have_text("Mercados financieros de prueba 1")
            expect(lead.locator("h2")).to_have_css("font-weight", "680")
            expect(lead.locator("img")).to_be_visible()
            expect(lead.locator("img")).to_have_js_property("complete", True)
            assert lead.locator("img").evaluate("img => img.naturalWidth > 0")
            failed = page.locator(".news-card").filter(
                has_text="Mercados financieros de prueba 2"
            )
            failed.scroll_into_view_if_needed()
            expect(failed.locator("figure")).to_have_count(0)
            expect(failed.locator("a")).to_have_attribute(
                "href", "https://www.bbc.com/news/articles/fixture-2"
            )
            assert page.evaluate("""() => {
                const card = UI.newsView({items:[{
                    title:"Artículo", url:"https://other.invalid/news", image_url:"https://other.invalid/image.jpg"
                }]}).querySelector("article");
                return !card.querySelector("a,img") && card.textContent.includes("Artículo");
            }""")
            expect(page.locator("#view")).to_contain_text("Lectura vigente")
            if public_news:
                # Mantener el ensayo normal reproducible. Este recorrido adicional obtiene
                # los artículos y miniaturas de sus fuentes reales para inspección visual.
                prior = roles.source_cache.records
                try:
                    records = {}
                    for key, url, parse in (
                        ("editorial", editorial.FEED, editorial.parse),
                        (
                            "mundo",
                            editorial.SPANISH_FEED,
                            lambda raw: editorial.parse(raw, "es"),
                        ),
                        ("news", RSS, headlines),
                    ):
                        records[key] = {
                            "data": parse(fetch(url, 500_000)),
                            "timestamp": time.time(),
                        }
                    roles.source_cache.records = records
                    page.reload()
                    expect(lead.locator("h2 a")).to_be_visible(timeout=20000)
                    expect(lead.locator("img")).to_have_js_property(
                        "complete", True, timeout=25000
                    )
                    assert lead.locator("img").evaluate("img => img.naturalWidth > 0")
                    page.evaluate("document.fonts.ready")
                    for width, name in ((1280, "pc"), (1024, "tablet"), (390, "movil")):
                        page.set_viewport_size({"width": width, "height": 850})
                        assert page.evaluate(
                            "document.documentElement.scrollWidth <= innerWidth"
                        )
                        page.evaluate("scrollTo(0,0)")
                        page.screenshot(
                            path=str(output / f"qunbit-noticias-{name}.png")
                        )
                finally:
                    roles.source_cache.records = prior
                    page.set_viewport_size({"width": 1280, "height": 850})
            page.locator('a[href="#actividad"]').click()
            expect(page.locator(".order-row").first).to_be_visible()
            page.locator(".order-row summary").first.click()
            expect(page.locator(".order-detail").first).to_contain_text(
                "Precio de ejecución virtual"
            )
            expect(page.locator(".order-detail").first).to_contain_text(
                "Precio vendedor observado"
            )
            page.locator('a[href="#agentes"]').click()
            expect(page.locator(".agent-row[data-id]")).to_have_count(len(roles.list()))
            expect(page.locator(".agent-row pre")).to_have_count(0)
            for role in roles.list():
                explanation = role["explanation"]
                card = page.locator(f'.agent-row[data-id="{role["id"]}"]')
                expect(card.locator(".agent-verdict")).to_have_text(
                    explanation["resumen"]
                )
                expect(card.locator(".agent-body")).to_contain_text(
                    explanation["influencia"]
                )
                expect(card.locator(".agent-body > .analyst-source")).to_contain_text(
                    "Fecha del informe"
                )
                if explanation["evidencia"]:
                    expect(card.locator(".analyst-evidence")).to_contain_text(
                        explanation["evidencia"][0]["etiqueta"]
                    )
            page.locator("#agent-search").fill("tecnico")
            expect(page.locator(".agent-row[data-id]")).to_have_count(1)
            page.locator(".agent-row[data-id] summary").click()
            expect(page.locator(".technical-reading tbody tr")).to_have_count(4)
            actual_committee=engine.state()["committee"]
            if actual_committee["assets"]:
                expect(page.locator(".committee-reading tbody tr")).to_have_count(2*len(actual_committee["assets"]))
                first=next(iter(actual_committee["assets"].values()))["buy"]["contributors"][0]
                expect(page.locator(".committee-reading")).to_contain_text(first["reason"])
            expect(page.locator(".technical-reading")).to_contain_text(
                "Última decisión del motor"
            )
            expect(page.locator(".agent-body")).to_contain_text("Fecha de los datos")
            page.screenshot(path=str(output / "qunbit-agente-tecnico.png"))
            page.locator("#agent-search").fill("fundamental")
            page.locator(".agent-row[data-id] summary").click()
            expect(page.locator(".agent-body")).to_contain_text("SEC")
            expect(page.locator(".cited-data a").first).to_have_attribute(
                "href", re.compile(r"^https://(www|data)\.sec\.gov/")
            )
            expect(page.locator(".cited-data")).to_contain_text("Recepción")
            page.screenshot(path=str(output / "qunbit-agente-fundamental.png"))
            page.locator("#agent-search").fill("macroeconomia")
            page.locator(".agent-row[data-id] summary").click()
            expect(page.locator(".cited-data a").first).to_have_attribute(
                "href", re.compile(r"^https://data\.ecb\.europa\.eu/")
            )
            expect(page.locator(".analyst-verdict-detail")).to_be_visible()
            page.locator("#agent-search").fill("geopolitica")
            page.locator(".agent-row[data-id] summary").click()
            expect(page.locator(".cited-data")).to_contain_text("Observación")
            page.locator("#agent-search").fill("cuantica")
            page.locator(".agent-row[data-id] summary").click()
            expect(page.locator(".quantum-asset")).to_have_count(4)
            sizes=engine.state()["quantum"]["targets_pct"]
            assert len(sizes) in (4,8)
            expect(page.locator(".quantum-asset meter")).to_have_count(4*len(sizes))
            expect(page.locator(".quantum-reading")).to_contain_text("tres cúbits" if len(sizes)==8 else "dos cúbits")
            sample = page.evaluate("""() => {
              const cases = [];
              for (const ready of [false,true]) {
                const hardware = ready ? {status:'completed',physical:true,applicable:true,source:'qpu',
                    backend:'fixture-processor', provider:'IBM Quantum', job_id:'fixture-job', shots:100,
                    completed_at:'2026-12-03T00:00:00Z',counts:{BTC:{'00':90,'01':5,'10':5,'11':0}}} :
                    {status:'unconfigured',physical:false,source:'ninguna',provider:'IBM Quantum'};
                const assets={BTC:{exposure_source:ready?'qpu':'ninguna',local_buy_target_pct:12,
                  max_buy_target_pct:0,physical_target_pct:0,probabilities:[0,0,0,1],physical_probabilities:[.9,.05,.05,0]}};
                const quantum = {hardware,assets,profile:'hardware_required',targets_pct:[0,4,8,12]};
                const card = UI.agentsView({state:{quantum},agents:[{id:7,name:'Prueba',runs:1,last_result:{metrics:{}}}],
                  filter:'',opened:new Set(['7']),onFilter:()=>{}}).querySelector('.quantum-reading');
                cases.push({verified:card.querySelector('.qpu-panel').dataset.verified,
                  source:card.querySelector('.quantum-asset').dataset.source,details:card.textContent,
                  probability:card.querySelector('meter').value});
              }
              return cases;
            }""")
            assert sample[0]["verified"] == "false" and sample[0]["source"] == "cpu"
            assert "esperan un dictamen físico" in sample[0]["details"]
            assert sample[1]["verified"] == "true" and sample[1]["source"] == "qpu"
            assert all(
                x in sample[1]["details"]
                for x in ("fixture-processor", "fixture-job", "90 disparos")
            )
            assert sample[1]["probability"] == 0.9
            receipts = page.evaluate("""() => {
              const orders=[{id:1,origin:'manual'}, {id:2,quantum_status:'sin_dictamen_qpu',committee:{factor:1}}, {id:3,quantum_status:'dictamen_fisico',quantum_job_id:'job-fisico',quantum_backend:'qpu-test'}];
              return [...UI.trades(orders.map(o=>({...o,asset:'BTC',side:'buy'})),new Set()).querySelectorAll('.order-detail')].map(e=>e.textContent);
            }""")
            assert "Orden manual" in receipts[0] and "Sin dictamen QPU" not in receipts[0]
            assert "Sin dictamen QPU" in receipts[1] and "comité" in receipts[1]
            assert "job-fisico" in receipts[2] and "qpu-test" in receipts[2]
            receipt = json.loads(
                (ROOT / "docs/QPU_HARDWARE_RUN.json").read_text(encoding="utf-8-sig")
            )
            assert receipt["ledger_matches_provider"] and receipt["simulator"] is False
            history = ctx.new_page()
            try:
                # Recibo físico histórico. No se envía un nuevo trabajo a IBM.
                history.goto(origin+"/#resumen")
                expect(history.locator(".capital-sheet")).to_be_visible()
                history.evaluate(
                    """r => {
                  const q={profile:'hardware_required',assets:{},hardware:{provider:r.provider,backend:r.backend,
                    job_id:r.job_id,shots:r.shots_per_asset,completed_at:r.provider_finished_utc,input_hash:r.input_sha256,
                    status:'expired',physical:true,applicable:false,source:'ninguna',counts:r.counts}};
                  const view=UI.agentsView({state:{quantum:q},agents:[{id:7,name:'Computación cuántica',runs:1}],
                    filter:'',opened:new Set(['7']),onFilter:()=>{}});
                  const panel=view.querySelector('.qpu-panel');
                  panel.querySelector('.measured-counts').open=true;
                  const holder=document.createElement('main');holder.className='content';
                  const title=document.createElement('h2');title.textContent='Recibo histórico de IBM Quantum';
                  holder.append(title,panel);document.body.replaceChildren(holder);
                }""",
                    receipt,
                )
                panel = history.locator(".qpu-panel")
                expect(panel).to_have_attribute("data-verified", "false")
                expect(panel).to_contain_text(receipt["job_id"])
                expect(panel).to_contain_text(receipt["backend"])
                for asset, counts in receipt["counts"].items():
                    cells = (
                        panel.locator("tbody tr")
                        .filter(has_text=asset + "/CHF")
                        .locator("td")
                        .all_text_contents()
                    )
                    assert cells == [
                        asset + "/CHF",
                        *[
                            str(counts.get(bits, 0))
                            for bits in ("00", "01", "10", "11")
                        ],
                    ]
                history.locator("main").screenshot(
                    path=str(output / "qunbit-recibo-ibm.png")
                )
            finally:
                history.close()
            expect(page.locator(".cited-data a").first).to_have_attribute(
                "href", "https://arxiv.org/abs/1411.4028"
            )
            page.set_viewport_size({"width": 1024, "height": 768})
            page.locator(".quantum-reading").scroll_into_view_if_needed()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(output / "qunbit-agente-cuantico-tablet.png"))
            page.set_viewport_size({"width": 1280, "height": 850})
            roles.suspend(7, True)
            try:
                page.reload()
                page.locator("#agent-search").fill("suspendido")
                suspended = page.locator(".agent-row[data-id]")
                expect(suspended).to_have_count(1)
                expect(suspended.locator(".agent-state")).to_have_text("Suspendido")
                suspended.locator("summary").click()
                expect(
                    suspended.locator(".agent-body > .analyst-source")
                ).to_contain_text("suspendido")
            finally:
                roles.suspend(7, False)
            other = browser.new_context(
                viewport={"width": 1280, "height": 850},
                locale="es-CH",
                user_agent="Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/130 Mobile Safari/537.36",
            )
            tablet = other.new_page()
            tablet.on("pageerror", lambda e: errors.append(str(e)))
            tablet.goto(origin)
            tablet.locator("#email").fill(email)
            tablet.locator("#password").fill(pwd)
            tablet.locator("#auth-submit").click()
            expect(tablet.locator("#title")).to_have_text("Inicio")
            tablet.locator('nav a[href="#inversion"]').click()
            expect(tablet.locator(".portfolio-value")).to_be_visible()
            page.locator('nav a[href="#resumen"]').click()
            for selector in (
                "nav",
                ".portfolio-value",
                "#view h2",
                ".metrics",
                ".keylist",
            ):
                assert (
                    page.locator(selector).all_text_contents()
                    == tablet.locator(selector).all_text_contents()
                ), selector
            assert (
                page.locator("#view").bounding_box()
                == tablet.locator("#view").bounding_box()
            )
            tablet.screenshot(path=str(output / "qunbit-resumen-tablet-1280.png"))
            tablet.set_viewport_size({"width": 1024, "height": 768})
            expect(tablet.locator(".capital-sheet canvas")).to_be_visible()
            assert tablet.evaluate("document.documentElement.scrollWidth <= innerWidth")
            tablet.screenshot(path=str(output / "qunbit-resumen-tablet-1024.png"))
            for theme_name in ("dark","light"):
                if tablet.locator("html").get_attribute("data-theme") != theme_name:
                    tablet.locator("#theme-switch").click()
                for w,name in [(1024,"tablet"),(390,"movil")]:
                    tablet.set_viewport_size({"width":w,"height":850})
                    expect(tablet.locator(".capital-sheet canvas")).to_be_visible()
                    assert tablet.evaluate("document.documentElement.scrollWidth <= innerWidth")
                    tablet.screenshot(path=str(output / f"inversion-{name}-{theme_name}.png"),animations="disabled")
            tablet.set_viewport_size({"width":1280,"height":850})
            tablet.set_viewport_size({"width": 1280, "height": 850})
            for client in (page, tablet):
                client.locator('nav a[href="#resultados"]').click()
                expect(client.locator(".lifetime")).to_contain_text(
                    "Resultado neto total"
                )
                expect(client.locator(".lifetime")).to_contain_text(
                    "Compras ejecutadas"
                )
            snapshot = page.locator(".lifetime").inner_text()
            assert snapshot == tablet.locator(".lifetime").inner_text()
            for key in (
                "opportunity_count",
                "buys",
                "sells",
                "decision_count",
                "cycles",
            ):
                shown = page.locator(
                    '[data-metric="' + key + '"] .metric-val'
                ).inner_text()
                assert (
                    int("".join(c for c in shown if c.isdigit()))
                    == engine.stats()["lifetime"][key]
                )
            page.reload()
            expect(page.locator(".lifetime")).to_have_text(
                snapshot, use_inner_text=True
            )
            # Prueba aislada del signo y color para una pérdida. No se guarda en la BD.
            loss = page.evaluate("""() => {
              const el=UI.lifetime({lifetime:{pnl_chf:-1.25,buys:2,sells:1}});
              return el.querySelector('[data-metric="pnl_chf"]').outerHTML;
            }""")
            assert "negative" in loss and "-1,25" in loss
            page.screenshot(path=str(output / "qunbit-resultados.png"))
            page.locator('nav a[href="#resumen"]').click()
            tablet.locator('nav a[href="#resumen"]').click()
            page.get_by_role("button", name="Pausar nuevas órdenes").click()
            expect(
                tablet.get_by_text("Nuevas órdenes en pausa", exact=True)
            ).to_be_visible(timeout=12000)
            tablet.get_by_role("button", name="Reanudar el motor").click()
            expect(page.get_by_text("Motor detenido", exact=True)).to_be_visible(
                timeout=12000
            )
            page.locator('nav a[href="#cartera"]').click()
            page.locator("#fund-asset").select_option("CHF")
            page.locator("#fund-quantity").fill("25.75")
            page.get_by_role("button", name="Añadir saldo virtual").click()
            expect(page.locator("#message")).to_have_text("Abono virtual registrado.")
            # Wait until the fund mutation has also refreshed the wallet controls.
            expect(page.locator("#fund-quantity")).to_have_value("")
            page.locator("#watch-asset").select_option("ETH")
            page.locator("#watch-address").fill("0x" + "1" * 40)
            page.get_by_role("button", name="Guardar dirección pública").click()
            expect(page.locator(".watch-list")).to_contain_text("Saldo sin verificar")
            for width in (390, 1024):
                page.set_viewport_size({"width": width, "height": 850})
                for route in (
                    "resumen",
                    "estadisticas",
                    "cartera",
                    "actividad",
                    "agentes",
                    "noticias",
                    "resultados",
                ):
                    page.locator(f'nav a[href="#{route}"]').click()
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    ), (route, width)
            page.locator("#logout").click()
            expect(page.locator("#access")).to_be_visible()
            expect(page.locator("#terminal")).not_to_be_visible()
            page.locator("#create-account").click()
            expect(page.locator("#access-msg")).to_contain_text("Ya hay una cuenta")
            expect(page.locator("#auth-submit")).to_be_disabled()
            page.locator("#back-login").click()
            assert (
                page.evaluate(
                    "Object.keys(localStorage).length + Object.keys(sessionStorage).length"
                )
                == 0
            )
            assert not errors, errors
            # Segunda instalación privada: el registro con correo funciona sin OAuth.
            with make_server("127.0.0.1", 0, None, handler_class=Quiet) as direct:
                direct_origin = f"http://127.0.0.1:{direct.server_port}"
                mail_cfg = Settings(direct_origin, "", "", email)
                mail_accounts = Accounts(root / "mail.sqlite3", mail_cfg)
                direct.set_app(Application(mail_cfg, mail_accounts, engine, roles))
                mail_thread = Thread(target=direct.serve_forever, daemon=True)
                mail_thread.start()
                try:
                    mail = browser.new_context()
                    direct_page = mail.new_page()
                    direct_page.goto(direct_origin)
                    expect(direct_page.locator("#google")).not_to_be_visible()
                    direct_page.locator("#create-account").click()
                    direct_page.locator("#email").fill(email)
                    direct_page.locator("#password").fill(pwd)
                    direct_page.locator("#auth-submit").click()
                    expect(direct_page.locator("#title")).to_have_text("Inicio")
                    direct_page.locator('nav a[href="#inversion"]').click()
                    expect(direct_page.locator(".portfolio-value")).to_be_visible()
                    mail.close()
                    # Autoridad remota de prueba con entrega SMTP en memoria. El
                    # navegador y el servidor WSGI siguen en loopback.
                    delivered = []
                    remote_cfg = Settings(
                        "https://qunbit-mail.test",
                        "",
                        "",
                        email,
                        "smtp.test",
                        "qunbit@testing.test",
                    )
                    remote_accounts = Accounts(
                        root / "verified.sqlite3",
                        remote_cfg,
                        mailer=lambda _cfg, _email, token: delivered.append(token),
                    )
                    direct.set_app(
                        Application(mail_cfg, remote_accounts, engine, roles)
                    )
                    verify = browser.new_context()
                    verification = verify.new_page()
                    verification.goto(direct_origin)
                    verification.locator("#create-account").click()
                    verification.locator("#email").fill(email)
                    verification.locator("#password").fill(secrets.token_urlsafe(27))
                    verification.locator("#auth-submit").click()
                    expect(verification.locator("#access-msg")).to_contain_text(
                        "Revisa tu correo"
                    )
                    assert len(delivered) == 1
                    verification.goto(direct_origin + "/#verificar=" + delivered[0])
                    expect(verification.locator("#auth-submit")).to_have_text(
                        "Crear cuenta"
                    )
                    assert delivered[0] not in verification.url
                    verification.locator("#password").fill(pwd)
                    verification.locator("#auth-submit").click()
                    expect(verification.locator("#title")).to_have_text("Inicio")
                    verification.locator('nav a[href="#inversion"]').click()
                    expect(verification.locator(".portfolio-value")).to_be_visible()
                    verify.close()
                finally:
                    direct.shutdown()
                    mail_thread.join()
            print(
                "Registro directo sin Google, Google de prueba y acceso por correo OK. Paridad de componentes y geometría a 1280 px. 40 agentes, 3 gráficos, actividad algorítmica, precios observados, costes y noticias de prueba OK. Abono virtual, dirección en frío, pausa sincronizada y salida OK. 390/1024 px sin desbordamientos."
            )
        finally:
            browser.close()
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--public-news",
        action="store_true",
        help="Capturar la vista de noticias con los RSS y fotos actuales",
    )
    parser.add_argument(
        "--public-widgets",
        action="store_true",
        help="Capturar los widgets de una cartera nueva con cotizaciones Kraken",
    )
    args = parser.parse_args()
    run(args.public_news, args.public_widgets)
