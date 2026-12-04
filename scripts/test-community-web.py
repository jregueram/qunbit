"""Navegación de dos perfiles Edge en PC y tablet, con cartera y precios de prueba."""

import io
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
from wsgiref.simple_server import WSGIRequestHandler, make_server

from PIL import Image
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agents.registry import Registry
from backend.identity import Accounts, Settings
from backend.server import Application
from paper_trading.v2_engine import Engine
from paper_trading.v2_market import Book
from paper_trading.v2_stream import WS_SOURCE


class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


def quote(engine, bid, ask):
    now = time.time()
    book = Book(Decimal(bid), Decimal(ask), Decimal(1000), Decimal(1000), now, now, now)
    with closing(sqlite3.connect(engine.db)) as db, db:
        db.execute(
            "INSERT INTO cycles(at,source,books,equity,decisions,duration_ms) VALUES(?,?,?,1000000,'{}',1)",
            (now, WS_SOURCE, json.dumps({"BTC": book.record()})),
        )


def signup(page, origin, nickname, password):
    page.goto(origin)
    page.get_by_role("link", name="Comunidad de inversores").filter(
        visible=True
    ).click()
    page.get_by_role("button", name="Crear perfil", exact=True).click()
    page.get_by_label("Correo electrónico").fill(nickname + "@example.org")
    page.get_by_label("Alias público").fill("@" + nickname)
    page.get_by_label("Contraseña").fill(password)
    page.get_by_role("button", name="Crear mi perfil").click()
    expect(page.locator("#menu-member")).to_have_text("@" + nickname)
    expect(page.locator("#posts")).to_be_visible()


def run():
    output = ROOT / ".tools/design-preview"
    output.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory() as temp,
        make_server("127.0.0.1", 0, None, handler_class=Quiet) as server,
        sync_playwright() as pw,
    ):
        origin = f"http://127.0.0.1:{server.server_port}"
        data = Path(temp)
        settings = Settings(origin)
        accounts = Accounts(data / "identity.sqlite3", settings)
        password = secrets.token_urlsafe(27)
        accounts.email_register("owner@example.org", password)
        roles = Registry(data / "agents.sqlite3")
        engine = Engine(data, roles)
        server.set_app(Application(settings, accounts, engine, roles))
        Thread(target=server.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(channel="msedge", headless=True)
        errors = []
        try:
            pc = browser.new_context(
                viewport={"width": 1366, "height": 920}, locale="es-ES"
            )
            tab = browser.new_context(
                viewport={"width": 980, "height": 740},
                device_scale_factor=1,
                has_touch=True,
                is_mobile=True,
                locale="es-ES",
            )
            alice, bob = pc.new_page(), tab.new_page()
            for page in [alice, bob]:
                page.on("pageerror", lambda error: errors.append(str(error)))
            alice.goto(origin + "/community.html")
            alice.screenshot(path=output / "community-access.png")
            signup(alice, origin, "alicia", password)
            signup(bob, origin, "bruno", password)
            bob.get_by_role("button", name="Publicar", exact=True).click()
            bob.get_by_label("Tu publicación").fill("Seguimiento del libro BTC/CHF")
            raw = io.BytesIO()
            Image.effect_noise((480, 320), 40).convert("RGB").save(raw, "PNG")
            with bob.expect_file_chooser() as picker:
                bob.get_by_label("Fotografía", exact=True).click()
            picker.value.set_files(
                {
                    "name": "mercado.png",
                    "mimeType": "image/png",
                    "buffer": raw.getvalue(),
                }
            )
            expect(bob.get_by_alt_text("Foto seleccionada")).to_be_visible()
            bob.get_by_role("button", name="Publicar foto").click()
            expect(bob.locator(".post-copy")).to_have_text(
                "Seguimiento del libro BTC/CHF"
            )
            alice.get_by_role("button", name="Actualizar").click()
            expect(alice.locator(".post-copy")).to_have_text(
                "Seguimiento del libro BTC/CHF"
            )
            love = alice.get_by_role("button", name="Me gusta", exact=False)
            love.click()
            expect(love).to_have_attribute("aria-pressed", "true")
            bob.get_by_role("button", name="Actualizar").click()
            expect(bob.locator(".like")).to_contain_text("1")
            expect(bob.locator(".like")).to_have_attribute("aria-pressed", "false")
            bob.screenshot(path=output / "community-tablet.png", full_page=True)
            alice.get_by_label("Buscar por alias").fill("@alicia")
            alice.get_by_role("button", name="Buscar", exact=True).click()
            expect(alice.locator("#posts")).to_contain_text(
                "Todavía no hay publicaciones de @alicia."
            )
            alice.get_by_role("button", name="Ver todas").click()
            expect(alice.locator(".post-photo")).to_be_visible()
            quote(engine, "10", "10")
            alice.get_by_role("button", name="Liga de inversores", exact=True).click()
            alice.get_by_label("Porcentaje objetivo de la cartera").fill("100")
            alice.get_by_role("button", name="Aplicar asignación").click()
            expect(alice.locator("#fills")).to_contain_text("9.99 BTC")
            quote(engine, "11", "12")
            bob.get_by_role("button", name="Liga de inversores", exact=True).click()
            bob.get_by_role("button", name="Actualizar").click()
            expect(bob.locator("#board tr").first).to_contain_text("@alicia")
            expect(bob.locator("#board tr").first).to_contain_text("+9,89")
            expect(bob.locator("#own-cash")).to_contain_text("100,00")
            expect(bob.locator("#fills")).to_contain_text(
                "Todavía no has realizado operaciones"
            )
            bob.screenshot(path=output / "community-league.png", full_page=True)
            bob.set_viewport_size({"width": 390, "height": 820})
            assert bob.evaluate(
                "document.documentElement.scrollWidth <= window.innerWidth"
            )
            assert bob.request.get(origin + "/api/state").status == 401
            alice.goto(origin)
            alice.locator("#email").fill("owner@example.org")
            alice.locator("#password").fill(password)
            alice.locator("#auth-submit").click()
            expect(alice.locator("#title")).to_have_text("Visión general")
            alice.locator("#terminal").get_by_role(
                "link", name="Comunidad de inversores"
            ).click()
            expect(alice.locator("#menu-member")).to_have_text("@alicia")
            alice.get_by_role("button", name="Salir", exact=True).click()
            expect(alice.locator("#gate")).to_be_visible()
            assert alice.request.get(origin + "/api/me").status == 200
            alice.get_by_label("Correo electrónico").fill("alicia@example.org")
            alice.get_by_label("Contraseña").fill(password)
            alice.get_by_role("button", name="Entrar en la comunidad").click()
            expect(alice.locator("#menu-member")).to_have_text("@alicia")
            assert not errors, errors
            print(
                "PC y tablet: alta y acceso, foto elegida, feed por alias, me gusta, clasificación +9,89 %, aislamiento y retorno al terminal."
            )
        finally:
            browser.close()
            server.shutdown()


if __name__ == "__main__":
    run()
