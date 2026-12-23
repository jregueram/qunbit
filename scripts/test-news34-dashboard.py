"""Render the news watchlist offline, without server, wallet or browser profile."""

from html import escape
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
PAGE = r"""<!doctype html><html lang="es"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline' file:; style-src file: 'unsafe-inline'; font-src file:">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="@ROOT@/style.css">
<link rel="stylesheet" href="@ROOT@/personal.css">
<main id="main" data-domain="paper"></main>
<script src="@ROOT@/views.js"></script>
<script>
try {
  const assert = (ok, why) => { if (!ok) throw Error(why); };
  assert(window.innerWidth === @WIDTH@, "ancho inesperado " + window.innerWidth);
  const main = document.querySelector("main");
  const when = "2026-12-22T13:01:18+00:00";
  const story = {title:"Restricciones a la exportación de chips",source:"BBC Mundo",published_at:when,
    symbols34:["NVDA","NVDA",null,"<em>ticker</em>"],url:"https://www.bbc.com/mundo/articles/example"};
  const item = {symbol:"NVDA",kind:"Acción USD",event:"Regulación",state:"Vigilar",
    sources:3,independent:2,published_at:when,review_price:134.78,price_at:when,
    horizon:"20 y 60 sesiones",observations:0,affordable:false,market_open:false,
    reason:"La empresa aparece en dos medios independientes.",
    without:"Sin seguimiento",with_news:"Priorizar revisión",
    links:[{source:"Suplantación",url:"https://example.org/noticias"}]};
  const news = {version:"news34.1",checked:1797980000,execution_authority:false,items:[item]};
  const render = (opportunities34,items=[story]) => {
    main.replaceChildren(UI.newsView({items,opportunities34}));
    return main.querySelector(".news-opportunities");
  };
  const fits = (el) => el.clientWidth > 0 && el.scrollWidth <= el.clientWidth+1;
  for (const stale of [undefined,null,{}, {...news,version:"otra"}, {...news,execution_authority:true},
      {...news,execution_authority:null}, {...news,items:42}]) {
    assert(!render(stale), "panel sin contrato de solo lectura");
    assert(main.querySelector(".news-lead a")?.textContent === story.title, "se pierde la noticia");
  }
  assert(render({...news,items:[]},[]).innerText.includes("Sin activos"),"sin casos");
  for (const theme of ["light","dark"]) {
    document.documentElement.dataset.theme = theme;
    const box = render(news), row = box.querySelector("details"), summary = row.querySelector("summary");
    assert(box.getAttribute("aria-label")==="Noticias y posibles compras" &&
      box.innerText.includes("En prueba · Sin órdenes") && box.innerText.includes("Revisión"),"estado");
    assert(main.querySelector(".story-symbols")?.textContent==="NVDA","ticker inseguro o duplicado");
    assert(box.compareDocumentPosition(main.querySelector(".news-lead")) & Node.DOCUMENT_POSITION_FOLLOWING,
      "el panel debe ir antes de los titulares");
    assert(!row.open && summary.innerText.includes("NVDA") && summary.innerText.includes("Vigilar") &&
      summary.innerText.includes("Regulación"),"resumen");
    assert(fits(box) && fits(row) && fits(summary),"desbordamiento en resumen");
    summary.click();
    assert(row.open && row.dataset.verdictDisclosure==="news34:NVDA:Regulación","desplegable sin estado");
    for (const t of ["Sin seguimiento","Priorizar revisión","Acción USD","2 de 3","20 y 60 sesiones",
        "Observaciones","134,78","Cerrado","fuera del presupuesto",item.reason]) {
      assert(box.innerText.includes(t), "falta " + t + " en " + box.innerText);
    }
    assert([...row.querySelectorAll("dd")].some(el=>el.textContent==="0"),"faltan observaciones a cero");
    assert([box,row,...row.querySelectorAll("dl,dd,dt,p")].every(fits),"desbordamiento de detalles");
    assert(!box.querySelector("a,button,input,img,form"),"acción o enlace del informe");
  }
  render(news,[{...story,url:"https://www.cnbc.com/news.html"}]);
  assert(main.querySelector(".news-lead a")?.hostname==="www.cnbc.com","dominio oficial");
  render(news,[{...story,url:"https://www.cnbc.com.example.org/story"}]);
  assert(!main.querySelector(".news-lead a"),"dominio falso");
  const other = {...item,symbol:"AMD",affordable:null,market_open:null,review_price:null,price_at:null,
    reason:"<b>ejemplo</b>"+"z".repeat(150),without:"<em>prueba</em>",with_news:null};
  const more = render({...news,items:[other,null,{symbol:"<strong>"},{...item,market_open:true,
    affordable:true,price_at:null}]});
  const details = more.querySelectorAll("details");
  assert(details.length===2 && !more.querySelector("a,img,b,em"),"malformados");
  for (const el of details) el.open=true;
  assert(details[0].innerText.includes("Sin confirmar") && details[0].innerText.includes("Sin precio fechado") &&
    details[0].innerText.includes(other.reason) && fits(details[0]),"datos ausentes o inseguros");
  assert(details[1].innerText.includes("Abierto") && details[1].innerText.includes("dentro del presupuesto") &&
    !details[1].innerText.includes("134,78"),"precio sin fecha");
  parent.document.body.textContent = "OK_NEWS";
} catch(e) {
  parent.document.body.textContent = "FAIL_NEWS " + e.stack;
}
</script></html>"""


def main():
    executable = os.getenv("CHROME_PATH") or shutil.which("chromium") or shutil.which("google-chrome")
    if not executable:
        executable = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    with TemporaryDirectory(prefix="qunbit-news-") as tmp:
        home = Path(tmp)
        page = home / "news.html"
        for width in (360, 1440):
            # Chromium clamps a top-level headless window to 500 px.
            doc = PAGE.replace("@ROOT@", DASHBOARD.as_uri()).replace("@WIDTH@", str(width))
            page.write_text(f'<!doctype html><meta charset="utf-8"><iframe width="{width}" height="1200" '
                            f'srcdoc="{escape(doc)}"></iframe>', encoding="utf-8")
            result = subprocess.run([
                executable, "--headless", "--no-first-run", "--disable-background-networking",
                "--disable-sync", "--host-resolver-rules=MAP * ~NOTFOUND", "--disable-gpu",
                "--force-device-scale-factor=1",
                f"--user-data-dir={home / 'profile'}", f"--window-size={width},900",
                "--dump-dom", page.as_uri()
            ], timeout=30, capture_output=True, encoding="utf-8", errors="replace", check=True)
            assert "<body>OK_NEWS</body>" in result.stdout, result.stdout[-1200:]
            print(f"{width} px: panel, seguimiento sin órdenes, privacidad y temas claro y oscuro verificados.")


if __name__ == "__main__":
    main()
