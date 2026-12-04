"""Mercados en Edge para PC/tablet; autoridad, sesión y cartera SQLite temporales."""

import argparse
from datetime import datetime, timezone
import json
import re
import secrets
import sys
import tempfile
import threading
import time
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from werkzeug.serving import make_server, WSGIRequestHandler
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.markets import MarketUniverse
from backend.server import Application
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from tests.test_market_universe import PublicBatchFixture
from tests.test_v2_engine import Advisor, Frames


class Quiet(WSGIRequestHandler):
    def log(self, *args):
        pass


def ibm_connection_cases(page, name):
    """Imita únicamente el estado de conexión. El servidor y la sesión son locales."""
    # Recibo externo histórico verificable. Se prueban las dos ventanas en el
    # reloj de la lectura; estos casos no envían trabajos a IBM.
    receipt = json.loads(
        (ROOT / "docs/QPU_V11_DECISION.json").read_text(encoding="utf-8-sig")
    )
    assert (
        receipt["quality"]["accepted"]
        and receipt["same_input"]
        and receipt["linked_buy_fills"] == 0
        and receipt["candidate_before_verdict"]
        and not receipt["candidate_after_verdict"]
    )
    history = {
        k: receipt[k]
        for k in (
            "job_id",
            "backend",
            "market_key",
            "side",
            "same_input",
            "outcome",
        )
    }
    history.update(
        # Cantidad sintética para comprobar la presentación de un veto.
        quantity_before_qpu="1",
        quantity_after_qpu=None,
        accepted=True,
        target_pct=receipt["quality"]["target_pct"],
        known_at=datetime.fromisoformat(receipt["received_utc"]).timestamp(),
        expires_at=datetime.fromisoformat(receipt["expires_utc"]).timestamp(),
    )
    checked = {
        "queued": receipt["first_veto_utc"],
        "available": datetime.fromtimestamp(
            history["expires_at"] + 60, timezone.utc
        ).isoformat(),
    }
    data = {
        "status": "available" if name == "pc" else "reconnecting",
        "connected": name == "pc",
        "available": name == "pc",
        "last_contact_at": "2026-12-03T03:12:34Z",
        "last_attempt_at": "2026-12-03T03:13:45Z",
        "next_retry_at": None if name == "pc" else "2026-12-03T03:14:30Z",
        "active_job_id": None,
        "backend": "ibm_fixture",
        "consecutive_failures": 0 if name == "pc" else 3,
        "reason": "Última consulta confirmada."
        if name == "pc"
        else "Se volverá a consultar IBM.",
        "credential": "valor-interno-que-no-debe-aparecer",
    }

    def override(route):
        response = route.fetch()
        state = response.json()
        state["quantum"] = {
            "profile": "committee_async_qpu",
            "assets": {},
            "hardware": {
                "provider": "IBM Quantum",
                "physical": False,
                "applicable": False,
                "status": "pending" if data["status"] == "queued" else "unavailable",
                "connection": data,
            },
        }
        state["running"] = True
        late = data["status"] == "queued"
        state["quantum_observer"] = {
            "mode":"shadow", "updated_at":receipt["received_utc"],
            "providers":[dict(provider="Proveedor de prueba",state="Recibido fuera de plazo" if late else "Medición recibida",ready=True,
                              reason="Lectura de ensayo",job_id="prueba-multiproveedor",backend="qpu-prueba",
                              shots=128,agreement=late),
                         dict(provider="Segundo proveedor",state="Acceso pendiente",ready=False,
                              reason="Falta la cuenta",job_id=None,backend=None,shots=0,agreement=None)]}
        mode = data["status"]
        belenos = dict(instrument="BTC", side="sell", changed=True,
                       before_qty="0.002", after_qty="0.001", job_id="belenos-de-prueba",
                       evaluated=history["known_at"] + 1, received=history["known_at"],
                       expires=history["expires_at"], order_id=None)
        state["belenos_decisions"] = {"latest": belenos, "latest_change": belenos} if mode == "queued" else {}
        row = {**history, "in_window": mode == "queued"}
        invalid = {
            **row,
            "accepted": False,
            "outcome": "lectura_inconclusa",
            "market_key": "gate:INCONCLUSO_USDT",
        }
        state["physical_verdicts"] = {
            "latest": row if mode in checked else invalid,
            "recent": [invalid, row] if mode in checked else [invalid],
            "checked_at": checked.get(mode, receipt["first_veto_utc"]),
        }
        route.fulfill(response=response, json=state)

    page.route("**/api/state", override)
    try:
        for state in [data["status"], "queued"] if name == "pc" else [data["status"]]:
            data["status"] = state
            if state == "queued":
                data["active_job_id"] = "ibm-queue-fixture"
            page.reload()
            label = {
                "available": "Procesador disponible",
                "queued": "Trabajo en cola",
                "reconnecting": "Reconectando",
            }[state]
            panel = page.locator(".control-card .ibm-connection")
            expect(panel).to_contain_text(label)
            belenos = page.locator(".control-card .belenos-decisions")
            expect(belenos).to_contain_text("Pendiente de la primera decisión" if state != "queued" else "Venta · BTC/CHF · Kraken")
            if state == "queued":
                for evidence in ("Cantidad ajustada", "0,002", "0,001", "Vigente hasta", "belenos-de-prueba"):
                    expect(belenos).to_contain_text(evidence)
            observers = page.locator(".control-card .pool-report")
            expect(observers.locator("summary")).to_contain_text("1 de 2 preparados")
            if not observers.evaluate("panel=>panel.open"):
                observers.locator("summary").click()
            expect(observers.get_by_text("prueba-multiproveedor")).to_be_visible()
            expect(observers).to_contain_text("Coincide con el óptimo clásico" if state == "queued" else "Difiere del óptimo clásico")
            if state == "queued":
                expect(observers).to_contain_text("Recibido fuera de plazo")
            expect(page.locator(".control-card")).to_contain_text(
                "Comité activo · dictamen físico registrado"
                if state in checked
                else "Comité activo · sin dictamen QPU"
            )
            latest = page.locator(".control-card .physical-verdicts")
            if state in checked:
                expect(latest).to_contain_text("STONK/USDT · Gate · objetivo 0 %")
                expect(latest).to_contain_text("Compra vetada")
                if state == "available":
                    normal = page.viewport_size
                    for width in (390, 768, 1024, 1220, 1440):
                        page.set_viewport_size({"width":width, "height":920})
                        assert page.locator(".control-card").evaluate("""card => {
                            const rect = el => el.getBoundingClientRect();
                            const parent = rect(card);
                            const blocks = Array.from(card.children, rect);
                            const toolbar = card.querySelector('.control-toolbar');
                            const [button, cycle] = Array.from(toolbar.children, rect);
                            return blocks.every((b,i) => b.width > 0 && b.left >= parent.left
                              && b.right <= parent.right + 1 && (!i || b.top >= blocks[i-1].bottom-1))
                              && (button.right <= cycle.left + 1 || button.bottom <= cycle.top + 1)
                              && card.scrollWidth <= card.clientWidth + 1;
                        }"""), f"Se solapan elementos de Control del bot a {width}px"
                    page.set_viewport_size(normal)
                ttl = (
                    "Caducado · 0 s restantes"
                    if state == "available"
                    else re.compile("Ventana vigente · 18[0-4] s restantes")
                )
                expect(latest).to_contain_text(ttl)
                latest.locator("summary").click()
                expect(latest).to_contain_text(receipt["backend"])
                expect(latest).to_contain_text(receipt["job_id"])
                latest.screenshot(
                    path=str(
                        ROOT
                        / ".tools/design-preview"
                        / f"qunbit-dictamen-stonk-{state}.png"
                    )
                )
            else:
                expect(latest).to_have_count(0)
            observed = page.evaluate(
                "value=>UI.timestamp(value)", data["last_contact_at"]
            )
            expect(panel).to_contain_text(observed)
            if state == "queued":
                expect(panel).to_contain_text("ibm-queue-fixture")
            if state == "reconnecting":
                expect(panel).to_contain_text("3 intentos consecutivos")
                expect(panel).to_contain_text("Próximo intento")
            page.locator('nav a[href="#agentes"]').click()
            page.locator("#agent-search").fill("cuantica")
            summary = page.locator(".agent-row > summary")
            if not page.locator(".agent-row").evaluate("row=>row.open"):
                summary.click()
            full = page.locator(".qpu-panel .ibm-connection")
            agent_journal = page.locator(".quantum-reading .physical-verdicts")
            if state in checked:
                expect(agent_journal).to_contain_text(
                    "STONK/USDT · Gate · objetivo 0 %"
                )
                expect(agent_journal).not_to_contain_text("INCONCLUSO")
                expect(agent_journal).to_contain_text(ttl)
            else:
                expect(agent_journal).to_have_count(0)
            expect(full).to_contain_text(label)
            expect(full).to_contain_text("IBM Quantum Runtime")
            observer_detail = page.locator(".quantum-reading .pool-report")
            expect(observer_detail).to_contain_text("Disparos validados")
            expect(observer_detail).to_contain_text("Segundo proveedor")
            expect(full).to_contain_text("ibm_fixture")
            expect(full).to_contain_text(observed)
            assert data["credential"] not in full.inner_text()
            expect(page.locator(".qpu-panel")).to_have_attribute(
                "data-verified", "false"
            )
            page.locator('nav a[href="#resumen"]').click()
    finally:
        page.unroute("**/api/state", override)


def main(public=False):
    out = ROOT / ".tools/design-preview"
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as d, sync_playwright() as pw:
        root = Path(d)
        feed = PublicBatchFixture()
        srv = make_server("127.0.0.1", 0, None, threaded=True, request_handler=Quiet)
        origin = f"http://127.0.0.1:{srv.server_port}"
        cfg = Settings(origin)
        accounts = Accounts(root / "identity.sqlite3", cfg)
        email = "qunbit-market@example.org"
        password = secrets.token_urlsafe(27)
        accounts.email_register(email, password)
        frames = Frames()
        advisor = Advisor()
        advisor.intent = "hold"
        engine = Engine(root, advisor, feed=frames, clock=lambda: feed.t)
        engine.universe_strategy=SimpleNamespace(snapshot={"markets":{},"entry_calibration":{
            "buys_allowed":False,"status":"proteccion","proposals_24h":12,"paired_24h":8,
            "positive_run":1,"mean_net_bps":-12.345}})
        roles = Registry(root / "agents.sqlite3")
        engine.universe = MarketUniverse(root, transport=feed, clock=lambda: feed.t)
        for n in range(2):
            feed.t += 30
            frames.now = feed.t
            feed.price = 100 + n
            engine.universe.refresh()
            engine.step()
        srv.app = Application(cfg, accounts, engine, roles)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()

        def book(venue, market):
            mid = D("1") if market == "USDCHF" else D("101")
            return Book(
                mid, mid * D("1.00001"), D("1000"), D("1000"), feed.t, feed.t, feed.t
            )

        # The manual preview validates both legs against contemporaneous instrument rules.
        original_lookup = engine.universe.lookup
        def fixture_lookup(key, now):
            rules = dict(quantity_step="0.01", min_quantity="0.01", min_quote="1",
                         catalog_observed_at=feed.t)
            if key == "kraken:USDCHF":
                return dict(base="USD",quote="CHF",**rules)
            row = original_lookup(key, now)
            return {**row, **rules} if row and key == "kraken:XDOG" else row
        browser = pw.chromium.launch(channel="msedge")
        try:
            with (patch("paper_trading.market_orders.market_book", book),
                  patch.object(engine.universe, "lookup", fixture_lookup)):
                for name, width in (("pc", 1440), ("tablet", 1024)):
                    ctx = browser.new_context(viewport={"width": width, "height": 864})
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda x: errors.append(str(x)))
                    page.goto(origin)
                    logo = page.locator(".hero-logo")
                    expect(logo).to_be_visible()
                    assert page.evaluate("""async()=>{
                        const svg=await(await fetch('/qunbit-logo-inverse.svg')).text();
                        const img=new Image();img.src=document.querySelector('link[rel="icon"]').href;await img.decode();
                        const canvas=document.createElement('canvas');canvas.width=canvas.height=192;
                        const c=canvas.getContext('2d');c.drawImage(img,0,0);
                        const bytes=c.getImageData(0,0,192,192).data;
                        return svg.includes('fill="#C4FF24"') && bytes[0]===22 && bytes[1]===27 && bytes[2]===26 &&
                          bytes.some((red,i)=>i%4===0 && red===196 && bytes[i+1]===255 && bytes[i+2]===36);
                    }""")
                    page.locator("#email").fill(email)
                    page.locator("#password").fill(password)
                    page.locator("#auth-submit").click()
                    summary = page.locator(".coverage-card")
                    admission = summary.locator(".entry-calibration")
                    expect(admission).to_contain_text("Compras automáticas en pausa")
                    expect(admission).to_contain_text("12 propuestas")
                    expect(admission).to_contain_text("1 de 3 bloques positivos")
                    expect(summary).to_contain_text(
                        "Activos con dos precios comparables"
                    )
                    counts = summary.locator("dd").all_text_contents()
                    assert [int(re.sub(r"\D", "", c)) for c in counts[:5]] == [
                        1201,
                        1203,
                        1201,
                        1201,
                        1201,
                    ], counts
                    expect(page.locator("nav")).to_contain_text("Mercados")
                    sources = page.locator(".market-feeds")
                    expect(sources).to_contain_text(
                        "3 plazas con cotizaciones recientes"
                    )
                    for venue in ("Kraken", "Gate", "MEXC"):
                        expect(sources.locator("tbody").first).to_contain_text(venue)
                    expect(sources).to_contain_text("Libros de la cartera base en CHF")
                    expect(
                        page.get_by_text("QUNBIT / V1.1 BETA", exact=True).last
                    ).to_be_visible()
                    ranked = page.locator(".product-ranking")
                    expect(ranked.locator(".market-select")).to_have_count(35)
                    expect(ranked.locator(".market-pager")).to_contain_text(
                        "1203 productos"
                    )
                    expect(ranked.locator(".market-window")).to_contain_text(
                        "1203 comparados"
                    )
                    ranked.get_by_role("button", name="Última").click()
                    expect(ranked.locator(".market-pager")).to_contain_text(
                        "Página 35 de 35"
                    )
                    expect(ranked.locator(".market-select")).to_have_count(13)
                    ranked.locator("input").fill("doge")
                    expect(ranked.locator(".market-select")).to_have_count(2)
                    assert set(
                        ranked.locator(".market-select").evaluate_all(
                            "els=>els.map(e=>e.dataset.key)"
                        )
                    ) == {"kraken:XDOG", "gate:DOGE_USDT"}
                    ranked.screenshot(path=str(out / f"qunbit-ranking-{name}.png"))
                    page.locator('nav a[href="#mercados"]').click()
                    expect(page.locator(".market-select")).to_have_count(35)
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    )
                    page.screenshot(path=str(out / f"qunbit-mercados-{name}.png"))
                    page.get_by_role("button", name="Siguiente").click()
                    expect(page.locator(".market-pager")).to_contain_text("Página 2")
                    page.locator("#market-search").fill("doge")
                    expect(page.locator(".market-select")).to_have_count(2)
                    page.get_by_label("Mostrar", exact=True).select_option("assets")
                    expect(page.locator(".market-select")).to_have_count(1)
                    page.get_by_role("button", name="Ver DOGE en kraken").click()
                    form = page.locator(".market-manual")
                    expect(form).to_be_visible()
                    side = "buy" if name == "pc" else "sell"
                    form.locator("select").select_option(side)
                    form.locator("input").fill("0.1")
                    before = engine.state()["fill_count"]
                    form.get_by_role("button", name="Previsualizar orden").click()
                    confirm = form.get_by_role("button", name=re.compile("Confirmar"))
                    expect(confirm).to_be_visible()
                    assert engine.state()["fill_count"] == before
                    confirm.click()
                    expect(form).to_contain_text("Orden manual registrada")
                    assert engine.state()["fill_count"] == before + 1
                    assert not errors, errors
                    page.locator('nav a[href="#resumen"]').click()
                    page.get_by_text("Ejecuciones por activo", exact=True).click()
                    expect(page.locator(".market-executions")).to_contain_text(
                        "kraken:XDOG"
                    )
                    ibm_connection_cases(page, name)
                    ctx.close()
            orders = engine.state()["executions_by_market"]
            doge = next(r for r in orders if r["market_key"] == "kraken:XDOG")
            assert (doge["buys"], doge["sells"], doge["origin"]) == (1, 1, "manual")
            print(
                "PC y tablet: 1.201 activos distintos y 1.203 comparaciones por producto. El widget pagina a la última fila. Kraken y Gate conservan sus propios precios. Compra y venta manuales conciliadas sin ejecución al previsualizar, OK."
            )
            if public:
                from backend.cross_assets import snapshot

                directory = root / "public"
                directory.mkdir()
                engine.universe = MarketUniverse(directory, cross=snapshot)
                engine.universe.refresh()
                time.sleep(30)
                engine.universe.refresh()
                count = engine.universe.summary()["products"]
                assert count > 4000
                for name, width in (("pc", 1440), ("tablet", 1024)):
                    ctx = browser.new_context(viewport={"width": width, "height": 864})
                    page = ctx.new_page()
                    page.goto(origin)
                    page.locator("#email").fill(email)
                    page.locator("#password").fill(password)
                    page.locator("#auth-submit").click()
                    ranking = page.locator(".product-ranking")
                    expect(ranking.locator(".market-select")).to_have_count(35)
                    ranking.screenshot(
                        path=str(out / f"qunbit-ranking-publico-{name}.png")
                    )
                    ranking.get_by_role("button", name="Última").click()
                    paginator = ranking.locator(".market-pager")
                    expected = (count + 34) // 35
                    expect(paginator).to_contain_text(
                        f"Página {expected} de {expected}"
                    )
                    page.locator('nav a[href="#mercados"]').click()
                    expect(page.locator(".market-select")).to_have_count(35)
                    page.screenshot(
                        path=str(out / f"qunbit-mercados-publicos-{name}.png")
                    )
                    ctx.close()
                print(
                    "Catálogo real por activo/plaza y última página comprobados:", count
                )
        finally:
            browser.close()
            srv.shutdown()
            thread.join()
            srv.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--public",
        action="store_true",
        help="Capturar dos lotes actuales, en lectura, tras las pruebas controladas.",
    )
    main(parser.parse_args().public)
