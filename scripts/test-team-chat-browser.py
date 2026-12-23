"""Edge regression against dashboard assets and a fully synthetic, offline API."""

from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Run with Qunbit's Python and its separately provisioned browser test tools.
sys.path.append(str(ROOT / ".tools" / "browser-test" / "Lib" / "site-packages"))
from playwright.sync_api import sync_playwright, expect
from agents.registry import Registry
from paper_trading.v2_engine import Engine
from tests.test_v2_engine import Frames


def turns(start):
    return [
        dict(id=str(n), role=role, text=f"{role}-{n} " + "Lectura de prueba. " * 4,
             model="gpt-oss:20b" if n % 2 else "qwen3.5:4b", source="hp", at=n)
        for n in range(start, start + 50) for role in ("user", "assistant")
    ]


def check_capital_layout(page):
    """Long agent activity must not stretch the balance or trap the next card below it."""
    measure = """() => {
      const board = document.querySelector('#priority-panels');
      const [balance, chat, compute, analysis] = ['.capital-sheet','#qwen-widget','.compute-share','.priority-analysis']
        .map(sel => board.querySelector(sel).getBoundingClientRect());
      // P&L notes and the equity plot now follow the metrics. Measure the last
      // visible content edge, so only genuinely blank space counts as unused.
      const sheet = board.querySelector('.capital-sheet');
      const contentBottom = Math.max(...Array.from(sheet.children)
        .filter(el => el.getClientRects().length)
        .map(el => el.getBoundingClientRect().bottom));
      const padding = parseFloat(getComputedStyle(board.querySelector('.capital-sheet')).paddingBottom);
      return { width: innerWidth, balance: Math.round(balance.height), chat: Math.round(chat.height),
        unused: Math.round(balance.bottom-contentBottom-padding), gap: Math.round(compute.top-balance.bottom),
        gapBelowChat: Math.round(compute.top-chat.bottom), analysisGap: Math.round(analysis.top-compute.bottom),
        shareIsBelowBalance: Math.abs(balance.left-compute.left)<2, parallel: chat.left>=balance.right,
        overflow: document.documentElement.scrollWidth-innerWidth };
    }"""
    original = page.viewport_size.copy()
    for width,height in [(1280,800),(1152,673),(1024,650),(800,1040),(390,844)]:
        page.set_viewport_size({"width":width,"height":height})
        page.evaluate("document.fonts.ready")
        # Force a layout after the resize before comparing positions.
        result = page.evaluate(measure)
        print("Patrimonio", result, flush=True)
        assert result["overflow"] <= 1 and result["unused"] <= 3, result
        if width > 760:
            assert result["parallel"] and result["shareIsBelowBalance"], result
            assert 10 <= result["gap"] <= 25 and 10 <= result["analysisGap"] <= 25, result
            assert result["chat"] >= result["balance"] + 120, result
        else:
            assert not result["parallel"] and 10 <= result["gapBelowChat"] <= 25, result
    page.set_viewport_size(original)


def check(browser, route_name, state, stats, personal):
    version = [0]
    errors = []
    with browser.new_context(viewport={"width": 1000, "height": 800},
                             locale="es-ES", service_workers="block") as context:
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))

        def fixture(route):
            address = urlsplit(route.request.url)
            if address.netloc != "qunbit.test":
                return route.abort()
            key = address.path
            if not key.startswith("/api/"):
                asset = ROOT / "dashboard" / (key.strip("/") or "index.html")
                return route.fulfill(path=asset) if asset.is_file() else route.abort()
            data = {
                "config": {"engine_connected": True, "mode": "paper"},
                "me": {"email": "reader@example.test"},
                "state": dict(state, qwen_chat_revision=version[0], qwen_decision_revision=1),
                "stats": stats, "agents": [], "watch": [],
                "personal-finance": personal,
                "markets": {"items": [], "total": 0},
            }.get(key[5:], {})
            if key == "/api/qwen":
                data = {"items": [], "devices": [], "audit": {}, "rules": [], "jobs": [],
                        "proposals": [], "decisions": [], "recent": [], "busy": False,
                        "unavailable_turns": 3, "chat": turns(version[0])}
                if (route.request.post_data_json or {}).get("action") == "activity":
                    items = [dict(id=str(i), at=1700000000-i, kind="paper",
                                  title="Revisión de prueba", detail="Actividad de la cartera simulada. " * 12)
                             for i in range(26)]
                    data.update(items=items, latest_trade=items[0], latest_trades=items[:6])
            return route.fulfill(json=data)

        context.route("**/*", fixture)
        page.goto("https://qunbit.test/#" + route_name)
        log = page.locator("#qwen-widget [role=log]")
        composer = page.locator("#qwen-widget .qwen-compose input").first
        try:
            expect(log.locator("article")).to_have_count(100, timeout=15000)
        except AssertionError:
            print(route_name, "render errors:", errors, "view:", page.locator("#view").inner_text()[:500], flush=True)
            raise
        expect(page.get_by_text("Los mensajes originales se conservan.", exact=False)).to_be_visible()
        expect(log.locator("article").nth(1).locator("strong")).to_have_text("qwen3.5:4b")
        expect(log.locator("article").nth(3).locator("strong")).to_have_text("gpt-oss:20b")
        if route_name == "resumen":
            expect(page.locator(".qwen-latest-trade")).to_be_visible()
            check_capital_layout(page)
        composer.fill("borrador de prueba")
        composer.evaluate("(e) => e.setSelectionRange(2, 8)")
        log.evaluate("""c => {
            c.scrollTop = c.scrollHeight * .42;
            window.scrollTo(0, Math.max(0, window.scrollY + c.getBoundingClientRect().top - 90));
        }""")
        measure = """c => {
            const top = c.getBoundingClientRect().top;
            const el = [...c.children].find(e=>e.getBoundingClientRect().bottom > top+2);
            const f = document.querySelector('#qwen-widget .qwen-compose input');
            return {text: el?.querySelector('p')?.textContent, offset: el?.getBoundingClientRect().top-top,
                    page: window.scrollY, focus: document.activeElement === f,
                    selection:[f.selectionStart, f.selectionEnd], draft:f.value,
                    end:c.scrollHeight-c.clientHeight-c.scrollTop};
        }"""
        before = log.evaluate(measure)
        page.evaluate("dispatchEvent(new Event('online'))")
        page.wait_for_timeout(350)
        at_idle = log.evaluate(measure)
        assert before["text"] == at_idle["text"] and abs(before["offset"] - at_idle["offset"]) < 2, (route_name, "idle", before, at_idle)
        assert at_idle["focus"] and at_idle["selection"] == [2, 8], (route_name, "focus/selection", at_idle)
        assert at_idle["draft"] == "borrador de prueba" and abs(before["page"] - at_idle["page"]) < 2
        version[0] += 1
        page.evaluate("dispatchEvent(new Event('online'))")
        expect(log.locator("article").last).to_contain_text("assistant-50", timeout=8000)
        after = log.evaluate(measure)
        print(route_name, "reading", before, "after update", after, "errors", errors, flush=True)
        assert before["text"] == after["text"] and abs(before["offset"] - after["offset"]) < 2, (route_name, "reader anchor")
        assert after["focus"] and after["selection"] == [2, 8] and abs(before["page"] - after["page"]) < 2
        log.evaluate("c=>c.scrollTop=c.scrollHeight")
        version[0] += 1
        page.evaluate("dispatchEvent(new Event('online'))")
        expect(log.locator("article").last).to_contain_text("assistant-51", timeout=8000)
        assert log.evaluate(measure)["end"] < 3, (route_name, "follow newest")
        assert not errors, errors
        print(route_name, "PASS", flush=True)


def main():
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        registry = Registry(Path(folder)/"agents.sqlite3", quantum_profile="local_research")
        try:
            books = Frames()
            engine = Engine(folder, registry, feed=books, clock=lambda: books.now)
            engine.step()
            state, stats = engine.state(), engine.stats()
        finally:
            registry.close()
        from backend.personal_api import serve
        personal = serve(folder, "test", "GET", {}, {})
        with pw.chromium.launch(channel="msedge", headless=True) as browser:
            for route in sys.argv[1:] or ("resumen", "inicio"):
                check(browser, route, state, stats, personal)


if __name__ == "__main__":
    main()
