"""Verify the owner's two reporting screens in Edge, with an isolated account and explicit fixture prices."""

import json
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from threading import Thread
from wsgiref.simple_server import WSGIRequestHandler, make_server

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.owner_performance import FILE
from backend.server import Application
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import stamp


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def snapshot(at):
    earlier = {
        "asof_epoch": at - 240,
        "at": stamp(at - 240),
        "covered": 18,
        "total": 18,
        "full": True,
        "owner_cents": -341,
        "frozen_cents": -530,
        "cash_cents": 0,
        "excess_cents": 189,
    }
    latest = {
        "asof_epoch": at - 5,
        "at": stamp(at - 5),
        "covered": 17,
        "total": 18,
        "full": False,
    }
    return {
        "version": 1,
        "asof_epoch": at,
        "incident": False,
        "interval": {
            "start": stamp(at - 3600),
            "end": stamp(at),
            "owner_pnl_cents": -635,
            "cash_pnl_cents": 0,
            "inherited_pnl_cents": -1022,
            "contributions_cents": 0,
            "duration_seconds": 3600,
            "fresh_samples": 58,
            "expected_samples": 61,
            "source_state": "complete",
        },
        "fees": {
            "total": 6,
            "covered": 6,
            "reconstructed": 1,
            "booked_cents": 19,
            "scenario_fee_cents": 32,
            "scenario_pnl_cents": -648,
        },
        "pair": {
            "start": stamp(at - 1820),
            "latest": latest,
            "complete": earlier,
            "liquidity": {
                "at": stamp(at - 45),
                "owner": {
                    "volume": "insufficient",
                    "short_legs": 4,
                    "net_cash_cents": None,
                },
                "frozen": {
                    "volume": "sufficient",
                    "short_legs": 0,
                    "net_cash_cents": 98370,
                },
            },
        },
    }


def verify_pilot_and_recovery(browser, origin, credentials):
    coverage = {"distinct": 1, "products": 1}
    market = {
        "market_key": "gate:PROBE_USDT",
        "market_id": "PROBE_USDT",
        "venue": "gate",
        "base": "PROBE",
        "quote": "USDT",
        "asset_class": "crypto",
        "status": "candidate",
    }
    admission = {
        "max_asset_pct": 1,
        "graduated": False,
        "buys_allowed": True,
        "positive_run": 2,
    }
    weekly = {
        "budget_mode": "adaptive",
        "weekly_asset_pct": 0,
        "weekly_basket_pct": 5,
        "cap_pct": 2,
        "crypto_cap_pct": 8,
        "committee_factor": 0.65,
        "positive_blocks": 2,
        "negative_blocks": 1,
        "source": "weekly_physical",
        "job_id": "test-weekly",
    }
    core_weekly = {
        **weekly,
        "budget_mode": "validated",
        "cap_pct": None,
        "crypto_cap_pct": None,
    }
    weekly_funds = {"weekly_available_chf": 8, "weekly_min_gap_chf": 20}
    context = browser.new_context(
        viewport={"width": 1024, "height": 768}, locale="es-ES"
    )
    page = context.new_page()
    mode = ["portal"]
    writes = []
    reject_login = [True]
    page.on(
        "request",
        lambda r: (
            writes.append(r.url.split("/api/")[-1]) if r.method == "POST" else None
        ),
    )

    def control(route):
        path = route.request.url.split("/api/")[-1].split("?")[0]
        if path == "config":
            if mode[0] == "portal":
                return route.abort("connectionrefused")
            return route.fulfill(
                json={
                    "engine_connected": mode[0] != "hp",
                    "google_available": False,
                    "owner_exists": True,
                    "service_pending": False,
                }
            )
        if path == "login" and reject_login[0]:
            return route.abort("connectionreset")
        if path == "state":
            if mode[0] == "expired":
                return route.fulfill(status=401, json={"error": "Sesión caducada"})
            if mode[0] == "hp":
                return route.fulfill(status=503, json={"error": "fixture"})
            data = route.fetch().json()
            core = data.get("screen") or {}
            core["BTC"] = {
                **(core.get("BTC") or {}),
                "weekly_policy": core_weekly,
                "weekly_available_chf": 25.75,
                "weekly_min_gap_chf": 20,
            }
            data.update(
                screen=core,
                market_universe=coverage,
                universe_strategy={
                    "entry_calibration": admission,
                    "markets": {
                        market["market_key"]: {
                            "status": "limite_piloto_calibracion",
                            "weekly_policy": weekly,
                            "rejected": {
                                "size": 6,
                                "cost_or_edge": 3,
                                "signal_cost": 2,
                            },
                            **weekly_funds,
                        }
                    },
                },
            )
            return route.fulfill(json=data)
        if path == "markets":
            return route.fulfill(
                json={
                    "page": 1,
                    "pages": 1,
                    "coverage": coverage,
                    "rows": [market],
                    "classes": ["crypto"],
                    "matches": 1,
                    "by_status": {},
                    "total": 1,
                    "sources": {},
                    "total_evaluations": 1,
                    "batches": 1,
                }
            )
        return route.continue_()

    page.route("**/api/**", control)
    page.goto(origin + "/")
    expect(page.locator("#connect-status")).to_contain_text("No se puede contactar")
    expect(page.locator("#auth-submit")).to_be_disabled()
    mode[0] = "hp"
    page.locator("#connect-retry").click()
    expect(page.locator("#connect-status")).to_contain_text("motor del HP")
    mode[0] = "ok"
    expect(page.locator("#connect-panel")).to_be_hidden(timeout=15000)
    page.locator("#email").fill(credentials["email"])
    page.locator("#password").fill(credentials["password"])
    page.locator("#auth-submit").click()
    expect(page.locator("#access-msg")).to_contain_text("respuesta al formulario")
    page.locator("#connect-retry").click()
    expect(page.locator("#connect-panel")).to_be_hidden()
    assert writes == ["login"]
    reject_login[0] = False
    page.locator("#auth-submit").click()
    section = page.locator(".entry-calibration")
    expect(section).to_contain_text("límite del 1 %")
    expect(section).to_contain_text("salvo en rutas ya validadas")
    expect(section).to_contain_text("2 de 3 bloques consecutivos")
    page.locator('a[href="#mercados"]').first.click()
    expect(section).to_contain_text("sumando su posición en todas las plazas")
    expect(page.locator(".market-list")).to_contain_text("límite piloto conjunto")
    page.get_by_role("button", name="Ver PROBE en gate").click()
    expect(page.locator(".market-detail")).to_contain_text("límite piloto conjunto")
    budget = page.locator(".market-detail .weekly-budget")
    budget.locator("summary").click()
    expect(budget).to_contain_text("presupuesto adaptativo")
    expect(budget.locator("dd")).to_have_text(
        [
            "0 %",
            "5 %",
            "2 %",
            "8 %",
            re.compile(r"8[,.]00"),
            re.compile(r"0[,.]65 ×"),
            "2 / 1",
        ]
    )
    expect(budget).to_contain_text("trabajo físico de QPU")
    expect(budget).to_contain_text("La señal intradía se comprueba por separado")
    expect(budget).to_contain_text(re.compile(r"umbral de rebalanceo de 20[,.]00"))
    expect(budget).to_contain_text(
        "6 hipótesis por tamaño, saldo o mínimos y 5 por una señal insuficiente tras costes"
    )
    assert budget.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
    budget.screenshot(
        path=str(ROOT / ".tools/design-preview/presupuesto-semanal-tablet.png")
    )
    page.locator('a[href="#agentes"]').first.click()
    agent = page.locator('.agent-row[data-id="1"]')
    agent.locator(":scope > summary").click()
    core_budget = agent.locator(".weekly-budget").filter(has_text="BTC")
    core_budget.locator("summary").click()
    expect(core_budget).to_contain_text("presupuesto validado")
    expect(core_budget).to_contain_text(
        "puede usar el tamaño ordinario durante el piloto"
    )
    expect(core_budget).not_to_contain_text("por debajo del umbral")
    expect(core_budget.get_by_text("Sin cupo semanal", exact=True)).to_have_count(2)
    expect(core_budget.locator("dd")).to_contain_text([re.compile(r"25[,.]75")])
    page.locator('a[href="#mercados"]').first.click()
    admission.update(graduated=True, max_asset_pct=None)
    weekly_funds["weekly_available_chf"] = 0
    page.reload()
    expect(section).to_contain_text("Tamaño ordinario habilitado")
    page.get_by_role("button", name="Ver PROBE en gate").click()
    budget.locator("summary").click()
    expect(budget).to_contain_text(
        "El margen combinado para nuevas compras está agotado"
    )
    expect(budget).not_to_contain_text("por debajo del umbral")
    admission.clear()
    weekly.clear()
    core_weekly.clear()
    admission.update(buys_allowed=True)
    page.reload()
    expect(section).to_contain_text("Compras sujetas a los filtros")
    expect(section).not_to_contain_text("Piloto")
    page.get_by_role("button", name="Ver PROBE en gate").click()
    expect(page.locator(".market-detail .weekly-budget")).to_have_count(0)
    mode[0] = "hp"
    expect(page.locator("#message")).to_contain_text("motor del HP", timeout=16000)
    mode[0] = "expired"
    expect(page.locator("#access-msg")).to_contain_text(
        "sesión ha caducado", timeout=16000
    )
    assert writes == ["login", "login"], writes
    context.close()


def run():
    output = ROOT / ".tools/design-preview"
    output.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory() as work,
        make_server("127.0.0.1", 0, None, handler_class=Quiet) as server,
        sync_playwright() as pw,
    ):
        directory = Path(work)
        origin = f"http://127.0.0.1:{server.server_port}"
        config = Settings(origin)
        accounts = Accounts(directory / "identity.sqlite3", config)
        credentials = {
            "email": "owner-fixture@example.org",
            "password": secrets.token_urlsafe(27),
        }
        accounts.email_register(**credentials)
        registry = Registry(directory / "agents.sqlite3")
        engine = Engine(directory, registry)
        server.set_app(Application(config, accounts, engine, registry))
        Thread(target=server.serve_forever, daemon=True).start()
        private = directory / "morning-monitor" / FILE
        private.parent.mkdir()
        data = snapshot(time.time())
        private.write_text(json.dumps(data), encoding="utf-8")
        browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            for device, w, h in [
                ("pc", 1440, 1000),
                ("tablet", 1024, 768),
                ("tablet-vertical", 768, 1024),
            ]:
                context = browser.new_context(
                    viewport={"width": w, "height": h}, locale="es-ES"
                )
                login = context.request.post(
                    origin + "/api/login", data=credentials, headers={"Origin": origin}
                )
                assert login.ok, login.status
                page = context.new_page()
                for route in ("estadisticas", "resultados"):
                    page.goto(origin + "/#" + route)
                    panel = page.locator(".owner-performance")
                    expect(
                        panel.get_by_role(
                            "heading", name="Resultado del intervalo observado"
                        )
                    ).to_be_visible()
                    expect(
                        panel.get_by_text("17/18 activos", exact=False)
                    ).to_contain_text("carece de P/L emparejado")
                    expect(
                        panel.get_by_text("Último par completo", exact=False)
                    ).to_contain_text("18/18")
                    expect(
                        panel.get_by_text("P/L con esa comisión", exact=True)
                    ).to_be_visible()
                    expect(
                        panel.get_by_text(
                            "Cartera operada · Volumen insuficiente en 4 puntas"
                        )
                    ).to_be_visible()
                    expect(
                        panel.get_by_text(
                            "Efectivo neto estimado al liquidar", exact=False
                        )
                    ).to_have_count(1)
                    assert panel.evaluate(
                        "(p) => p.scrollWidth <= p.clientWidth + 1 && p.getBoundingClientRect().right <= innerWidth+1"
                    )
                    if route == "estadisticas":
                        panel.screenshot(path=str(output / f"rendimiento-{device}.png"))
                context.close()
            page = browser.new_page(viewport={"width": 1024, "height": 768})
            assert page.context.request.post(
                origin + "/api/login", data=credentials, headers={"Origin": origin}
            ).ok
            data["asof_epoch"] -= 500
            data["pair"].pop("liquidity")
            data["fees"].update(
                covered=3, scenario_pnl_cents=None, scenario_fee_cents=None
            )
            private.write_text(json.dumps(data), encoding="utf-8")
            page.goto(origin + "/#estadisticas")
            panel = page.locator(".owner-performance")
            expect(panel.get_by_text("Informe desactualizado")).to_be_visible()
            expect(
                panel.get_by_text("Sin lectura de profundidad", exact=False)
            ).to_be_visible()
            expect(panel.get_by_text("3/6 recibos", exact=False)).to_be_visible()
            expect(panel.get_by_text("P/L con esa comisión", exact=True)).to_have_count(
                0
            )
            private.unlink()
            page.reload()
            expect(
                panel.get_by_text("Todavía no hay un intervalo", exact=False)
            ).to_be_visible()
            verify_pilot_and_recovery(browser, origin, credentials)
        finally:
            browser.close()
            server.shutdown()
    print(
        "Dos vistas verificadas en PC y tablet en ambas orientaciones; seis lecturas, corte parcial, ausente y antiguo. Capturas:",
        output,
    )


if __name__ == "__main__":
    run()
