"""Render the native capital chart offline, without server, wallet or browser profile."""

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
  const start = 1800000000;
  // Exactly 60s is continuous. Two 90s gaps surround one isolated point.
  const seconds = [0,15,75,165,...Array.from({length:97}, (_,i) => 255 + i * 15)];
  const end = seconds.at(-1);
  const equity = seconds.map(t => ({
    at:new Date((start + t) * 1000).toISOString(), value_usd:100-t/1000,
    time_source:"valuation", exit_status:"l2_estimate", exit_value_usd:99.9-t/1000
  }));
  const exposure = {
    start, end:start+end, invested_s:133.1, flat_pct:(1-133.1/end)*100, buys:2, sells:2,
    spans:[[start+8,start+12], [start+280,start+409.1]], gaps:2, evaluations:30,
    reasons:{hold:20,cost:2,data:3,other:1,orders:4}
  };
  const epoch = "1".repeat(64);
  const state = {native_portfolio:{kind:"native_portfolio_v1", epoch_sha256:epoch, valuation_fresh:true, positions:[]}};
  const main = document.querySelector("main");
  const render = (activity, epoch_sha256 = epoch, series = equity) => {
    main.replaceChildren(UI.capitalSheet(state,{equity:series,exposure:activity,epoch_sha256}));
    return main.querySelector("figure");
  };
  assert(!render(exposure, "2".repeat(64)) && !render(exposure, null), "mezcla de campañas");
  const fig = render(exposure), canvas = fig.querySelector("canvas");
  const legend = fig.querySelector(".capital-exposure");
  assert(legend && legend.scrollWidth <= legend.clientWidth && fig.scrollWidth <= fig.clientWidth+1,
    "desbordamiento de la leyenda");
  for (const text of ["2 compras","2 ventas","92,15 %","2 min 13 s","2 huecos","30 evaluaciones",
    "sin cambios 20","precio 2","modelo 3","otros motivos 1","ejecuciones simuladas 4"]) {
    assert(legend.innerText.includes(text), "falta " + text + " en " + legend.innerText);
  }
  // Inspect the actual paths sent to the canvas, including sub-sample spans.
  const ctx = canvas.getContext("2d"), bids = [], areas = [], dots = [], bands = [];
  let path = [];
  for (const method of ["beginPath","moveTo","lineTo","arc","fillRect","stroke","fill"]) {
    const real = ctx[method].bind(ctx);
    ctx[method] = (...args) => {
      if (method === "beginPath") path = [];
      if (method === "moveTo" || method === "lineTo") path.push(args[0]);
      if (method === "stroke" && ctx.strokeStyle === "#c4ff24") bids.push(path.slice());
      if (method === "fill" && ctx.fillStyle instanceof CanvasGradient) areas.push(path.slice());
      if (method === "arc") dots.push(args[0]);
      if (method === "fillRect" && ctx.fillStyle === "#ffcb70") bands.push(args);
      real(...args);
    };
  }
  fig.repaint();
  assert(bids.map(p=>p.length).join() === "3,1,97", "el bid une huecos o separa los 60 s");
  assert(areas.length === 2 && areas[0].at(-1) === bids[0][0] &&
    Math.max(...areas[0]) < Math.min(...areas[1]), "el relleno cruza huecos");
  assert(dots.filter(x=>x === bids[1][0]).length === 2, "lectura aislada sin marcar");
  const unit = (bids[2].at(-1)-bids[0][0]) / end;
  assert(bands.length === 2 && Math.abs(bands[0][0] - bids[0][0] - 8*unit) < .001 &&
    Math.abs(bands[0][2] - 4*unit) < .001, "se ha redondeado la exposición al intervalo de muestreo");
  const checkRows = (chart, expected) => {
    const box = chart.querySelector(".capital-evaluations");
    const list = box.querySelector('ul[role=list][aria-label]');
    assert(list && list.children.length === expected.length, "desglose inaccesible o incompleto");
    assert(box.scrollWidth <= box.clientWidth + 1, "desbordamiento en el desglose");
    expected.forEach(([name, n, total, pct], i) => {
      const row = list.children[i], track = row.querySelector('[aria-hidden=true]');
      assert(row.innerText.includes(name) && row.innerText.includes(pct + " %"),
        "categoría o proporción incorrecta " + row.innerText);
      assert(row.scrollWidth <= row.clientWidth + 1 && track.clientHeight > 0, "fila ilegible");
      assert(Math.abs(track.firstElementChild.getBoundingClientRect().width -
        track.getBoundingClientRect().width * n / total) < .1, "barra reescalada");
    });
  };
  checkRows(fig, [["sin cambios 20",20,30,"66,67"],["ejecuciones simuladas 4",4,30,"13,33"],
    ["modelo 3",3,30,"10"],["precio 2",2,30,"6,67"],["otros motivos 1",1,30,"3,33"]]);
  for (const missing of [undefined, null, {...exposure,start:start-15}, {...exposure,flat_pct:null}]) {
    assert(!render(missing).querySelector(".capital-exposure"), "exposición no acreditada");
  }
  const period = {...exposure,buys:0,sells:0,invested_s:0,flat_pct:100,spans:[],
    evaluations:4000,reasons:{hold:3241,cost:204,data:485,other:70,orders:0}};
  const flat = render(period,epoch,equity.map(r=>({...r,value_usd:86.07,exit_value_usd:86.07})));
  assert(flat.innerText.includes("100 %") && !flat.innerText.includes("Franjas"), "intervalo en efectivo");
  assert(flat.innerText.includes("Sin variación entre lecturas") && flat.innerText.includes("0 compras"),
    "se alteró el saldo plano o la actividad");
  checkRows(flat, [["sin cambios",3241,4000,"81,03"],["modelo 485",485,4000,"12,13"],
    ["precio 204",204,4000,"5,1"],["otros motivos 70",70,4000,"1,75"]]);
  for (const reasons of [undefined,null,{},[4000],{hold:1},{hold:4001,cost:-1},
      {hold:"4000"},{cost:1.5,hold:3998.5},{unknown:4000}]) {
    const view = render({...period,reasons});
    assert(view.innerText.includes("Desglose no disponible") &&
      !view.querySelector(".capital-evaluations ul"), "atribución sin base");
  }
  const zero = render({...period,evaluations:0,reasons:{}});
  assert(zero.innerText.includes("0 evaluaciones") && !zero.querySelector(".capital-evaluations ul"),
    "intervalo vacío con porcentajes");
  const one = render({...period,evaluations:1,reasons:{data:1}});
  assert(one.innerText.includes("1 evaluación del motor"), "singular incorrecto");
  checkRows(one,[["modelo 1",1,1,"100"]]);
  parent.document.body.textContent = "OK_CHART";
} catch(e) {
  parent.document.body.textContent = "FAIL_CHART " + e.stack;
}
</script></html>"""


def main():
    executable = os.getenv("CHROME_PATH") or shutil.which("chromium") or shutil.which("google-chrome")
    if not executable:
        executable = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    with TemporaryDirectory(prefix="qunbit-chart-") as tmp:
        home = Path(tmp)
        page = home / "chart.html"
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
            assert "<body>OK_CHART</body>" in result.stdout, result.stdout[-1200:]
            print(f"{width} px: trazado, relleno, marcas, exposición, barras y compatibilidad verificados.")


if __name__ == "__main__":
    main()
