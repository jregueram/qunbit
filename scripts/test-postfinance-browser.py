"""End-to-end mobile browser exercise of local XML parsing and the encrypted personal book."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from playwright.sync_api import expect, sync_playwright

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from backend.personal_finance import PersonalFinance


def fixture_iban(iid):
    bban=iid+"000000001234"
    return "CH"+str(98-int(bban+"121700")%97).zfill(2)+bban


def document(iban, closing="2025-03-05", currency="CHF", bank="POFICHBEXXX"):
    return f"""<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"><BkToCstmrStmt><Stmt><Id>sample</Id>
    <Acct><Id><IBAN>{iban}</IBAN></Id><Ccy>CHF</Ccy><Svcr><FinInstnId><BICFI>{bank}</BICFI></FinInstnId></Svcr></Acct>
    <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="{currency}">189.98</Amt>
    <CdtDbtInd>DBIT</CdtDbtInd><Dt><Dt>{closing}</Dt></Dt></Bal></Stmt></BkToCstmrStmt></Document>"""


class PostFinanceBrowser(unittest.TestCase):
    def test_extract_never_uploaded_and_latest_balance_visible_after_reopen(self):
        with tempfile.TemporaryDirectory() as temp,sync_playwright() as pw:
            book=PersonalFinance(Path(temp))
            sent=[]
            iban=fixture_iban("09000")
            browser=pw.chromium.launch(channel="msedge",headless=True)

            try:
                page=browser.new_page(viewport={"width":390,"height":844})
                def route(r):
                    from urllib.parse import urlsplit, parse_qs
                    url=urlsplit(r.request.url)
                    if url.path=="/personal-finance":
                        if r.request.method=="POST":
                            body=r.request.post_data_json
                            sent.append(body)
                            return r.fulfill(json=book.apply("fixture",body))
                        return r.fulfill(json=book.summary("fixture",parse_qs(url.query)["month"][0]))
                    if url.path in ("/personal.js","/views.js"):
                        return r.fulfill(path=ROOT/"dashboard"/url.path[1:])
                    return r.fulfill(content_type="text/html",body="""<html lang="es"><meta charset="utf-8"><div id="view"></div><script src="/views.js"></script><script src="/personal.js"></script><script>PersonalFinance.mount(document.querySelector('#view'),'finanzas',async (path,body) => (await fetch('/'+path,body?{method:'POST',body:JSON.stringify(body)}:{})).json());</script></html>""")
                page.route("https://ui.test/**", route)
                page.goto("https://ui.test/")
                page.get_by_role("button",name="Cuentas",exact=True).click()
                file=page.get_by_label("Extracto camt.053")
                send=page.get_by_role("button",name="Importar saldo de cierre")
                def select(raw):
                    file.set_input_files(dict(name="fixture.xml",mimeType="application/xml",buffer=raw.encode()))
                for raw,expected in ((document(fixture_iban("02300")),"pertenecer"),(document("CH00"+iban[4:]),"dígitos"),
                        (document(iban,bank="UBSWCHZH80A"),"entidad"),(document(iban,currency="EUR"),"divisa"),
                        (document(iban,closing="2025-02-31"),"fecha")):
                    select(raw)
                    expect(page.get_by_role("status").filter(has_text=expected)).to_be_visible()
                    expect(send).to_be_disabled()
                    self.assertFalse(sent)
                for _ in range(2):
                    select(document(iban))
                    expect(send).to_be_enabled()
                    send.click()
                    expect(page.get_by_text("PostFinance · 1234 · Extracto PostFinance del 2025-03-05",exact=True)).to_be_visible()
                page.reload()
                page.get_by_role("button",name="Cuentas",exact=True).click()
                expect(page.get_by_text("PostFinance · 1234 · Extracto PostFinance del 2025-03-05",exact=True)).to_be_visible()
                self.assertEqual(len(sent),2)
                self.assertEqual(sent[0],sent[1])
                self.assertEqual(sent[0]["amount"],"-189.98")
                self.assertNotIn(iban,json.dumps(sent))
                self.assertNotIn("<Document",json.dumps(sent))
                self.assertEqual(len(book.summary("fixture","2025-03")["accounts"]),1)
            finally:
                browser.close()

if __name__=="__main__":
    unittest.main()
