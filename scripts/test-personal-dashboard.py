"""Exercise the personal-finance screens with isolated, labelled fixture data."""
import os
import tempfile
from urllib.parse import urlsplit, parse_qs
import sys
import unittest
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "dashboard"

class FinanceViewTest(unittest.TestCase):
    def test_mobile_account_transfer_and_session_cleanup(self):
        sys.path.insert(0, os.environ.get("QUNBIT_TEST_BACKEND",str(ROOT)))
        from backend.personal_api import serve
        from backend.personal_finance import FinanceError
        db = tempfile.TemporaryDirectory()
        self.addCleanup(db.cleanup)
        import sqlite3,time
        from datetime import date
        from contextlib import closing
        with closing(sqlite3.connect(Path(db.name)/"personal-reference-rates.sqlite3")) as rates,rates:
            rates.execute("CREATE TABLE quotes(day TEXT,currency TEXT,rate TEXT,PRIMARY KEY(day,currency))")
            rates.execute("CREATE TABLE fetch(id INTEGER PRIMARY KEY,checked REAL,error TEXT)")
            rates.execute("INSERT INTO fetch VALUES(1,?,NULL)",(time.time(),))
            rates.executemany("INSERT INTO quotes VALUES(?,?,?)",[(date.today().isoformat(),c,r) for c,r in
                (("EUR","1"),("CHF","0.8"),("USD","1.2"))])
        sent = []
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True)

            try:
                page = browser.new_page(viewport={"width":390,"height":844})
                def route(req):
                    name = req.request.url.split("/")[-1].split("?")[0]
                    if name.startswith("personal-finance"):
                        body=req.request.post_data_json if req.request.method=="POST" else {}
                        if body: sent.append(body)
                        args={k:v[0] for k,v in parse_qs(urlsplit(req.request.url).query).items()}
                        try:
                            result=serve(db.name,"test-owner",req.request.method,args,body)
                            return req.fulfill(json=result)
                        except FinanceError as exc:
                            return req.fulfill(status=400,json={"error":str(exc)})
                    if name in {"personal.js","views.js","personal.css","style.css"}:
                        return req.fulfill(path=ASSETS/name)
                    return req.fulfill(content_type="text/html",body="""<html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/style.css"><link rel="stylesheet" href="/personal.css"><div id="view"></div><script src="/views.js"></script><script src="/personal.js"></script></html>""")
                page.route("https://ui.test/**", route)
                page.goto("https://ui.test/")
                page.evaluate("""() => {
                    window.getData=async(p,b) => {const res=await fetch('/'+p,b ? {method:'POST',body:JSON.stringify(b)} : {});const data=await res.json(); if(!res.ok)throw Error(data.error);return data;};
                    window.show=(r)=>PersonalFinance.mount(document.querySelector('#view'),r,window.getData);
                    show('finanzas');
                }""")
                expect(page.get_by_role("heading",name="Movimientos recientes")).to_be_visible()
                expect(page.get_by_role("heading",name="Vencimientos del mes")).to_be_visible()
                page.get_by_role("button",name="Cuentas",exact=True).click()
                for name in ("Caja","Banco"):
                    page.get_by_label("Nombre de la cuenta").fill(name)
                    page.get_by_label("Divisa",exact=True).select_option("CHF")
                    page.get_by_label("Saldo inicial").fill("250.01")
                    page.get_by_role("button",name="Guardar").click()
                    expect(page.get_by_text(name,exact=True)).to_be_visible()
                page.get_by_role("button",name="Movimientos",exact=True).click()
                page.get_by_role("button",name="⇄ Transferencia",exact=True).click()
                page.get_by_label("Cuenta de destino").select_option(value=sent[1]["id"])
                page.get_by_label("Importe",exact=True).fill("12.34")
                page.get_by_label("Importe recibido en destino").fill("12.34")
                page.locator("form").filter(has=page.get_by_label("Importe",exact=True)).get_by_role("button",name="Guardar").click()
                expect(page.get_by_role("heading",name="Movimientos del mes").locator("..")).to_contain_text("12,34")
                self.assertEqual(sent[-1]["amount"],"12.34")
                self.assertNotEqual(sent[-1]["destination"],sent[-1]["account"])
                self.assertGreater(len(sent[-1]["id"]),7)
                page.get_by_role("button",name="Facturas",exact=True).click()
                expect(page.get_by_label("Proveedor o concepto")).not_to_be_visible()
                page.get_by_text("Registrar factura",exact=True).click()
                page.get_by_label("Proveedor o concepto").fill("Factura prueba agua")
                page.get_by_label("Importe",exact=True).fill("22.75")
                page.get_by_role("button",name="Guardar",exact=True).click()
                expect(page.get_by_text("Factura prueba agua",exact=True).first).to_be_visible()
                page.get_by_role("button",name="Este mes",exact=True).click()
                expect(page.locator(".fi-month-agenda")).to_contain_text("Factura prueba agua")
                expect(page.locator(".fi-month-agenda")).to_contain_text("22,75")
                expect(page.get_by_role("heading",name="Movimientos recientes").locator("..")).to_contain_text("Transferencia")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.get_by_label("Planificación",exact=True).select_option("trip")
                expect(page.get_by_role("heading",name="Viajes",exact=True)).to_be_visible()
                page.evaluate("show('inicio')")
                expect(page.get_by_role("heading",name="Patrimonio personal")).to_be_visible()
                expect(page.locator(".fi-value")).to_contain_text("500,02")
                hero=page.locator(".fi-personal-wealth")
                expect(hero.locator(".fi-equivalents")).to_contain_text("625,02")
                expect(hero.locator(".fi-equivalents")).to_contain_text("750,03")
                expect(hero).to_contain_text("BCE · "+date.today().isoformat())
                page.set_viewport_size({"width":1100,"height":800})
                page.locator(".fi-advisor").evaluate("el=>el.style.minHeight='900px'")
                self.assertLess(hero.bounding_box()["height"],350)
                page.set_viewport_size({"width":390,"height":844})
                page.evaluate("show('asesor')")
                page.get_by_label("¿Qué quieres saber?").fill("¿Cuánto queda disponible?")
                page.get_by_role("button",name="Consultar").click()
                expect(page.locator(".fi-advisor [aria-live]")).not_to_be_empty()
                page.evaluate("show('mas')")
                expect(page.get_by_role("heading",name="Perfil financiero")).to_be_visible()
                page.get_by_label("Presupuesto superado").uncheck()
                page.get_by_role("button",name="Guardar avisos").click()
                expect(page.get_by_text("Avisos guardados.")).to_be_visible()
                page.evaluate("show('inicio')")
                expect(page.get_by_role("heading",name="Patrimonio personal")).to_be_visible()
                page.evaluate("show('mas')")
                expect(page.get_by_label("Presupuesto superado")).not_to_be_checked()
                exported=serve(db.name,"test-owner","POST",{},{"action":"export"})
                self.assertTrue(any(r["type"]=="alert_preferences" and r["record"]["budget"] is False for r in exported["records"]))
                page.evaluate("show('finanzas')")
                page.get_by_role("button",name="Este mes",exact=True).click()
                for label, amount in (("− Gasto o compra","3.25"),("+ Ingreso","10.00")):
                    page.get_by_role("button",name=label,exact=True).click()
                    form=page.locator("form").filter(has=page.get_by_label("Importe",exact=True))
                    form.get_by_label("Importe",exact=True).fill(amount)
                    form.get_by_label("Concepto",exact=True).fill(label)
                    form.get_by_role("button",name="Guardar").click()
                    expect(page.get_by_role("heading",name="Movimientos del mes").locator("..")).to_contain_text(label)
                    page.get_by_role("button",name="Este mes",exact=True).click()
                expect(page.locator(".fi-flow-chart")).to_contain_text("6,75")
                expect(page.locator(".fi-flow-chart .expense")).to_contain_text("3,25")
                breakdown=page.locator(".fi-category-breakdown")
                chip=breakdown.locator("summary").filter(has_text="3,25").first
                expect(chip).to_be_visible()
                chip.click()
                expect(breakdown.locator("details[open]")).to_contain_text("Caja")
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

                page.get_by_role("button",name="Movimientos",exact=True).click()
                feed=page.locator(".fi-transaction-feed")
                feed.get_by_label("Buscar movimiento").fill("3,25")
                expect(feed.locator(".fi-move")).to_have_count(1)
                feed.locator(".fi-move summary").click()
                expect(feed.locator(".fi-move")).to_contain_text("Comisión")
                feed.get_by_label("Tipo",exact=True).select_option("income")
                expect(feed).to_contain_text("Ningún movimiento")
                feed.get_by_label("Buscar movimiento").fill("")
                expect(feed.locator(".fi-move")).to_have_count(1)
                expect(feed.locator(".fi-move summary")).to_contain_text("10,00")
                page.evaluate("PersonalFinance.clear();document.querySelector('#view').replaceChildren()")
                expect(page.locator("#view")).to_be_empty()
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            finally:
                browser.close()

if __name__ == "__main__":
    unittest.main()
