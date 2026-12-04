"""Verify Qunbit's statistics route in Edge, with isolated in-memory API fixtures."""

import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"
OUT = ROOT / ".tools/design-preview"


def verify():
    state = {
        "balances": [], "orders": [], "equity_chf": 10_000,
        "aggregate_risk": {"non_chf_chf": 2500, "max_non_chf_pct": 40,
                           "spendable_chf": 1500, "session_drawdown_limit_pct": 2,
                           "session_day_utc": "2026-12-03", "stopped_at": "2026-12-03T04:30:00Z"},
    }
    active = {
        "status": "observando", "hardware_status": "queued", "weekly_targets": [.1, 0, .3],
        "week_end": "2026-12-03T00:00:00Z", "observed_at": "2026-12-03T04:00:00Z",
        "execution_due": "2026-12-10T04:00:00Z", "completed_reviews": 0,
        "weekly_equity_chf": {k: 10_000 for k in ("hybrid", "classical_exact", "trend", "passive")},
    }
    fixture = {
        "config": {}, "me": {"username": "prueba-local"}, "state": state,
        "stats": {"equity": [{"at": "2026-12-03T00:00:00Z", "value_chf": 10_000}],
                  "allocation": [{"asset":"CHF", "value_chf":10_000}],
                  "activity": [{"asset":"BTC", "buys":0, "sells":0}], "cycles": 1, "fills": 0,
                  "pnl_chf": 0, "fees_chf": 0}, "agents": [], "watch": [],
    }
    OUT.mkdir(parents=True, exist_ok=True)

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "qunbit.test" or route.request.method != "GET":
            return route.abort()
        if url.path.startswith("/api/"):
            return route.fulfill(json=fixture[url.path.removeprefix("/api/")])
        filename = url.path.removeprefix("/") or "index.html"
        file = DASHBOARD / filename
        if file.parent != DASHBOARD or not file.is_file():
            return route.fulfill(status=404, body="")
        return route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0])

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page(locale="es-CH")
            page.route("**/*", serve)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            url = "https://qunbit.test/#estadisticas"
            page.goto(url)
            panel = page.locator(".weekly-study")
            expect(panel).to_contain_text("Esperando la primera observación")
            state["diversified_study"] = active
            page.reload()
            expect(panel).to_contain_text("Propuesta en cola local")
            expect(panel).not_to_contain_text("Dictamen físico registrado")
            expect(panel.locator(".metric-val")).to_have_count(4)
            expect(panel.locator(".positive,.negative")).to_have_count(0)
            expect(page.locator(".owner-risk")).to_contain_text("Compras suspendidas")
            expect(page.locator(".owner-risk")).to_contain_text("25")
            expect(page.locator("#view canvas")).to_have_count(3)

            for width, height in [(1440, 900), (1280, 800), (1024, 640), (390, 844)]:
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("document.fonts.ready")
                panel.scroll_into_view_if_needed()
                violations = page.evaluate("""() => {
                    const problems = [];
                    if (document.documentElement.scrollWidth > innerWidth) problems.push('viewport');
                    for (const selector of ['.study-values','.study-readings','.risk-readings']) {
                        const container = document.querySelector(selector);
                        const items = [...container.children].map(c => c.getBoundingClientRect());
                        items.forEach((rect,i) => {
                            if (rect.left < -1 || rect.right > innerWidth+1) problems.push(selector+' outside');
                            if (items.slice(i+1).some(other =>
                                Math.min(rect.right,other.right) > Math.max(rect.left,other.left)+1
                                && Math.min(rect.bottom,other.bottom) > Math.max(rect.top,other.top)+1))
                                problems.push(selector+' overlap');
                        });
                    }
                    return problems;
                }""")
                assert not violations, (width, violations)
                panel.screenshot(path=str(OUT / f"estadisticas-estudio-{width}.png"))

            active.update(hardware_status="pending", job_id="trabajo-local-de-prueba")
            page.reload()
            expect(panel).to_contain_text("Trabajo en IBM pendiente de resultado")
            expect(panel).not_to_contain_text("Pesos del dictamen")
            active.update(hardware_status="decision_fisica_fijada", hardware_weights=[0, 0, 0])
            page.reload()
            expect(panel).to_contain_text("Dictamen físico registrado")
            row = panel.locator(".study-readings > div").filter(has_text="Pesos del dictamen registrado")
            assert row.inner_text().count("0") == 3
            active.update(hardware_status="accepted", job_id=None)
            page.reload()
            expect(panel).to_contain_text("Sin dictamen físico verificable")
            expect(panel).not_to_contain_text("Pesos del dictamen registrado")
            assert not errors, errors
        finally:
            browser.close()


if __name__ == "__main__":
    verify()
    print("Estadísticas verificadas en Edge a 1440, 1280, 1024 y 390 px.")
