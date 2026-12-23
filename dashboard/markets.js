"use strict";
function marketDesk(api, currentState, syncWallet, compact = false) {
  const { node, format, timestamp, francs, reasons } = UI;
  const labels = {
    crypto: "Criptoactivos",
    meme: "Monedas meme",
    fiat: "Divisas",
    stablecoin: "Stablecoins",
    gold_token: "Oro tokenizado",
    tokenized_equity: "Acciones tokenizadas",
    stock: "Acciones",
    equity: "Acciones",
    bond: "Bonos directos",
    direct_bond: "Bonos soberanos directos",
    commodity_etf: "ETF de materias primas",
    gold: "Oro indicativo",
    silver: "Plata indicativa",
    gold_cfd: "CFD sobre oro",
    silver_cfd: "CFD sobre plata",
    bond_cfd: "CFD sobre bonos",
    bond_etf: "ETF de bonos",
    metal: "Metales",
    metal_etf: "ETF de metales",
    metal_cfd: "CFD sobre metales",
    etf: "ETF",
  };
  const outcomes = {
    candidate: "Selección de investigación",
    below_cost: "Movimiento neto insuficiente",
    warmup: "Esperando segunda lectura",
    wide_spread: "Diferencial amplio",
    low_volume: "Volumen insuficiente",
    invalid_book: "Libro incompleto",
    stale: "Lectura caducada",
    observed: "Observado",
    reference: "Solo referencia",
    low_depth: "Profundidad IEX insuficiente",
    veto: "En observación",
    closed: "Mercado cerrado",
    clock_skew: "Hora de fuente adelantada",
  };
  const precise = new Intl.NumberFormat("es-CH", {
    maximumSignificantDigits: 9,
  });
  const num = (v) => format(v, precise),
    when = (v) =>
      v ? timestamp(new Date(v * 1000).toISOString()) : "Sin fecha";
  const root = node(
    "div",
    null,
    compact ? "markets-desk product-ranking" : "markets-desk",
  );
  const totals = node("div"),
    summary = node("div", null, "market-window"),
    filters = node("div", null, "market-filters"),
    listing = node("div", null, "market-list"),
    detail = node("section", null, "market-detail");
  const search = node("input"),
    category = node("select"),
    status = node("select"),
    view = node("select");
  search.type = "search";
  search.maxLength = 42;
  search.placeholder = "Símbolo, nombre o mercado";
  search.id = compact ? "ranking-search" : "market-search";
  function option(select, key, label) {
    const item = node("option", label);
    item.value = key;
    select.append(item);
  }
  function field(text, input) {
    input.setAttribute("aria-label", text);
    const label = node("label", text);
    label.append(input);
    return label;
  }
  option(category, "all", "Todas las clases");
  option(status, "all", "Todos los resultados");
  option(view, "products", "Todos los productos por plaza");
  option(view, "assets", "Una ruta por activo");
  Object.entries(outcomes).forEach(([k, v]) => option(status, k, v));
  filters.append(field("Buscar activo", search));
  if (!compact)
    filters.append(
      field("Mostrar", view),
      field("Clase de activo", category),
      field("Resultado", status),
    );
  const notice = node("p", null, "market-feedback");
  notice.setAttribute("role", "status");
  const sources = node("details", null, "market-method");
  sources.append(node("summary", "Fuentes y método del escáner"));
  const provenance = node("div");
  sources.append(
    node(
      "p",
      "El recuento al contado conserva una ruta por código base. Se elige primero la ruta vigente que supera los filtros y ofrece el mejor movimiento tras costes. En empate se priorizan Kraken, Gate y MEXC. Se puede buscar otro producto por su clave de plaza, por ejemplo gate:BTC_USDT.",
    ),
    node(
      "p",
      "Las lecturas por lotes son independientes. La fecha de la respuesta del mercado acredita cuándo se sirvió el lote. La hora del último cambio de precio de cada par puede ser anterior. El volumen de 24 h se expresa en unidades de la divisa cotizada.",
    ),
    node(
      "p",
      "El cribado compara la demanda actual con la oferta anterior para estudiar compras, y la demanda anterior con la oferta actual para estudiar ventas. El neto muestra el mayor de ambos movimientos tras 0,10 % de comisión y 0,05 % de deslizamiento por lado. En criptoactivos se descartan diferenciales superiores a 75 puntos básicos y volúmenes de 24 h inferiores a 50.000 unidades. Las órdenes exigen una evaluación posterior.",
    ),
    node(
      "p",
      "IEX requiere una sesión abierta, dos libros fechados distintos y al menos 1.000 USD verificables en cada punta. Las bolsas de Taiwán publican cierres de sesión. Su variación diaria se calcula y muestra aparte del cribado intradía.",
    ),
    provenance,
  );
  const nav = node("div", null, "market-pager"),
    first = node("button", "Primera"),
    back = node("button", "Anterior"),
    forward = node("button", "Siguiente"),
    tail = node("button", "Última"),
    pageNo = node("span");
  for (const btn of [first, back, forward, tail]) btn.type = "button";
  nav.append(first, back, pageNo, forward, tail);
  if (!compact) root.append(totals);
  root.append(summary, filters, notice, listing, nav);
  if (!compact) root.append(detail, sources);
  let page = 1,
    pages = 1,
    generation = 0,
    last = 0,
    timer = null,
    coverage = null;
  function textQuery(str) {
    return Array.from(new TextEncoder().encode(str))
      .slice(0, 96)
      .map((v) => v.toString(16).padStart(2, "0"))
      .join("");
  }
  const safeQuery = (str) => {
    let s = "";
    for (const ch of str) {
      if (new TextEncoder().encode(s + ch).length > 96) break;
      s += ch;
    }
    return textQuery(s);
  };
  function reset() {
    page = 1;
    detail.replaceChildren();
    load();
  }
  back.onclick = () => {
    page--;
    detail.replaceChildren();
    load();
  };
  forward.onclick = () => {
    page++;
    detail.replaceChildren();
    load();
  };
  first.onclick = () => {
    page = 1;
    detail.replaceChildren();
    load();
  };
  tail.onclick = () => {
    page = pages;
    detail.replaceChildren();
    load();
  };
  category.onchange = status.onchange = view.onchange = reset;
  search.oninput = () => {
    clearTimeout(timer);
    generation++;
    timer = setTimeout(reset, 200);
  };
  function update(data) {
    page = data.page;
    pages = data.pages;
    coverage = data.coverage;
    if (!compact)
      totals.replaceChildren(
        UI.marketCoverage(currentState(), coverage, false),
      );
    summary.textContent =
      format(data.total_evaluations) +
      " evaluaciones acumuladas · " +
      format(data.batches) +
      " rondas registradas · " +
      format(data.by_status.stale || 0) +
      " lecturas caducadas" +
      (data.rate?.per_elapsed_s != null
        ? " · " +
          format(data.rate.per_elapsed_s) +
          " activos/s entre las dos últimas rondas"
        : "");
    if (data.rate?.products_per_processing_s != null)
      summary.textContent +=
        " · " +
        format(data.rate.products_per_processing_s) +
        " productos/s durante el cálculo local";
    if (compact)
      summary.textContent =
        "Última ronda · " +
        format(data.rate?.observed_products) +
        " productos observados · " +
        format(data.rate?.compared_products) +
        " comparados · " +
        format(data.rate?.noncomparable_products) +
        " sin comparación.";
    for (const k of data.classes)
      if (![...category.options].some((o) => o.value === k))
        option(category, k, labels[k] || k);
    provenance.replaceChildren();
    for (const [venue, src] of Object.entries(data.sources)) {
      const line = node("p");
      line.append(
        node("strong", venue.toUpperCase() + " · "),
        document.createTextNode(
          format(src.observations) +
            " instrumentos · Fuente " +
            when(src.source_at) +
            " · Recepción " +
            when(src.received_at) +
            (src.error ? " · Última consulta fallida" : ""),
        ),
      );
      provenance.append(line);
    }
    listing.replaceChildren();
    if (!data.rows.length)
      listing.append(
        node(
          "p",
          data.batches
            ? "Ningún instrumento coincide con estos filtros."
            : "Esperando el primer lote de mercado.",
          "empty",
        ),
      );
    else {
      const t = node("table"),
        h = t.createTHead().insertRow(),
        b = t.createTBody();
      const headings = compact
        ? [
            "Producto / plaza",
            "Señal de cribado",
            "Resultado del análisis",
            "Lectura",
          ]
        : [
            "Producto / plaza",
            "Precio / referencia",
            "Variación",
            "Neto intradía",
            "Señal de cribado",
            "Resultado del análisis",
            "Lectura",
          ];
      for (const txt of headings) h.append(node("th", txt));
      for (const r of data.rows) {
        const tr = b.insertRow(),
          button = node(
            compact ? "strong" : "button",
            r.base + " / " + r.quote,
            "market-select",
          );
        button.dataset.key = r.market_key;
        if (!compact) {
          button.type = "button";
          button.setAttribute("aria-label", "Ver " + r.base + " en " + r.venue);
          button.onclick = () => {
            drawDetail(r);
            detail.scrollIntoView({ block: "start" });
          };
        }
        const product = node("td");
        product.append(
          button,
          node(
            "small",
            r.venue.toUpperCase() +
              " · " +
              (labels[r.asset_class] || r.asset_class),
          ),
        );
        const change =
          r.session_change_pct != null
            ? format(r.session_change_pct) + " % · sesión"
            : r.change_24h_pct != null
              ? format(r.change_24h_pct) + " % · 24 h"
              : "—";
        const report =
          currentState().universe_strategy?.markets?.[r.market_key];
        const tag = node(
          "td",
          r.status === "candidate"
            ? { buy: "Estudiar compra", sell: "Estudiar venta" }[
                r.research_signal
              ] || "Vigilar"
            : "Vigilar",
          "research-side",
        );
        tag.dataset.side =
          r.status === "candidate" ? r.research_signal : "watch";
        const verdict = node(
          "td",
          r.veto || outcomes[r.status] || "En observación",
        );
        if (report)
          verdict.append(
            node(
              "small",
              ({
                esperando_qpu: "En espera de QPU",
                esperando_cuatro_qpu: "Pendiente de los cuatro dictámenes físicos",
                objetivo_qpu_alcanzado: "La exposición ya alcanza el objetivo físico",
                ejecutada: "Orden de estrategia ejecutada",
                ya_ejecutada: "Orden ya ejecutada",
                sin_datos: "Faltan datos para estrategia",
                espera: "Sin señal de estrategia",
                aplazada: "Operativa aplazada",
                veto_comite: "Veto del comité",
                velas_sin_negociacion_confirmada: "Últimas velas sin negociación suficiente",
                esperando_ultimo_cierre_de_plaza: "Esperando el último cierre de la plaza",
                proteccion_calibracion: "Admisión de compra en espera",
                preseleccion: "Preselección técnica",
                qpu_objetivo_cero: "Exposición física objetivo cero",
                qpu_inconclusa: "Medición QPU inconclusa",
                precio_cambiado: "El precio ha cambiado",
                noticias_caducadas: "Noticias caducadas",
                caducada: "Decisión caducada",
              }[report.status] || reasons[report.status] || "En estudio") +
                (report.quantum_status === "sin_dictamen_qpu"
                  ? " · Sin dictamen QPU"
                  : report.quantum_status === "dictamen_fisico"
                    ? " · Dictamen físico"
                    : "") +
                (report.reason ? " · " + (reasons[report.reason] || report.reason) : ""),
            ),
          );
        tr.append(product);
        if (!compact)
          tr.append(
            node("td", num(r.last ?? r.reference_price)),
            node("td", change),
            node("td", r.rank_bps == null ? "—" : format(r.rank_bps) + " pb"),
          );
        tr.append(tag, verdict, node("td", r.source_date || when(r.source_at)));
      }
      const viewport = node("div", null, "tablewrap");
      viewport.append(t);
      listing.append(viewport);
    }
    pageNo.textContent =
      format(data.matches) +
      (view.value === "products" ? " productos" : " activos") +
      " · Página " +
      data.page +
      " de " +
      data.pages;
    first.disabled = back.disabled = data.page <= 1;
    tail.disabled = forward.disabled = data.page >= data.pages;
  }
  async function load() {
    const mine = ++generation;
    last = Date.now();
    try {
      const d = await api(
        "markets?page=" +
          page +
          "&q=" +
          safeQuery(search.value.trim()) +
          "&category=" +
          category.value +
          "&status=" +
          status.value +
          "&view=" +
          view.value,
      );
      if (mine !== generation || !root.isConnected) return;
      update(d);
      notice.textContent = "";
    } catch (e) {
      if (mine === generation)
        notice.textContent = "No se pudo actualizar el catálogo. " + e.message;
    }
  }
  function drawDetail(r) {
    detail.replaceChildren();
    const h = node(
      "h2",
      r.name && r.name !== r.base
        ? r.name + " · " + r.base
        : r.base + " / " + r.quote,
    );
    const close = node("button", "Cerrar ficha", "text-btn");
    close.type = "button";
    close.onclick = () => {
      detail.replaceChildren();
    };
    const head = node("div", null, "market-detail-head");
    head.append(h, close);
    const dl = node("dl", null, "analyst-evidence");
    const q = r.quote;
    function unitsHeld() {
      const state = currentState();
      let position = state.market_positions?.find(
        (p) => (p.market_key || p.market) === r.market_key,
      );
      if (
        !position &&
        r.venue === "kraken" &&
        ["BTC", "ETH", "EUR", "USD"].includes(r.base)
      )
        position = state.balances?.find((p) => p.asset === r.base);
      return num(position?.quantity || 0) + " " + r.base;
    }
    for (const [k, v] of [
      ["Plaza y producto", r.venue.toUpperCase() + " · " + r.market_id],
      ["Demanda / oferta", num(r.bid) + " / " + num(r.ask) + " " + q],
      [
        "Volumen de 24 h",
        r.quote_volume_24h == null
          ? "Sin dato"
          : num(r.quote_volume_24h) + " " + q,
      ],
      [
        "Tamaño en demanda / oferta",
        num(r.bid_size) + " / " + num(r.ask_size) + " " + r.base,
      ],
      [
        "Precio de referencia",
        num(r.last ?? r.reference_price) +
          " " +
          q +
          (r.unit ? " por " + r.unit : ""),
      ],
      [
        "Diferencial",
        r.spread_bps == null ? "Sin dato" : format(r.spread_bps) + " pb",
      ],
      ["Fecha de la fuente", r.source_date || when(r.source_at)],
      ["Recepción del lote", when(r.received_at)],
      [
        "Intervalo comparado",
        r.comparison_s == null
          ? "Sin comparación"
          : format(r.comparison_s) + " s",
      ],
      ["Posición disponible", unitsHeld()],
    ]) {
      const pair = node("div");
      pair.append(
        node("dt", k),
        node("dd", v, k === "Posición disponible" ? "market-held" : null),
      );
      dl.append(pair);
    }
    if (r.session_change_pct != null) {
      for (const [k, v] of [
        [
          r.previous_close != null
            ? "Cierre anterior"
            : "Precio de referencia de sesión",
          num(r.previous_close ?? r.session_reference_price) + " " + q,
        ],
        ["Variación de sesión", format(r.session_change_pct) + " %"],
      ]) {
        const pair = node("div");
        pair.append(node("dt", k), node("dd", v));
        dl.append(pair);
      }
    }
    if (r.source_name) {
      const source = node("div");
      source.append(node("dt", "Proveedor"), node("dd", r.source_name));
      dl.append(source);
    }
    if (r.source_time_precision === "day")
      dl.append(
        node(
          "p",
          "La fuente publica la fecha, sin hora de negociación.",
          "source",
        ),
      );
    detail.append(
      head,
      dl,
      node("p", r.veto || outcomes[r.status] || "Sin clasificación", "source"),
    );
    const strategy = currentState().universe_strategy?.markets?.[r.market_key];
    const coreMarket = {BTC:"kraken:XBTCHF",ETH:"kraken:ETHCHF",USD:"kraken:USDCHF",EUR:"kraken:EURCHF"};
    const budget = UI.weeklyBudget(r.base, strategy?.weekly_policy ? strategy
      : coreMarket[r.base] === r.market_key ? currentState().screen?.[r.base] : null);
    if (budget) detail.append(budget);
    if (strategy?.status === "limite_piloto_calibracion") {
      detail.append(node("p", reasons.limite_piloto_calibracion, "source"));
    }
    if (!r.manual_available) {
      detail.append(
        node(
          "p",
          r.manual_reason || "Instrumento de solo lectura.",
          "market-readonly",
        ),
      );
      return;
    }
    const order = node("form", null, "market-manual");
    const side = node("select"),
      quantity = node("input"),
      preview = node("button", "Previsualizar orden", "action"),
      result = node("div", null, "market-estimate");
    option(side, "buy", "Comprar");
    option(side, "sell", "Vender");
    quantity.inputMode = "decimal";
    quantity.required = true;
    quantity.maxLength = 40;
    preview.type = "submit";
    result.setAttribute("aria-live", "polite");
    order.append(
      node("h3", "Orden manual en papel"),
      field("Lado", side),
      field("Cantidad en " + r.base, quantity),
      preview,
      result,
    );
    let revision = 0;
    const invalidate = () => {
      revision++;
      result.replaceChildren();
      preview.disabled = false;
    };
    quantity.oninput = side.onchange = invalidate;
    order.onsubmit = async (ev) => {
      ev.preventDefault();
      const version = ++revision,
        body = {
          market_key: r.market_key,
          side: side.value,
          quantity: quantity.value.trim().replace(",", "."),
        };
      result.replaceChildren();
      preview.disabled = true;
      try {
        const estimate = await api("market-order/preview", body);
        if (version !== revision || !order.isConnected) return;
        const id = crypto.randomUUID(),
          confirm = node(
            "button",
            "Confirmar " +
              (side.value === "buy" ? "compra" : "venta") +
              " manual",
            "action",
          );
        confirm.type = "button";
        const nativeMoney=(field)=>estimate.currency?format(estimate[field])+ " "+estimate.currency:format(estimate[field+"_chf"],francs);
        const line = node(
          "p",
          num(estimate.quantity) +
            " " +
            r.base +
            " · " +
            nativeMoney("price") +
            " por unidad · importe " +
            nativeMoney("gross") +
            " · comisión " +
            nativeMoney("fee") +
            " · neto " +
            nativeMoney("net"),
        );
        result.append(
          line,
          node(
            "p",
            String(estimate.source || "") +
              " · Validez " +
              (typeof estimate.expires_at === "number"
                ? when(estimate.expires_at)
                : timestamp(estimate.expires_at)),
            "source",
          ),
          confirm,
        );
        confirm.onclick = async () => {
          confirm.disabled = true;
          side.disabled = quantity.disabled = true;
          preview.disabled = true;
          try {
            const receipt = await api("market-order/execute", {
              ...body,
              request_id: id,
              quote_id: estimate.quote_id,
            });
            result.replaceChildren(
              node(
                "p",
                "Orden manual registrada · " + String(receipt.order_id),
              ),
            );
            await syncWallet();
            const held = detail.querySelector(".market-held");
            if (held) held.textContent = unitsHeld();
            if (coverage)
              totals.replaceChildren(
                UI.marketCoverage(currentState(), coverage, false),
              );
          } catch (e) {
            const error =
              result.querySelector(".problem") || node("p", null, "problem");
            error.textContent = e.message;
            result.append(error);
            confirm.disabled = false;
          } finally {
            side.disabled = quantity.disabled = preview.disabled = false;
          }
        };
      } catch (e) {
        if (version === revision) result.textContent = e.message;
      } finally {
        if (version === revision) preview.disabled = false;
      }
    };
    detail.append(order);
  }
  root.refresh = () => {
    if (Date.now() - last > 30000) load();
  };
  root.release = () => {
    generation++;
    clearTimeout(timer);
  };
  requestAnimationFrame(() => {
    if (root.isConnected) load();
  });
  return root;
}
