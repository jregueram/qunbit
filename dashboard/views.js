"use strict";
const UI = (() => {
  const num = new Intl.NumberFormat("es-CH", { maximumFractionDigits: 2 });
  const francs = new Intl.NumberFormat("es-CH", {
    style: "currency",
    currency: "CHF",
    minimumFractionDigits: 2,
  });
  const dt = new Intl.DateTimeFormat("es-CH", {
    dateStyle: "short",
    timeStyle: "medium",
  });
  const colors = ["#c4ff24", "#f29b83", "#80d9bf", "#b8a7e9", "#f0d293"];
  const format = (n, formatter = num) =>
    n != null && Number.isFinite(Number(n)) ? formatter.format(Number(n)) : "—";
  const timestamp = (t) =>
    t && !Number.isNaN(Date.parse(t)) ? dt.format(new Date(t)) : "—";
  const precise = new Intl.NumberFormat("es-CH", { maximumFractionDigits: 8 });
  const money = new Intl.NumberFormat("es-CH", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const actionName = { buy: "Compra", sell: "Venta", hold: "Mantener" };
  const reasons = {
    limite_piloto_calibracion: "Compra descartada al aplicar el límite piloto conjunto del activo",
    calibracion_no_disponible: "Calibración de compras no disponible",
    filled: "Orden ejecutada",
    hold: "Sin señal operativa",
    at_target: "Asignación objetivo cubierta",
    flat: "Sin posición para vender",
    depth_already_used: "Liquidez observada ya utilizada",
    exit_depth: "Profundidad insuficiente para salir de la posición",
    emergency_stop: "Motor en pausa",
    stale_or_future_book: "Libro fuera de vigencia",
    wide_spread: "Diferencial excesivo",
    below_lot: "Importe inferior al mínimo",
    insolvent: "Patrimonio insuficiente",
    short_disabled: "Venta superior al saldo",
    insufficient_cash: "Efectivo insuficiente",
    order_size_limit: "Límite por orden",
    asset_limit: "Límite por activo",
    drawdown_limit: "Límite de caída acumulada",
    daily_loss_limit: "Límite de pérdida diaria",
    news_feed_unavailable: "Noticias sin lectura vigente",
    no_eligible_candidate: "Ninguna alternativa supera los filtros",
    unchanged_book: "Libro sin cambios",
    stale_portfolio_valuation: "Valoración de cartera fuera de vigencia",
    invalid_side: "Lado de orden no válido",
    rotation_limit: "Se espera antes de invertir la posición",
    waiting_new_liquidity: "Se espera nueva liquidez en el libro",
    esperando_qpu: "Esperando QPU físico para operar",
    esperando_cuatro_qpu: "Pendiente de los cuatro dictámenes físicos",
    objetivo_qpu_alcanzado: "La exposición ya alcanza el objetivo físico",
    awaiting_qpu: "Esperando QPU físico para operar",
    qpu_required: "Esperando QPU físico para operar",
    weekly_regime_protection: "La asignación semanal limita las nuevas compras de este activo",
    portfolio_exposure_limit: "Se alcanzaría el máximo de exposición fuera de CHF",
    session_loss_stop: "Compras suspendidas por la caída de la sesión UTC",
    session_loss_projected: "La compra rebasaría la caída permitida en la sesión UTC",
    confirmation: "La tendencia o el último precio aún no confirman la entrada",
    volatility_limit: "El tamaño supera el límite ajustado a la volatilidad",
    sell_band: "El movimiento no cubre el coste de vender",
    committee_veto: "El comité ha vetado la operación",
    qpu_inconclusa: "La medición física resultó inconclusa",
    qpu_objetivo_cero: "La QPU fijó la exposición en cero",
    actualizando_dictamen: "El motor está incorporando el último dictamen físico",
    senal_ya_ejecutada: "La señal ya originó una ejecución",
  };
  function node(tag, txt, cls) {
    const elem = document.createElement(tag);
    if (txt !== undefined && txt !== null) elem.textContent = txt;
    if (cls) elem.className = cls;
    return elem;
  }
  function section(title) {
    const el = node("section", null, "section");
    el.append(node("h2", title));
    return el;
  }
  function empty(text) {
    return node("p", text, "empty");
  }
  function metric(label, value, cls) {
    const box = node("div", null, "metric");
    box.append(
      node("small", label),
      node("div", value, "metric-val " + (cls || "")),
    );
    return box;
  }
  function table(titles, rows, emptyText, numeric = []) {
    if (!rows.length) return empty(emptyText);
    const wrap = node("div", null, "tablewrap");
    const el = node("table");
    const head = el.createTHead().insertRow();
    for (const title of titles) {
      const th = node("th", title);
      th.scope = "col";
      head.append(th);
    }
    const body = el.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      row.forEach((value, i) =>
        tr.append(node("td", value, numeric.includes(i) ? "numeric" : "")),
      );
    }
    wrap.append(el);
    return wrap;
  }
  const tone = (n) =>
    Number(n) < 0 ? "negative" : Number(n) > 0 ? "positive" : "";
  function assets(state) {
    return table(
      ["Activo", "Unidades", "Valor CHF", "Peso"],
      state.balances.map((b) => [
        b.asset,
        b.quantity,
        format(b.value_chf),
        format(b.weight_pct) + " %",
      ]),
      "Todavía no hay saldos registrados.",
      [1, 2, 3],
    );
  }
  function trades(all, opened) {
    const list = section("Registro de ejecuciones");
    list.append(
      node(
        "p",
        "El motor calcula cada ejecución virtual con los precios observados, la profundidad disponible y los costes de la estrategia.",
        "source",
      ),
    );
    if (!all.length)
      list.append(empty("Aún no se han ejecutado órdenes en esta cartera."));
    for (const o of all) {
      const row = node("details", null, "order-row");
      row.dataset.id = String(o.id);
      row.open = opened.has(String(o.id));
      const summary = node(
        "summary",
        (actionName[o.side] || o.side) +
          " " +
          o.asset +
          " · " +
          format(o.gross_chf, francs),
      );
      summary.append(node("span", timestamp(o.at), "source"));
      const detail = node("div", null, "order-detail");
      const fields = [
        [
          "Origen de la orden",
          o.origin === "manual"
            ? "Orden manual elegida por el usuario"
            : o.committee
              ? "Orden automática evaluada por el comité"
              : "Motor automático",
        ],
        ["Fuente del libro", o.source],
        ["Señal del ciclo", o.signal_cycle],
        ["Unidades ejecutadas", o.quantity],
        [
          "Precio comprador observado",
          format(o.bid, precise) + " CHF · " + timestamp(o.bid_at),
        ],
        [
          "Precio vendedor observado",
          format(o.ask, precise) + " CHF · " + timestamp(o.ask_at),
        ],
        ["Precio de ejecución virtual", format(o.price_chf, precise) + " CHF"],
        ["Comisión", format(o.fee_chf, precise) + " CHF"],
        ["Coste del diferencial", format(o.spread_chf, precise) + " CHF"],
        ["Deslizamiento", format(o.slippage_chf, precise) + " CHF"],
      ];
      if (o.origin !== "manual") {
        const job = o.quantum_job_id || o.quantum?.job_id;
        const verdict =
          o.quantum_status === "dictamen_fisico" && job
            ? "Dictamen físico · " + job
            : o.quantum_status === "sin_dictamen_qpu"
              ? "Sin dictamen QPU"
              : "Sin evidencia QPU registrada para esta orden";
        fields.push(["Medición física en la decisión", verdict]);
        if (o.quantum_status === "dictamen_fisico" && job)
          fields.push(["Procesador", o.quantum_backend || o.quantum?.backend]);
      }
      const dl = node("dl", null, "detail-list");
      fields.forEach(([k, v]) =>
        dl.append(node("dt", k), node("dd", v ?? "—")),
      );
      detail.append(dl);
      if (o.committee) {
        const votes = node("details", null, "committee-receipt");
        votes.append(
          node(
            "summary",
            "Comité de la orden · ciclo " + (o.signal_cycle ?? "sin fecha"),
          ),
        );
        votes.append(
          node(
            "p",
            o.committee.veto
              ? "Orden vetada por el comité"
              : "Factor de tamaño · " + percentage(o.committee.factor),
          ),
        );
        const contributions = o.committee.contributors || [];
        if (contributions.length)
          votes.append(
            table(
              [
                "Agente",
                "Peso efectivo",
                "Recorte propuesto",
                "Efecto",
                "Motivo",
              ],
              contributions.map((c) => [
                c.name,
                percentage(c.weight),
                percentage(c.effect),
                c.veto ? "Veto" : c.applied ? "Aplicado" : "Sin efecto",
                c.reason || "Sin comentario",
              ]),
              "",
            ),
          );
        detail.append(votes);
      }
      row.append(summary, detail);
      list.append(row);
    }
    return list;
  }
  function articleLink(value) {
    try {
      const url = new URL(value);
      const bbc =
        ["www.bbc.com", "www.bbc.co.uk"].includes(url.hostname) &&
        (url.pathname.startsWith("/news/") ||
          url.pathname.startsWith("/mundo/"));
      const ecb =
        url.hostname === "ecb.europa.eu" ||
        url.hostname.endsWith(".ecb.europa.eu");
      if (
        url.protocol === "https:" &&
        !url.port &&
        !url.username &&
        !url.password &&
        (bbc || ecb || ["federalreserve.gov", "newyorkfed.org", "snb.ch"].some(d => url.hostname === d || url.hostname.endsWith("." + d)))
      )
        return url.href;
    } catch {}
    return null;
  }

  function storyPhoto(story) {
    return (
      typeof story.image_url === "string" &&
      /^\/api\/news\/photo\/[a-f0-9]{64}$/.test(story.image_url)
    );
  }

  function newsCard(story, lead) {
    const card = node(
      "article",
      null,
      lead ? "news-card news-lead" : "news-card",
    );
    const text = node("div", null, "story-text");
    const meta = node("div", null, "story-byline");
    if (story.source) meta.append(node("span", story.source, "story-source"));
    if (story.economic_topics?.length) meta.append(node("span", story.economic_topics[0], "source"));
    if (story.translation)
      meta.append(node("span", story.translation, "source"));
    if (story.published_at) {
      const published = node("time", timestamp(story.published_at));
      published.dateTime = story.published_at;
      meta.append(published);
    }
    const heading = node(lead ? "h2" : "h3");
    const href = articleLink(story.url);
    if (href) {
      const link = node("a", story.title);
      link.href = href;
      link.rel = "noreferrer";
      heading.append(link);
    } else heading.textContent = story.title;
    text.append(meta, heading);
    if (story.summary) text.append(node("p", story.summary, "story-summary"));
    card.append(text);
    if (storyPhoto(story)) {
      card.classList.add("with-photo");
      const media = node("figure", null, "story-media");
      const photo = node("img");
      photo.alt = "";
      photo.decoding = "async";
      photo.loading = lead ? "eager" : "lazy";
      photo.addEventListener(
        "error",
        () => {
          media.remove();
          card.classList.remove("with-photo");
        },
        { once: true },
      );
      photo.src = story.image_url;
      media.append(photo);
      if (story.image_caption)
        media.append(node("figcaption", story.image_caption));
      card.append(media);
    }
    return card;
  }

  function newsView(news) {
    const box = node("div", null, "news-desk");
    if (!news) {
      box.append(empty("Consultando titulares…"));
      return box;
    }
    const statuses = {
      fresh: "Lectura vigente",
      stale: "Lectura caducada",
      archive: "Archivo histórico",
      unavailable: "Fuente no disponible",
    };
    const sources = node("details", null, "news-sources");
    sources.append(node("summary", "Estado de las fuentes"));
    for (const feed of [news, news.editorial, news.mundo, ...(news.market_feeds || [])].filter(Boolean)) {
      const line = node("div", null, "news-feed");
      line.append(node("strong", feed.source));
      line.append(
        node(
          "span",
          statuses[feed.status] || "Sin lectura",
          "status-line" + (feed.status === "fresh" ? "" : " stopped"),
        ),
      );
      const when = feed.received_at || feed.archived_at;
      if (when)
        line.append(node("span", "Recepción · " + timestamp(when), "source"));
      sources.append(line);
    }
    box.append(sources);
    const items = (news.items || []).filter((story) => story && story.title);
    if (items.length) {
      const lead = items[0];
      box.append(newsCard(lead, true));
      const grid = node("div", null, "stories-grid");
      for (const story of items) {
        if (story !== lead) grid.append(newsCard(story, false));
      }
      if (grid.childElementCount) box.append(grid);
    } else
      box.append(
        empty(news.error || "No hay noticias económicas disponibles en esta lectura."),
      );
    return box;
  }
  function hybridAllocations(state) {
    const markets = [
      ...Object.entries(state.screen || {}).map(([asset, row]) => [asset + "/CHF · Kraken", row]),
      ...Object.entries(state.universe_strategy?.markets || {}).map(([market, row]) => [verdictMarket(market), row]),
    ].filter(([, row]) => row?.hybrid_allocation);
    if (!markets.length && !state.aggregate_risk?.autonomous_paper) return null;
    const panel = node("section", null, "hybrid-allocations");
    panel.append(node("h3", "Asignación híbrida en paper"));
    if (!markets.length) {
      panel.append(node("p", "Esperando la primera evaluación con cierres fechados.", "source"));
      return panel;
    }
    for (const [market, row] of markets) {
      const evidence = row.hybrid_allocation;
      const details = node("details");
      details.dataset.verdictDisclosure = "hybrid:" + market;
      const summary = node("summary");
      summary.append(node("strong", market), node("span", evidence.target_fraction == null
        ? "Sin asignación" : "Objetivo " + percentage(evidence.target_fraction)));
      details.append(summary);
      if (evidence.reason) details.append(node("p", evidence.reason));
      const facts = node("dl", null, "hybrid-facts");
      const add = (label, value) => {
        const field = node("div");
        field.append(node("dt", label), node("dd", value));
        facts.append(field);
      };
      if (evidence.method === "ridge_pqfm_cpu")
        add("Método", "Ridge y mapa cuántico proyectado en CPU");
      if (evidence.observation_count != null)
        add("Serie de entrada", format(evidence.observation_count) + " cierres de 5 min en " + (evidence.quote_currency || "CHF"));
      if (evidence.source_at) add("Último cierre", connectionTime(evidence.source_at));
      if (evidence.estimated_one_way_cost != null)
        add("Comisión y medio diferencial por operación", percentage(evidence.estimated_one_way_cost, 3));
      if (evidence.forecast) {
        for (const [label, key] of [
          ["Previsión Ridge", "classical_prediction"],
          ["Previsión con mapa cuántico", "quantum_feature_prediction"],
          ["Previsión combinada a 5 min", "combined_return_prediction"],
        ]) {
          if (evidence.forecast[key] != null) add(label, percentage(evidence.forecast[key], 3));
        }
        if (evidence.forecast.training_samples != null)
          add("Muestras de entrenamiento", format(evidence.forecast.training_samples));
      }
      details.append(facts);
      panel.append(details);
    }
    return panel;
  }
  function algorithm(state, stats, productPanel) {
    const box = section("Actividad algorítmica"),
      speed = stats.throughput;
    if (speed) {
      const rates = node("div", null, "metrics screen-rates");
      const primary = metric(
        "Productos de mercado/s",
        format(
          state.market_universe?.rate?.cadence_s > 0
            ? state.market_universe.rate.observed_products /
                state.market_universe.rate.cadence_s
            : null,
        ),
      );
      const secondary = node("div", null, "screen-latency");
      secondary.append(
        metric("Ejecuciones/s", format(speed.fills_per_s, precise)),
        metric("Duración del ciclo", format(state.last_cycle_ms) + " ms"),
      );
      rates.append(primary, secondary);
      const period = node("div", null, "screen-period");
      period.append(
        node("strong", "Últimos " + format(speed.window_s) + " s"),
        node(
          "span",
          format(speed.opportunity_count) +
            " combinaciones de reglas de la cartera base · " +
            format(speed.tradable_count) +
            " alternativas operables · " +
            format(speed.fill_count) +
            " ejecuciones",
        ),
      );
      box.append(rates, period);
    }
    const labels = {
      signal: "Señal",
      quantum: "Techo cuántico",
      cost_or_edge: "Coste o ventaja",
      confirmation: "Tendencia sin confirmar o salto del precio",
      volatility_limit: "Límite por volatilidad",
      sell_band: "Movimiento dentro del coste de vender",
      committee: "Dictamen del comité",
      qpu: "Objetivo físico IBM",
      size: "Tamaño",
      quotes_or_risk: "Cotización o riesgo",
    };
    const rejected = new Map();
    for (const screen of Object.values(state.screen || {})) {
      for (const [reason, n] of Object.entries(screen.rejected || {})) {
        if (Number.isFinite(n) && n > 0)
          rejected.set(reason, (rejected.get(reason) || 0) + n);
      }
    }
    const entries = [...rejected.entries()].sort((a, b) => b[1] - a[1]);
    const total = entries.reduce((sum, [, n]) => sum + n, 0);
    const filterBox = node("section", null, "screen-filter");
    const header = node("div", null, "screen-subhead");
    header.append(
      node("h3", "Descartes de la cartera base"),
      node("span", "Ciclo " + format(state.cycle)),
    );
    filterBox.append(header);
    if (total) {
      const stack = node("div", null, "filter-track"),
        legend = node("ul", null, "filter-legend");
      stack.setAttribute("aria-hidden", "true");
      for (const [reason, n] of entries) {
        const part = node("i", null, "filter-color"),
          item = node("li"),
          dot = node("i", null, "filter-color");
        part.dataset.reason = dot.dataset.reason = reason;
        part.style.flexGrow = String(n);
        stack.append(part);
        item.append(
          dot,
          node("span", labels[reason] || reasons[reason] || "Otro filtro"),
          node("strong", format(n) + " · " + percentage(n / total, 1)),
        );
        legend.append(item);
      }
      filterBox.append(
        stack,
        node(
          "p",
          format(total) + " descartes en el último ciclo evaluado.",
          "filter-caption",
        ),
        legend,
      );
    } else
      filterBox.append(
        node("p", "El último ciclo no registró descartes.", "source"),
      );
    const hybrid = hybridAllocations(state);
    if (hybrid) box.append(hybrid);
    box.append(filterBox);
    const signals = node("section", null, "screen-signals");
    const signalHead = node("div", null, "screen-subhead");
    signalHead.append(
      node("h3", "Decisión por activo y plaza"),
      node("span", "Universo de productos"),
    );
    signals.append(signalHead);
    if (productPanel) signals.append(productPanel);
    const coreDetails = node("details", null, "core-decisions");
    coreDetails.append(
      node(
        "summary",
        "Detalle de la cartera base · ciclo " + format(state.signal_cycle),
      ),
    );
    const rules = {
      momentum: "Momentum",
      reversion: "Reversión a la media",
      ma_cross: "Cruce de medias",
      breakout: "Ruptura",
    };
    const decisions = Object.entries(state.decisions || {});
    if (decisions.length) {
      const list = node("ul", null, "signal-tape");
      for (const [asset, decision] of decisions) {
        const line = node("li"),
          title = node("strong", asset),
          signal = state.signals?.[asset],
          badge = node(
            "span",
            actionName[signal] || "Sin lectura",
            "signal-tag",
          ),
          selected = state.screen?.[asset]?.selected;
        title.append(node("small", " / CHF"));
        badge.dataset.side = signal || "";
        const detail = node("div", null, "signal-reason");
        detail.append(
          node("span", reasons[decision] || "Resultado sin clasificar"),
        );
        const missing = state.screen?.[asset]?.provider_quorum?.missing;
        if (decision === "esperando_cuatro_qpu" && missing?.length)
          detail.append(node("small", "Faltan " + missing.join(", ")));
        if (selected)
          detail.append(
            node(
              "small",
              (rules[selected.rule] || "Regla seleccionada") +
                " · " +
                selected.window +
                " velas de 5 min · objetivo " +
                format(selected.target_pct) +
                " %",
            ),
          );
        line.append(title, badge, detail);
        list.append(line);
      }
      coreDetails.append(
        list,
        node("p", "Evaluación · " + timestamp(state.data_utc), "source"),
      );
    } else coreDetails.append(empty("Esperando la primera evaluación."));
    signals.append(coreDetails);
    box.append(signals);
    return box;
  }
  function liveControl(ctx) {
    const { state } = ctx;
    const journal = verdictRows(state);
    const sec = section("Control del bot");
    sec.classList.add("control-card");
    sec.append(
      node(
        "p",
        state.halted
          ? "Nuevas órdenes en pausa"
          : state.running
            ? state.quantum?.profile === "hardware_required" &&
              !physicalVerdict(state.quantum)
              ? journal.length
                ? "Analizando · verificación física por mercado"
                : "Analizando · esperando QPU físico"
              : state.quantum?.profile === "committee_async_qpu"
                ? physicalVerdict(state.quantum)
                  ? "Comité activo · medición QPU disponible"
                  : journal.length
                    ? "Comité activo · dictamen físico registrado"
                    : "Comité activo · sin dictamen QPU"
                : "Motor automático en marcha"
            : "Motor detenido",
        "status-line" + (state.running && !state.halted ? "" : " stopped"),
      ),
    );
    const action = node(
      "button",
      state.halted ? "Reanudar el motor" : "Pausar nuevas órdenes",
      "action",
    );
    action.type = "button";
    action.disabled = ctx.busy || !ctx.online;
    action.onclick = () => ctx.control(state.halted ? "resume" : "halt");
    const toolbar = node("div", null, "control-toolbar");
    toolbar.append(action, node("p", "Ciclo " + format(state.cycle), "control-cycle"));
    sec.append(toolbar);
    const lastFill = state.orders?.[0];
    if (lastFill) {
      const elapsed = (Date.parse(state.asof) - Date.parse(lastFill.at)) / 60000;
      const age = Number.isFinite(elapsed) && elapsed >= 0
        ? " · hace " + Math.floor(elapsed / 60) + " h " + Math.floor(elapsed % 60) + " min" : "";
      sec.append(node("p", "Última ejecución paper · " + (actionName[lastFill.side] || lastFill.side) +
        " " + (lastFill.market_key || lastFill.asset) + " · " + timestamp(lastFill.at) + age, "source"));
    }
    if (state.last_error)
      sec.append(node("p", "Última incidencia: " + state.last_error, "source"));
    sec.append(connectionView(state.quantum?.hardware?.connection, true));
    if (state.belenos_decisions)
      sec.append(belenosDecisionPanel(state.belenos_decisions, state.quantum_observer));
    for (const [provider, ledger] of Object.entries(state.provider_qpu_decisions || {}))
      sec.append(belenosDecisionPanel(ledger, state.quantum_observer, provider));
    sec.append(observerPanel(state.quantum_observer, true));
    if (journal.length) sec.append(verdictPanel(state, journal, false));
    return sec;
  }
  function canvasPlot(type, data, onLime = false) {
    const fig = node("figure", null, "chart");
    if (onLime) {
      fig.classList.add("capital-plot");
      const key = node("div", null, "capital-plot-key");
      key.append(
        node("strong", "Evolución observada"),
        node("span", format(data.length) + " lecturas"),
      );
      fig.append(key);
    }
    if (!data.length) {
      fig.append(empty("El gráfico se actualizará cuando haya observaciones."));
      return fig;
    }
    const canvas = node("canvas"),
      readout = node("figcaption", null, "chart-readout");
    const descriptions = {
      equity: "Puntos de patrimonio en CHF",
      allocation: "Distribución de la cartera en CHF",
      activity: "Barras de compras y ventas por activo",
    };
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", descriptions[type]);
    canvas.tabIndex = 0;
    fig.append(canvas, readout);
    if (onLime) {
      const observationValues = data.map((row) => Number(row.value_chf));
      const low = Math.min(...observationValues),
        high = Math.max(...observationValues);
      if (data.length > 1)
        fig.append(
          node(
            "span",
            low === high
              ? "Sin variación entre lecturas"
              : "Mínimo " +
                  format(low, money) +
                  " · Máximo " +
                  format(high, money) +
                  " CHF",
            "capital-range",
          ),
        );
    }
    let selected = type === "equity" ? data.length - 1 : 0,
      axisSpace = 62;
    const times =
      type === "equity" ? data.map((entry) => Date.parse(entry.at)) : [];
    const duration = times.at(-1) - times[0];
    const fraction = (index) =>
      duration > 0
        ? (times[index] - times[0]) / duration
        : data.length > 1
          ? index / (data.length - 1)
          : 0.5;
    function caption() {
      const r = data[selected];
      readout.textContent =
        type === "equity"
          ? timestamp(r.at) + " · " + format(r.value_chf, francs)
          : type === "allocation"
            ? r.asset + " · " + format(r.value_chf, francs)
            : r.asset + " · " + r.buys + " compras · " + r.sells + " ventas";
    }
    function draw() {
      if (!canvas.isConnected) return;
      const rect = canvas.getBoundingClientRect();
      const w = rect.width,
        h = rect.height;
      if (w < 5 || h < 5) return;
      const dpr = Math.min(devicePixelRatio || 1, 2);
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      const c = canvas.getContext("2d");
      c.scale(dpr, dpr);
      c.font = "11px Plex, monospace";
      c.lineWidth = 1;
      if (type === "allocation") {
        const total = data.reduce((a, r) => a + Number(r.value_chf), 0);
        if (total <= 0) {
          readout.textContent = "Sin saldo valorado.";
          return;
        }
        const r = Math.min(w, h) * 0.43;
        let angle = -Math.PI / 2;
        data.forEach((item, i) => {
          const end = angle + (Math.PI * 2 * Number(item.value_chf)) / total;
          c.beginPath();
          c.arc(w / 2, h / 2, r, angle, end);
          c.arc(w / 2, h / 2, r * 0.6, end, angle, true);
          c.closePath();
          c.fillStyle = colors[i % colors.length];
          c.fill();
          angle = end;
        });
        c.textAlign = "center";
        c.fillStyle = "#f2f0e8";
        c.font = "20px Instrument, sans-serif";
        c.fillText(format(total), w / 2, h / 2);
        c.font = "11px Plex, monospace";
        c.fillStyle = "#acbeb5";
        c.fillText("CHF", w / 2, h / 2 + 18);
      } else if (type === "equity") {
        const values = data.map((x) => Number(x.value_chf));
        let lo = Math.min(...values),
          hi = Math.max(...values);
        const pad =
          hi === lo ? Math.max(0.01, Math.abs(hi) * 0.0001) : (hi - lo) * 0.12;
        hi += pad;
        lo -= pad;
        const right = (axisSpace = Math.max(
            62,
            Math.ceil(
              Math.max(
                c.measureText(format(lo)).width,
                c.measureText(format(hi)).width,
              ),
            ) + 10,
          )),
          left = 5,
          top = 14,
          bottom = 20;
        const x = (i) => left + (w - left - right) * fraction(i);
        const y = (v) => top + ((hi - v) / (hi - lo)) * (h - top - bottom);
        c.textAlign = "left";
        c.fillStyle = onLime ? "#d9e3ca" : "#acbeb5";
        c.strokeStyle = onLime ? "#486044" : "#425950";
        const gridValues = onLime
          ? [...new Set([Math.min(...values), Math.max(...values)])]
          : Array.from({ length: 4 }, (_, i) => lo + ((hi - lo) * i) / 3);
        for (const val of gridValues) {
          c.setLineDash([2, 5]);
          c.beginPath();
          c.moveTo(left, y(val));
          c.lineTo(w - right, y(val));
          c.stroke();
          c.fillText(format(val), w - right + 5, y(val) + 4);
        }
        c.setLineDash([]);
        c.lineWidth = onLime ? 2.7 : 1.5;
        c.strokeStyle = colors[0];
        c.beginPath();
        values.forEach((v, i) =>
          i ? c.lineTo(x(i), y(v)) : c.moveTo(x(i), y(v)),
        );
        c.stroke();
        if (onLime && data.length > 1) {
          c.lineTo(x(data.length - 1), h - bottom);
          c.lineTo(x(0), h - bottom);
          c.closePath();
          const shade = c.createLinearGradient(0, top, 0, h - bottom);
          shade.addColorStop(0, "rgba(196,255,36,.42)");
          shade.addColorStop(1, "rgba(196,255,36,.025)");
          c.fillStyle = shade;
          c.fill();
        }
        values.forEach((v, i) => {
          if (onLime && i !== selected) return;
          if (
            values.length > 90 &&
            i % Math.ceil(values.length / 90) !== 0 &&
            i !== selected
          )
            return;
          c.beginPath();
          c.arc(x(i), y(v), i === selected ? 4 : 2, 0, Math.PI * 2);
          c.fillStyle = onLime
            ? "#efffb0"
            : i === selected
              ? "#f2f0e8"
              : colors[0];
          c.fill();
        });
        if (onLime && times.length > 1) {
          const clock = new Intl.DateTimeFormat("es-CH", {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          });
          c.fillStyle = "#c9d6c1";
          c.fillText(clock.format(times[0]), left, h - 2);
          c.textAlign = "right";
          c.fillText(clock.format(times.at(-1)), w - right, h - 2);
        }
      } else {
        const max = Math.max(1, ...data.flatMap((r) => [r.buys, r.sells]));
        const barSpace = (w - 24) / data.length;
        c.textAlign = "center";
        data.forEach((r, i) => {
          const center = 12 + barSpace * (i + 0.5);
          const width = Math.min(25, barSpace * 0.3);
          [r.buys, r.sells].forEach((value, j) => {
            const bh = (value * (h - 45)) / max;
            c.fillStyle = colors[j];
            c.fillRect(center + (j ? 1 : -width - 1), h - 24 - bh, width, bh);
          });
          c.fillStyle = "#acbeb5";
          c.fillText(r.asset, center, h - 7);
        });
      }
      caption();
    }
    function choose(i) {
      selected = Math.max(0, Math.min(data.length - 1, i));
      draw();
    }
    canvas.addEventListener("keydown", (ev) => {
      if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
        ev.preventDefault();
        choose(selected + (ev.key === "ArrowLeft" ? -1 : 1));
      }
    });
    canvas.addEventListener("pointermove", (ev) => {
      const box = canvas.getBoundingClientRect();
      const pos = ev.clientX - box.left;
      if (type === "allocation") {
        const angle =
          (Math.atan2(
            ev.clientY - box.top - box.height / 2,
            pos - box.width / 2,
          ) +
            Math.PI / 2 +
            2 * Math.PI) %
          (Math.PI * 2);
        const total = data.reduce((a, r) => a + Number(r.value_chf), 0);
        let sum = 0;
        const ix = data.findIndex((r) => {
          sum += Number(r.value_chf);
          return angle / (2 * Math.PI) <= sum / total;
        });
        if (ix >= 0) choose(ix);
      } else if (type === "equity") {
        const ratio = (pos - 5) / Math.max(1, box.width - axisSpace - 5);
        let closest = 0;
        for (let i = 1; i < data.length; i++)
          if (
            Math.abs(fraction(i) - ratio) < Math.abs(fraction(closest) - ratio)
          )
            closest = i;
        choose(closest);
      } else
        choose(
          Math.floor(((pos - 12) / Math.max(1, box.width - 24)) * data.length),
        );
    });
    let observer;
    fig.repaint = draw;
    fig.release = () => observer?.disconnect();
    requestAnimationFrame(() => {
      if (!fig.isConnected) return;
      observer = new ResizeObserver(draw);
      observer.observe(canvas);
      draw();
    });
    caption();
    return fig;
  }
  function marketCoverage(
    state,
    coverage = state.market_universe,
    showLink = true,
  ) {
    const card = section("Cobertura de mercados");
    card.classList.add("coverage-card");
    if (!coverage?.distinct) {
      card.append(empty("Esperando el primer lote público de instrumentos."));
      return card;
    }
    const desk = state.universe_strategy,
      reports = Object.entries(desk?.markets || {});
    const facts = node("dl", null, "coverage-facts");
    const counts = [
      ["Activos distintos", coverage.distinct],
      ["Productos por plaza", coverage.products],
      ["Mercados puntuados por el modelo en la última ronda", coverage.rate?.batch_model_scored],
      ["Activos con dos precios comparables", coverage.compared],
      ["Superan liquidez y diferencial", coverage.eligible],
      ["Candidatos tras costes", coverage.candidates],
      ["Activos con estudio intradía", desk?.evaluated],
      ["Propuestos para lote físico", desk?.physical_batch?.length],
      [
        "En espera de QPU",
        desk
          ? reports.filter(([, r]) => ["esperando_qpu", "esperando_cuatro_qpu"].includes(r.status)).length
          : null,
      ],
      ["Cierres de sesión comparados", coverage.daily_compared],
      ["Referencias de consulta", coverage.references],
    ];
    for (const [label, value] of counts) {
      const box = node("div");
      box.append(node("dt", label), node("dd", format(value)));
      facts.append(box);
    }
    card.append(
      facts,
      node(
        "p",
        "El filtro compara dos lecturas del mismo par. El motor estudia los candidatos y una selección rotativa de pares líquidos con velas y profundidad.",
        "source",
      ),
    );
    const admission = desk?.entry_calibration;
    if (admission) {
      const section = node("section", null, "entry-calibration"), protectedBuys = admission.buys_allowed === false;
      section.append(node("h3", "Compras intradía · seguimiento a 15 minutos"));
      const pilot = !protectedBuys && admission.graduated === false && Number.isFinite(admission.max_asset_pct) && admission.max_asset_pct > 0;
      const graduated = !protectedBuys && admission.graduated === true && admission.max_asset_pct === null;
      const unavailable = admission.status === "calibracion_no_disponible";
      section.append(node("p", unavailable
        ? "Compras en espera mientras se verifica la calibración. El motor puede seguir vendiendo."
        : protectedBuys ? "La política de admisión mantiene las compras automáticas en espera."
        : pilot ? "Piloto de compras automáticas en mercados ampliados. Se aplica un límite del " + format(admission.max_asset_pct) + " % por activo, sumando su posición en todas las plazas, salvo en rutas ya validadas."
        : graduated ? "Tamaño ordinario habilitado para compras automáticas en mercados ampliados. Siguen vigentes los filtros de señal, liquidez y riesgo."
        : "Compras sujetas a los filtros de señal, liquidez y riesgo."));
      if (!unavailable && (pilot || (protectedBuys && admission.graduated === false))) {
        const run = Number.isInteger(admission.positive_run) ? Math.min(3, Math.max(0, admission.positive_run)) : null;
        const prefix = run === null ? "Se requieren tres" : format(run) + " de 3";
        section.append(node("p", prefix + " bloques consecutivos de 15 minutos, sin solapamiento, con resultado neto positivo tras las comisiones vigentes para habilitar el tamaño ordinario."));
      }
      let detail = "Últimas 24 h · " + format(admission.proposals_24h || 0) + " propuestas · "
        + format(admission.paired_24h || 0) + " con entrada y salida valoradas.";
      if (admission.mean_net_bps != null)
        detail += " Último bloque, " + format(admission.mean_net_bps) + " pb netos por activo.";
      section.append(node("p", detail, "source"));
      card.append(section);
    }
    if (reports.length) {
      const rows = node("details");
      rows.append(node("summary", "Estudio del último lote"));
      const states = {
        espera: "Sin señal ejecutable",
        esperando_qpu: "En espera de QPU",
        caducada: "Dictamen caducado",
        ejecutada: "Ejecutada",
        ya_ejecutada: "Ya ejecutada",
        sin_datos: "Faltan datos",
        aplazada: "Aplazada",
        esperando_agentes: "En espera de agentes",
        riesgo_o_cartera_caducada: "Bloqueada por riesgo o cartera obsoleta",
        velas_sin_negociacion_confirmada: "Últimas velas sin negociación suficiente",
        esperando_ultimo_cierre_de_plaza: "Esperando el último cierre de la plaza",
        proteccion_calibracion: "Admisión de compra en espera",
        weekly_regime_protection: reasons.weekly_regime_protection,
      };
      rows.append(
        table(
          ["Producto", "Resultado", "Motivo"],
          reports.map(([k, r]) => [
            k,
            states[r.status] || reasons[r.status] || "En observación",
            r.provider_quorum?.missing?.length ? "Faltan " + r.provider_quorum.missing.join(", ")
              : reasons[r.reason] || r.reason || "—",
          ]),
          "",
        ),
      );
      card.append(rows);
    }
    if (Array.isArray(state.executions_by_market)) {
      const history = node("details", null, "market-executions");
      history.append(node("summary", "Ejecuciones por activo"));
      history.append(
        table(
          ["Activo / plaza", "Origen", "Compras", "Ventas"],
          state.executions_by_market.map((r) => [
            r.market_key || r.asset,
            r.origin === "manual" ? "Manual" : "Motor",
            format(r.buys),
            format(r.sells),
          ]),
          "La cartera todavía no ha registrado compras ni ventas.",
        ),
      );
      card.append(history);
    }
    if (showLink) {
      const link = node("a", "Abrir buscador de mercados →", "coverage-link");
      link.href = "#mercados";
      card.append(link);
    }
    return card;
  }
  function overview(ctx) {
    const { state, stats, agents } = ctx;
    const grid = node("div", null, "overview qunbit-board"),
      core = node("div", null, "board-stack"),
      side = node("div", null, "board-stack");
    const intro = node("section", null, "portfolio-card capital-sheet");
    intro.append(node("h2", "Patrimonio", "capital-title"));
    const amount = node(
      "div",
      format(state.equity_chf, money),
      "portfolio-value",
    );
    amount.append(node("small", "CHF"));
    const balance = node("div", null, "capital-balance");
    const outcome = node("div", null, "capital-net " + tone(state.pnl_chf));
    outcome.append(
      node("small", "Resultado neto"),
      node("strong", format(state.pnl_chf, francs)),
    );
    if (Number.isFinite(state.pnl_chf) && state.capital_chf > 0) {
      const ratio = state.pnl_chf / state.capital_chf;
      outcome.append(
        node(
          "span",
          (ratio > 0 ? "+" : "") + percentage(ratio, 3) + " del capital",
        ),
      );
    }
    balance.append(amount, outcome);
    intro.append(balance);
    intro.append(node("p", "Desde la primera lectura registrada", "source"));
    intro.append(canvasPlot("equity", stats.equity, true));
    const metrics = node("div", null, "metrics");
    metrics.append(
      metric("Capital aportado", format(state.capital_chf, francs)),
      metric("Efectivo", format(state.cash_chf, francs)),
      metric(
        "Posiciones",
        format(
          state.equity_chf == null || state.cash_chf == null
            ? null
            : state.equity_chf - state.cash_chf,
          francs,
        ),
      ),
    );
    intro.append(metrics);
    const hold = section("Posiciones");
    hold.append(assets(state));
    const screen = algorithm(state, stats, ctx.productPanel);
    screen.classList.add("scan-card");
    core.append(marketCoverage(state), screen, hold);
    const activity = section("Últimas ejecuciones");
    activity.classList.add("orders-card");
    if (stats.activity?.length) {
      const buys = stats.activity.reduce((total, row) => total + row.buys, 0);
      const sells = stats.activity.reduce((total, row) => total + row.sells, 0);
      const split = node("div", null, "trade-split");
      split.append(
        metric("Compras", format(buys)),
        metric("Ventas", format(sells)),
      );
      const total = buys + sells;
      const track = node("div", null, "trade-track");
      track.setAttribute("aria-hidden", "true");
      if (total) {
        for (const [side, count] of [
          ["buy", buys],
          ["sell", sells],
        ]) {
          if (count) {
            const segment = node("i", null, side);
            segment.style.flexGrow = String(count);
            track.append(segment);
          }
        }
      }
      activity.append(split, track);
    }
    if (!state.orders.length)
      activity.append(empty("Esperando la primera ejecución."));
    else {
      const list = node("ul", null, "execution-list");
      state.orders.slice(0, 3).forEach((o) => {
        const li = node("li");
        li.append(
          node(
            "strong",
            (actionName[o.side] || o.side) +
              " " +
              o.asset +
              " · " +
              format(o.gross_chf, francs),
          ),
          node(
            "p",
            timestamp(o.at) + " · Comisión " + format(o.fee_chf, francs),
            "source",
          ),
        );
        list.append(li);
      });
      activity.append(list);
    }
    const activityLink = node("a", "Ver actividad →");
    activityLink.href = "#actividad";
    activity.append(activityLink);
    const agentSection = section("Agentes evaluados");
    agentSection.classList.add("agent-tile");
    const count = node(
      "p",
      format(agents.filter((a) => a.runs > 0).length),
      "agent-count",
    );
    count.append(node("small", " / " + format(agents.length)));
    const matrix = node("div", null, "agent-matrix");
    matrix.setAttribute("aria-hidden", "true");
    agents.forEach((a) => {
      const cell = node("span", null, a.runs > 0 ? "evaluated" : "pending");
      cell.title = a.name + " · " + format(a.runs) + " evaluaciones";
      matrix.append(cell);
    });
    agentSection.append(count, matrix);
    const link = node("a", "Ver evaluaciones →");
    link.href = "#agentes";
    agentSection.append(link);
    const feed = section("Datos de mercado");
    feed.classList.add("market-feeds");
    const venues = state.market_universe?.venues || {};
    const available = Object.entries(venues).filter(([, v]) => v.fresh);
    feed.append(
      node("h3", "Escáner por plaza"),
      node(
        "p",
        available.length
          ? available.length +
              (available.length === 1
                ? " plaza con cotizaciones recientes"
                : " plazas con cotizaciones recientes")
          : "Esperando una lectura vigente de los mercados.",
      ),
    );
    const venueNames = { kraken: "Kraken", gate: "Gate", mexc: "MEXC" };
    const venueRows = Object.entries(venues).map(([v, row]) => [
      venueNames[v] || v,
      row.fresh
        ? row.failed
          ? "Lote vigente · última consulta fallida"
          : "Lote vigente"
        : row.received_at
          ? "Lote caducado"
          : "Sin lote",
      format(row.observations),
      connectionTime(row.received_at) || "—",
    ]);
    if (venueRows.length)
      feed.append(
        table(["Plaza", "Estado", "Productos", "Recepción"], venueRows, "", [
          2,
        ]),
      );
    feed.append(
      node("h3", "Libros de la cartera base en CHF"),
      node("p", state.source || "Fuente pendiente."),
      node("p", "Ciclo de valoración · " + timestamp(state.asof), "source"),
    );
    if (Object.keys(state.books || {}).length)
      feed.append(
        table(
          ["Par", "Compra CHF", "Venta CHF"],
          Object.entries(state.books).map(([asset, b]) => [
            asset + "/CHF",
            format(b.bid, precise),
            format(b.ask, precise),
          ]),
          "",
          [1, 2],
        ),
      );
    const health = state.feed_health;
    if (health?.events_received != null)
      feed.append(
        node(
          "p",
          format(health.events_received) + " eventos de mercado recibidos",
          "source",
        ),
      );
    if (health?.last_event_at)
      feed.append(
        node(
          "p",
          "Último evento · " + timestamp(health.last_event_at),
          "source",
        ),
      );
    core.prepend(intro);
    side.append(liveControl(ctx), agentSection, activity, feed);
    grid.append(core, side);
    return grid;
  }
  function lifetime(stats) {
    const data = stats.lifetime,
      panel = node("div", null, "lifetime");
    if (!data) {
      panel.append(
        empty("El servidor aún no ha publicado los totales históricos."),
      );
      return panel;
    }
    const perf = section("Resultado neto total");
    const value = node(
      "div",
      format(data.pnl_chf),
      "portfolio-value " + tone(data.pnl_chf),
    );
    value.dataset.metric = "pnl_chf";
    value.append(node("small", "CHF"));
    perf.append(
      value,
      node(
        "p",
        "Patrimonio valorado menos aportaciones, con comisiones, diferencial y deslizamiento incluidos.",
        "source",
      ),
    );
    const history = section("Operativa desde el inicio");
    const metrics = node("div", null, "totals");
    for (const [field, label] of [
      ["opportunity_count", "Combinaciones evaluadas en la cartera base"],
      ["buys", "Compras ejecutadas"],
      ["sells", "Ventas ejecutadas"],
      ["tradable_count", "Alternativas operables"],
      ["decision_count", "Decisiones por activo"],
      ["cycles", "Ciclos evaluados"],
    ]) {
      const el = metric(label, format(data[field]));
      el.dataset.metric = field;
      metrics.append(el);
    }
    history.append(
      metrics,
      node(
        "p",
        "Una ejecución virtual registra una compra o una venta. Varias combinaciones analizadas pueden conducir a una única decisión por activo.",
        "source",
      ),
    );
    const evidence = section("Base de cálculo");
    const dl = node("dl", null, "detail-list");
    for (const [label, v] of [
      ["Fuente de mercado", data.source],
      ["Primera observación", timestamp(data.since)],
      [
        "Inicio del recuento de candidatos",
        timestamp(data.opportunities_since),
      ],
      ["Última observación", timestamp(data.asof)],
      ["Capital aportado", format(data.capital_chf, francs)],
      ["Patrimonio valorado", format(data.equity_chf, francs)],
      ["Comisiones acumuladas", format(data.fees_chf, francs)],
    ]) {
      dl.append(node("dt", label), node("dd", v ?? "—"));
    }
    evidence.append(dl);
    if (!data.since)
      history.append(
        empty("Aún no se han registrado ciclos con datos de mercado en vivo."),
      );
    panel.append(perf, ownerPerformance(stats.owner_performance), history, evidence);
    return panel;
  }
  function studyWeights(weights) {
    if (!Array.isArray(weights) || weights.length !== 3 ||
        !weights.every(w => Number.isFinite(w) && w >= 0 && w <= 1)) return null;
    return ["BTC", "ETH", "PAXG"].map((asset, i) => asset + " " + percentage(weights[i])).join(" · ");
  }
  function diversifiedStudy(study) {
    const panel = section("Estudio semanal en CHF");
    panel.classList.add("weekly-study");
    panel.append(node("p", "Cuatro carteras paper independientes comparan la asignación a BTC, ETH y PAXG. Cada una parte de 10.000 CHF.", "study-description"));
    if (!study) {
      panel.append(empty("Esperando la primera observación del estudio."));
      return panel;
    }
    const values = node("div", null, "study-values");
    for (const [key, name] of [
      ["hybrid", "Comité con QPU"], ["classical_exact", "Óptimo clásico"],
      ["trend", "Tendencia semanal"], ["passive", "Cartera pasiva"],
    ]) values.append(metric(name, format(study.weekly_equity_chf?.[key], francs)));
    panel.append(node("h3", "Patrimonio al cierre semanal"), values);
    const targets = studyWeights(study.weekly_targets), measured = studyWeights(study.hardware_weights);
    const accepted = ["accepted", "decision_fisica_fijada"].includes(study.hardware_status)
      && Boolean(study.job_id && measured);
    const hardware = accepted ? "Dictamen físico registrado" : ({
      queued: "Propuesta en cola local", submitting: "Enviando la propuesta a IBM",
      pending: "Trabajo en IBM pendiente de resultado", failed: "Trabajo fallido",
      inconclusive: "Medición inconclusa", expired: "Plazo del dictamen vencido",
      unconfigured: "Hardware sin configurar", budget_limit: "Esperando cuota de IBM",
      invalid_evidence: "Recibo sin verificar", physical_disabled: "Modo local",
    }[study.hardware_status] || "Sin dictamen físico verificable");
    const detail = node("dl", null, "study-readings");
    const add = (label, text) => {
      const row = node("div");
      row.append(node("dt", label), node("dd", text));
      detail.append(row);
    };
    add("Objetivos semanales de tendencia", targets || "Esperando los cierres de mercado");
    add("IBM Quantum", hardware);
    if (accepted) add("Pesos del dictamen registrado", measured);
    if (study.job_id) add("Trabajo de IBM", study.job_id);
    if (study.week_end) add("Cierre del plan", timestamp(study.week_end));
    if (study.observed_at) add("Observado en el HP", timestamp(study.observed_at));
    if (study.execution_due) add("Ejecución prevista del plan", timestamp(study.execution_due));
    add("Revisiones ejecutadas", format(study.completed_reviews));
    if (study.last_execution) add("Última ejecución del plan", timestamp(study.last_execution));
    if (study.status === "esperando_datos")
      panel.append(node("p", "Esperando datos para actualizar el estudio.", "source"));
    panel.append(detail);
    return panel;
  }
  function ownerPerformance(data) {
    const box = section("Resultado del intervalo observado");
    box.classList.add("owner-performance");
    const valid = ["available", "stale"].includes(data?.status) && data?.interval;
    if (!valid) {
      box.append(empty(data?.status === "unavailable"
        ? "La última publicación del titular no se ha podido verificar."
        : "Todavía no hay un intervalo publicado por el monitor del titular."));
      return box;
    }
    const cents = (n) => Number.isSafeInteger(n) ? format(n / 100, francs) : "—";
    const i = data.interval, fees = data.fees, pair = data.pair;
    const rows = (parent, values) => {
      const list = node("dl", null, "performance-values");
      for (const [label, value] of values) list.append(node("dt", label), node("dd", value));
      parent.append(list);
    };
    const period = node("div", null, "performance-period");
    period.append(node("span", (data.status === "stale" ? "Informe desactualizado" : "Corte del monitor"),
      data.status === "stale" ? "performance-alert" : "performance-tag"),
      node("span", timestamp(i.start) + " → " + timestamp(i.end) + " · hora local"));
    const body = node("div", null, "performance-body"), main = node("div", null, "performance-owner");
    main.append(node("h3", "Cartera paper del titular"), node("strong", cents(i.owner_pnl_cents),
      "performance-pnl " + tone(i.owner_pnl_cents)), node("span", "P/L tras comisiones, excluidas las aportaciones"));
    rows(main, [["Conservar CHF en el intervalo", cents(i.cash_pnl_cents)],
      ["P/L acumulado antes del corte", cents(i.inherited_pnl_cents)],
      ["Aportaciones del intervalo", cents(i.contributions_cents)]]);
    main.append(node("p", i.fresh_samples + "/" + i.expected_samples + " muestras previstas con posiciones valoradas a precios recientes."
      + (i.source_state === "stale" ? " La variación incluye marcas antiguas en los extremos del intervalo."
        : i.source_state === "missing" ? " Faltan precios en los extremos del intervalo." : "")
      + (i.duration_seconds < 86400 ? " El seguimiento aún no cubre un día completo." : ""), "source"));
    const paired = node("div", null, "performance-comparison");
    paired.append(node("h3", "Operar o conservar posiciones"));
    if (pair?.latest) {
      const last = pair.latest, full = pair.complete;
      paired.append(node("p", "Inventario fijado el " + timestamp(pair.start) + ". Las posiciones abiertas se valoran al punto medio entre compra y venta. Vender toda la posición depende del volumen disponible al precio comprador."),
        node("p", (data.pair_stale ? "Lectura anterior del " : "Última lectura del ") + timestamp(last.at) + " · "
          + (last.total == null ? "cobertura sin verificar" : last.covered + "/" + last.total + " activos")
          + (last.full ? "." : ". Ese corte carece de P/L emparejado."), last.full && !data.pair_stale ? "source" : "performance-alert"));
      if (full) {
        paired.append(node("p", "Último par completo · " + timestamp(full.at) + " · " + full.covered + "/" + full.total + " activos", "performance-caption"));
        rows(paired, [["Cartera operada", cents(full.owner_cents)], ["Inventario conservado", cents(full.frozen_cents)],
          ["Efectivo en CHF", cents(full.cash_cents)], ["Operar menos conservar", cents(full.excess_cents)]]);
      } else paired.append(node("p", "Aún no hay una valoración completa de ambas carteras.", "source"));
    } else paired.append(node("p", "Todavía no hay precios emparejados para el inventario inicial.", "source"));
    const depth = pair?.liquidity;
    paired.append(node("h4", "Volumen al mejor precio comprador"));
    if (depth?.owner && depth?.frozen) {
      paired.append(node("p", "Libros observados el " + timestamp(depth.at) + " · hora local", "performance-caption"));
      for (const [label, result] of [["Cartera operada", depth.owner], ["Inventario conservado", depth.frozen]]) {
        const capacity = result.volume === "insufficient"
          ? "Volumen insuficiente en " + result.short_legs + (result.short_legs === 1 ? " punta" : " puntas")
          : result.volume === "sufficient" ? "Volumen suficiente en las puntas" : "Cobertura de volumen incompleta";
        paired.append(node("p", label + " · " + capacity));
        if (Number.isSafeInteger(result.net_cash_cents)) {
          paired.append(node("p", "Efectivo neto estimado al liquidar · " + cents(result.net_cash_cents), "source"));
        }
      }
    } else paired.append(node("p","Sin lectura de profundidad para este corte.","source"));
    body.append(main, paired);
    box.append(period,body);
    const cost = node("div", null,"performance-fees");
    cost.append(node("h3","Sensibilidad a comisiones"));
    if (fees?.total > 0) {
      cost.append(node("p", fees.covered + "/" + fees.total + " recibos identificados. Comisiones contabilizadas en el intervalo "
        + cents(fees.booked_cents) + "."));
      if (Number.isSafeInteger(fees.scenario_pnl_cents)) {
        rows(cost,[["Comisión del escenario",cents(fees.scenario_fee_cents)],["P/L con esa comisión",cents(fees.scenario_pnl_cents)]]);
        cost.append(node("p","El escenario sustituye la comisión contabilizada y mantiene cantidades, precios y posiciones."
          + (fees.reconstructed ? " Se reconstruyó la tarifa de " + fees.reconstructed + (fees.reconstructed === 1 ? " recibo." : " recibos.") : ""), "source"));
      } else cost.append(node("p","La cobertura de recibos o precios impide calcular un P/L alternativo para todo el intervalo.","source"));
    } else cost.append(node("p",fees ? "Sin ejecuciones en el intervalo." : "No se dispone de recibos verificados en este corte.","source"));
    box.append(cost);
    return box;
  }
  function statistics(ctx) {
    const { state, stats } = ctx;
    const out = node("div");
    const summary = node("div", null, "metrics");
    summary.append(
      metric("Ejecuciones", format(stats.fills)),
      metric("Ciclos", format(stats.cycles)),
      metric("Comisiones", format(stats.fees_chf, francs)),
      metric(
        "Resultado neto",
        format(stats.pnl_chf, francs),
        tone(stats.pnl_chf),
      ),
    );
    const owner = section("Cartera del titular");
    owner.append(summary);
    const risk = state?.aggregate_risk;
    if (risk) {
      const riskBox = node("div", null, "owner-risk");
      riskBox.append(node("h3", "Riesgo agregado"));
      const readings = node("div", null, "risk-readings");
      const equity = state.equity_chf;
      const ratio = Number.isFinite(risk.non_chf_chf) && equity > 0
        ? " · " + percentage(risk.non_chf_chf / equity) : "";
      readings.append(
        metric("Exposición fuera de CHF", format(risk.non_chf_chf, francs) + ratio),
        metric("Techo de exposición", percentage(risk.max_non_chf_pct == null ? null : risk.max_non_chf_pct / 100)),
        metric("Disponible para nuevas compras", format(risk.spendable_chf, francs)),
        metric("Caída máxima de sesión", percentage(risk.session_drawdown_limit_pct == null ? null : risk.session_drawdown_limit_pct / 100)),
      );
      riskBox.append(readings);
      if (risk.stopped_at) riskBox.append(node("p",
        "Compras suspendidas en la sesión UTC del " + (risk.session_day_utc || "—")
        + " desde " + timestamp(risk.stopped_at) + " (hora local).", "source"));
      owner.append(riskBox);
    }
    const equ = section("Evolución del patrimonio del titular");
    equ.append(canvasPlot("equity", stats.equity));
    const split = node("div", null, "split");
    const exposure = section("Distribución por activo");
    exposure.append(canvasPlot("allocation", stats.allocation));
    const legend = node("ul", null, "keylist");
    stats.allocation.forEach((row) => {
      const item = node("li");
      const key = node("span");
      key.append(node("i", null, "swatch"), document.createTextNode(row.asset));
      item.append(key, node("span", format(row.value_chf, francs), "mono"));
      legend.append(item);
    });
    exposure.append(legend);
    const bars = section("Compras y ventas");
    bars.append(
      canvasPlot("activity", stats.activity),
      table(
        ["Activo", "Compras", "Ventas"],
        stats.activity.map((r) => [r.asset, r.buys, r.sells]),
        "Esperando operaciones.",
        [1, 2],
      ),
    );
    split.append(exposure, bars);
    out.append(ownerPerformance(stats.owner_performance), owner, diversifiedStudy(state?.diversified_study), equ, split);
    return out;
  }
  function agentStatus(a) {
    return (
      {
        funcional: "Evaluado",
        pendiente: "Pendiente",
        suspendido: "Suspendido",
        "sin datos": "Sin datos",
        error: "Error de cálculo",
        obsoleto: "Datos caducados",
      }[a.status] ||
      a.status ||
      "Pendiente"
    );
  }
  function percentage(value, digits = 2) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return new Intl.NumberFormat("es-CH", {
      style: "percent",
      maximumFractionDigits: digits,
    }).format(value);
  }
  function weeklyBudget(label, decision) {
    const policy = decision?.weekly_policy;
    const modes = { pilot: "piloto", adaptive: "adaptativo", validated: "validado" };
    if (!policy || !Object.hasOwn(modes,policy.budget_mode)) return null;
    const box = node("details",null,"weekly-budget");
    box.dataset.verdictDisclosure = "weekly:" + label;
    box.append(node("summary", label + " · presupuesto " + modes[policy.budget_mode]));
    const figures = node("dl",null,"performance-values");
    const percent = (v) => Number.isFinite(v) ? format(v) + " %" : null;
    const cap = (v) => v === null && policy.budget_mode === "validated" ? "Sin cupo semanal" : percent(v);
    for (const [label,value] of [
      ["Objetivo semanal del activo",percent(policy.weekly_asset_pct)],
      ["Objetivo semanal de la cesta cripto",percent(policy.weekly_basket_pct)],
      ["Techo efectivo del activo",cap(policy.cap_pct)],
      ["Techo efectivo de la cesta cripto",policy.weekly_basket_pct == null && policy.crypto_cap_pct == null ? null : cap(policy.crypto_cap_pct)],
      ["Margen combinado disponible", Number.isFinite(decision.weekly_available_chf) ? format(decision.weekly_available_chf,francs) : null],
      ["Factor del comité", Number.isFinite(policy.committee_factor) ? format(policy.committee_factor) + " ×" : null],
      ["Días con resultado positivo / negativo", Number.isInteger(policy.positive_blocks) && Number.isInteger(policy.negative_blocks) ? format(policy.positive_blocks) + " / " + format(policy.negative_blocks) : null],
    ]) if (value !== null) figures.append(node("dt",label),node("dd",value));
    box.append(figures,node("p", "Una señal de compra todavía debe cubrir los costes, encontrar volumen disponible y superar los límites de riesgo.", "source"));
    if (policy.budget_mode === "validated")
      box.append(node("p", "Esta ruta está validada y puede usar el tamaño ordinario durante el piloto.", "source"));
    const room = decision.weekly_available_chf;
    const minGap = decision.weekly_min_gap_chf;
    if (room === 0)
      box.append(node("p", "El margen combinado para nuevas compras está agotado.", "source"));
    else if (Number.isFinite(room) && room > 0 && Number.isFinite(minGap) && minGap > room)
      box.append(node("p", "El margen disponible queda por debajo del umbral de rebalanceo de " + format(minGap,francs)
        + ". El motor comprueba la distancia entre la posición y su objetivo. Si alcanza ese umbral, ajusta la orden al efectivo y a la profundidad.", "source"));
    const blocked = decision.rejected;
    if (blocked && ["size","cost_or_edge","signal_cost"].every((key) => Number.isInteger(blocked[key]) && blocked[key] >= 0)) {
      box.append(node("p", "El cribado descartó " + format(blocked.size) + " hipótesis por tamaño, saldo o mínimos y "
        + format(blocked.cost_or_edge + blocked.signal_cost) + " por una señal insuficiente tras costes.", "source"));
    }
    if (policy.source === "weekly_physical" && policy.job_id)
      box.append(node("p","El objetivo semanal incorpora un trabajo físico de QPU. La señal intradía se comprueba por separado.","source"));
    else box.append(node("p","La política semanal fija el presupuesto. El motor intradía registra por separado si la orden recibió un dictamen de QPU.","source"));
    return box;
  }
  function technicalReport(a, state) {
    const report = a.last_result?.metrics;
    const budgets = Object.entries(state.screen || {}).flatMap(([asset,decision]) => {
      const item = weeklyBudget(asset,decision);
      return item ? [item] : [];
    });
    if (!report?.signals && !budgets.length) return null;
    const box = node("section", null, "analyst-detail technical-reading");
    if (budgets.length) {
      box.append(node("h3","Presupuesto semanal por activo"),...budgets);
    }
    if (!report?.signals) return box;
    box.append(node("h3", "Señales por activo"));
    if (report.threshold != null)
      box.append(
        node(
          "p",
          "El agente compara el último precio con el de hasta cinco intervalos anteriores. Mantiene si la variación absoluta queda por debajo de " +
            percentage(report.threshold, 3) +
            ".",
        ),
      );
    box.append(
      table(
        ["Par", "Señal del informe", "Variación", "Última decisión del motor"],
        ["BTC", "ETH", "EUR", "USD"].map((asset) => [
          asset + "/CHF",
          actionName[report.signals[asset]] || "Sin lectura",
          percentage(report.change?.[asset], 3),
          reasons[state.decisions?.[asset]] || "Sin decisión publicada",
        ]),
        "Sin señal publicada.",
        [2],
      ),
    );
    if (state.signal_cycle != null)
      box.append(
        node(
          "p",
          "El motor usó las señales del ciclo " +
            state.signal_cycle +
            " para su decisión del " +
            timestamp(state.data_utc) +
            (String(a.last_cycle) === String(state.signal_cycle)
              ? "."
              : ". El informe mostrado es del ciclo " +
                (a.last_cycle ?? "sin identificar") +
                "."),
          "source",
        ),
      );
    return box;
  }
  function physicalVerdict(quantum) {
    const hw = quantum?.hardware;
    return Boolean(
      hw?.physical &&
        hw.applicable &&
        hw.status === "completed" &&
        hw.backend &&
        hw.job_id &&
        hw.shots > 0 &&
        hw.completed_at &&
        hw.source === "qpu",
    );
  }
  function connectionTime(value) {
    if (!value) return null;
    if (typeof value === "number") {
      const d = new Date(value * 1000);
      return Number.isFinite(d.getTime()) ? timestamp(d.toISOString()) : null;
    }
    return typeof value === "string" && Number.isFinite(Date.parse(value))
      ? timestamp(value)
      : null;
  }
  function connectionView(connection, compact = false) {
    const panel = node("section", null, "ibm-connection"),
      c = connection || {};
    const labels = {
      available: "Procesador disponible",
      queued: "Trabajo en cola",
      running: "Trabajo en ejecución",
      submitting: "Enviando trabajo",
      quota_exhausted: "Cuota agotada",
      connecting: "Conectando",
      unconfigured: "Cuenta pendiente de configurar",
      credentials_required: "Se requiere renovar el acceso",
      open_plan_required: "Se requiere el plan gratuito",
      reconnecting: "Reconectando",
      quota_unverified: "Cuota pendiente de verificar",
    };
    const name = labels[c.status] || "Sin lectura del servicio";
    panel.dataset.status = Object.hasOwn(labels, c.status)
      ? c.status
      : "unknown";
    panel.append(
      node(compact ? "strong" : "h4", "Conexión con IBM Quantum"),
      node("p", name, "ibm-state"),
    );
    const details = node("dl", null, "qpu-record");
    const id = (value) =>
      typeof value === "string" && /^[A-Za-z0-9._-]{1,80}$/.test(value)
        ? value
        : null;
    const values = [
      [
        "Última respuesta de IBM",
        connectionTime(c.last_contact_at) || "Pendiente de confirmación",
      ],
    ];
    const schedule = c.schedule;
    if (schedule && c.connected) {
      const stages = {
        awaiting_candidate: "Esperando una candidatura con datos vigentes",
        submitted: "Trabajo enviado a IBM",
        awaiting_close: "Esperando nuevas velas para completar la medición a tiempo",
        quota_reserve: "Turno espaciado para conservar la cuota gratuita",
        insufficient_quota: "Cuota inferior al tiempo estimado del trabajo",
        readout_completed: "Lectura recibida para evaluar por mercado",
        readout_expired: "El trabajo terminó después de vencer sus datos",
        readout_failed: "El último trabajo no produjo una lectura válida",
      };
      if (stages[schedule.stage]) values.push(["Próxima medición", stages[schedule.stage]]);
      if (schedule.next_at) values.push(["Próxima revisión prevista", connectionTime(schedule.next_at)]);
    }
    if (!compact)
      values.push(
        ["Fuente", "IBM Quantum Runtime"],
        [
          "Conectividad",
          c.connected === true
            ? "Servicio accesible"
            : c.connected === false
              ? "Sin conexión confirmada"
              : "Sin lectura",
        ],
        ["Último intento", connectionTime(c.last_attempt_at)],
        ["Procesador consultado", id(c.backend)],
        [
          "Cuota restante",
          Number.isFinite(c.quota_remaining_s)
            ? format(c.quota_remaining_s) + " s"
            : null,
        ],
      );
    values.push(
      ["Trabajo activo", id(c.active_job_id)],
      ["Próximo intento", connectionTime(c.next_retry_at)],
    );
    if (c.status === "reconnecting")
      values.push([
        "Incidencia",
        Number.isSafeInteger(c.consecutive_failures) &&
        c.consecutive_failures > 0
          ? format(c.consecutive_failures) +
            " intentos consecutivos sin respuesta válida"
          : "La última consulta no obtuvo una respuesta válida.",
      ]);
    for (const [label, value] of values)
      if (value) {
        const pair = node("div");
        pair.append(node("dt", label), node("dd", value));
        details.append(pair);
      }
    panel.append(details);
    if (!compact && typeof c.reason === "string" && c.reason.length <= 240)
      panel.append(node("p", c.reason, "source"));
    return panel;
  }
  const journalArrival = new WeakMap();
  function observerPanel(report, compact = false) {
    const panel = node(compact ? "details" : "section", null, "pool-report");
    const providers = Array.isArray(report?.providers) ? report.providers : [];
    const ready = providers.filter((p) => p.ready === true).length;
    if (compact) {
      panel.dataset.verdictDisclosure = "observador-cuantico";
      const summary = node("summary", "Otros proveedores cuánticos");
      if (providers.length) summary.append(node("small", ready + " de " + providers.length + " preparados"));
      panel.append(summary);
    } else {
      panel.append(node("h4", "Otros proveedores cuánticos"));
    }
    panel.append(node("p", "El observador recoge las mediciones físicas. Cada dictamen vigente puede limitar una compra o una venta. El panel registra las cantidades con y sin cada proveedor.", "source"));
    const when = connectionTime(report?.updated_at);
    if (when) panel.append(node("p", "Última lectura del HP · " + when, "source"));
    if (!providers.length) {
      panel.append(node("p", "Pendiente del informe de proveedores del HP."));
      return panel;
    }
    const list = node("ul", null, "pool-providers");
    for (const p of providers) {
      const item = node("li");
      const head = node("div", null, "pool-provider-head");
      const status = node("span", p.state, "pool-provider-state");
      if (p.ready === true) status.classList.add("ready");
      head.append(node("strong", p.provider), status);
      item.append(head);
      if (p.reason) item.append(node("p", p.reason, "source"));
      const facts = [
        ["Procesador", p.backend],
        ["Trabajo", p.job_id],
        ["Disparos validados", p.shots > 0 ? format(p.shots) : null],
        ["Estado más frecuente", p.agreement === true ? "Coincide con el óptimo clásico" :
          p.agreement === false ? "Difiere del óptimo clásico" : null],
      ];
      const values = node("dl", null, "qpu-record");
      for (const [label, value] of facts) {
        if (value) {
          const pair = node("div");
          pair.append(node("dt", label), node("dd", value));
          values.append(pair);
        }
      }
      if (values.childElementCount) item.append(values);
      list.append(item);
    }
    panel.append(list);
    return panel;
  }
  function verdictRows(state) {
    const ledger = state.physical_verdicts;
    const accepted = (r) =>
      r?.accepted === true &&
      r.market_key &&
      r.backend &&
      r.job_id &&
      r.target_pct != null &&
      Number.isFinite(Number(r.target_pct)) &&
      Number.isFinite(r.known_at) &&
      Number.isFinite(r.expires_at) &&
      r.outcome !== "lectura_inconclusa";
    return [
      ledger?.latest,
      ...(Array.isArray(ledger?.recent) ? ledger.recent : []),
    ].filter(accepted);
  }
  function verdictMarket(key) {
    const [venue, ...parts] = key.split(":");
    const name =
      {
        kraken: "Kraken",
        gate: "Gate",
        mexc: "MEXC",
        alpaca_iex: "Alpaca IEX",
      }[venue] || venue;
    return parts.length
      ? parts.join(":").replaceAll("_", "/") + " · " + name
      : key;
  }
  function belenosDecisionPanel(ledger, observer, provider = "Belenos") {
    const box = node("section", null, "belenos-decisions");
    box.append(node("h4", "Decisiones con " + provider));
    const row = ledger.latest_change || ledger.latest;
    if (!row) {
      const last = ledger.measurement;
      if (!last) {
        const active = observer?.providers?.find(p => p.mode === "paper" && (provider === "Belenos" ? p.backend === "qpu:belenos" : p.provider === provider));
        if (active?.instrument && active.job_id) {
          box.append(node("strong", actionName[active.side] + " · " + belenosMarket(active.instrument)),
            node("p", active.state + " · " + (active.reason || "")),
            node("p", "Trabajo " + active.job_id + " · Caducidad " + connectionTime(active.valid_until), "source"));
        } else {
          box.append(node("p", "Pendiente de la primera decisión paper con una medición vigente de " + provider + ".", "source"));
        }
        return box;
      }
      box.append(node("strong", actionName[last.side] + " · " + belenosMarket(last.instrument)),
        node("p", !last.accepted ? "Medición inconclusa. El comité conserva su decisión."
          : last.expired ? "Ventana de decisión cerrada sin intervención registrada."
            : "Medición aceptada. Pendiente de una decisión con la misma señal."),
        node("p", "Trabajo " + last.job_id + " · Recibido " + connectionTime(last.received)
          + " · Caducidad " + connectionTime(last.expires), "source"));
      return box;
    }
    const side = row.side === "buy" ? "Compra" : "Venta";
    box.append(node("strong", side + " · " + belenosMarket(row.instrument)));
    const units = (qty) => String(qty).replace(".", ",");
    const effect = row.changed
      ? Number(row.after_qty) === 0 ? side + " vetada" : "Cantidad ajustada"
      : "Cantidad confirmada sin cambios";
    box.append(node("p", effect + " · " + connectionTime(row.evaluated)));
    const facts = node("dl", null, "qpu-record");
    for (const [label, value] of [
      ["Sin " + provider, units(row.before_qty)],
      ["Con " + provider, units(row.after_qty)],
      ["Medición recibida", connectionTime(row.received)],
      ["Vigente hasta", connectionTime(row.expires)],
      ["Trabajo físico", row.job_id],
      ["Orden paper", row.order_id],
    ]) {
      if (value == null) continue;
      const field = node("div");
      field.append(node("dt", label), node("dd", value));
      facts.append(field);
    }
    box.append(facts);
    return box;
  }
  function belenosMarket(key) {
    return key.includes(":") ? verdictMarket(key) : key + "/CHF · Kraken";
  }
  function verdictPanel(state, rows, full) {
    const ledger = state.physical_verdicts,
      first = rows[0];
    if (!journalArrival.has(ledger))
      journalArrival.set(ledger, performance.now());
    const stamp = Date.parse(ledger.checked_at || ledger.asof);
    const now = Number.isFinite(stamp)
      ? stamp / 1000 + (performance.now() - journalArrival.get(ledger)) / 1000
      : Date.now() / 1000;
    const expiry = (r) => {
      if (now < r.known_at) return "Pendiente de la hora de recepción";
      const secs = Math.max(0, Math.ceil(r.expires_at - now));
      return r.in_window !== false && secs > 0
        ? "Ventana vigente · " + format(secs) + " s restantes"
        : "Caducado · 0 s restantes";
    };
    const finding = (r) => {
      if (
        r.same_input &&
        r.outcome === "qpu_objetivo_cero" &&
        r.side === "buy" &&
        Number(r.quantity_before_qpu) > 0 &&
        Number(r.target_pct) === 0
      )
        return "Compra vetada por el objetivo físico del 0 %";
      if (r.same_input && r.order_id && r.outcome === "ejecutada")
        return "Orden registrada con recibo físico";
      if (
        r.same_input &&
        r.quantity_after_qpu != null &&
        Number(r.quantity_before_qpu) > Number(r.quantity_after_qpu)
      )
        return "Tamaño reducido al aplicar la medición";
      return r.same_input
        ? "Dictamen contrastado con la entrada del mercado"
        : "Medición histórica de este mercado";
    };
    const box = node("section", null, "physical-verdicts");
    box.dataset.accepted = "true";
    box.append(
      node(full ? "h3" : "h4", "Último dictamen físico registrado"),
      node(
        "strong",
        verdictMarket(first.market_key) +
          " · objetivo " +
          format(first.target_pct) +
          " %",
      ),
      node("p", finding(first)),
      node(
        "p",
        expiry(first) + " · Recibido " + connectionTime(first.known_at),
        "source",
      ),
    );
    const more = node("details");
    more.dataset.verdictDisclosure =
      (full ? "agent" : "control") +
      ":" +
      first.job_id +
      ":" +
      first.market_key;
    more.append(node("summary", "Procesador, trabajo y mercados medidos"));
    const markets = new Map();
    for (const r of rows)
      if (!markets.has(r.market_key)) markets.set(r.market_key, r);
    for (const r of markets.values()) {
      const item = node("article");
      item.append(
        node(
          "strong",
          verdictMarket(r.market_key) + " · " + format(r.target_pct) + " %",
        ),
        node("p", finding(r) + " · " + expiry(r)),
        node(
          "p",
          "Procesador " + r.backend + " · Trabajo " + r.job_id,
          "source",
        ),
        node(
          "p",
          "Recibido " +
            connectionTime(r.known_at) +
            " · Caduca " +
            connectionTime(r.expires_at),
          "source",
        ),
      );
      more.append(item);
    }
    box.append(more);
    return box;
  }
  function hardwareReport(quantum, haveJournal = false) {
    const hw = quantum?.hardware,
      panel = node("div", null, "qpu-panel");
    const ready = physicalVerdict(quantum);
    panel.dataset.verified = String(ready);
    const status = {
      unconfigured: "Esperando la configuración de una cuenta",
      unavailable: "Procesador no disponible",
      pending: "Trabajo enviado · en espera del resultado",
      completed: ready
        ? "Resultado físico verificado y vigente"
        : "Resultado sin aplicación a las velas actuales",
      expired: "El resultado físico ha caducado",
      failed: "El trabajo no produjo un resultado válido",
      budget_limit: "En espera de cuota disponible",
    };
    const head = node("div", null, "qpu-head");
    head.append(
      node(
        "h3",
        haveJournal
          ? "Medición de los libros centrales en CHF"
          : "Procesador cuántico físico",
      ),
      node("strong", status[hw?.status] || "Sin lectura del servicio QPU"),
    );
    panel.append(head);
    panel.append(connectionView(hw?.connection));
    if (quantum?.profile === "committee_async_qpu")
      panel.append(
        node(
          "p",
          ready
            ? "El comité puede aplicar los resultados físicos vigentes de cada activo junto con los controles de riesgo."
            : haveJournal
              ? "Los libros centrales en CHF esperan una medición aplicable a sus entradas. El comité evalúa sus controles de precio y riesgo."
              : "Sin dictamen QPU. El comité puede decidir con sus controles de precio y riesgo mientras se procesa la medición.",
        ),
      );
    if (quantum?.profile === "hardware_required")
      panel.append(
        node(
          "p",
          ready
            ? "El motor puede evaluar operaciones con el resultado físico dentro de sus límites de riesgo."
            : "El escáner puede seguir analizando precios. Las compras y ventas esperan un dictamen físico vigente para el activo.",
        ),
      );
    const record = node("dl", null, "qpu-record");
    const items = [
      ["Proveedor", hw?.provider],
      ["Procesador", hw?.backend],
      ["Identificador del trabajo", hw?.job_id],
      [
        hw?.physical ? "Disparos medidos" : "Disparos solicitados",
        hw?.shots > 0 ? format(hw.shots) : null,
      ],
      ["Finalización", hw?.completed_at ? timestamp(hw.completed_at) : null],
      [
        "Cuota restante",
        Number.isFinite(hw?.quota_remaining_s)
          ? format(hw.quota_remaining_s) + " s"
          : null,
      ],
      [
        "Próxima solicitud posible",
        hw?.next_eligible_at
          ? timestamp(
              typeof hw.next_eligible_at === "number"
                ? new Date(hw.next_eligible_at * 1000).toISOString()
                : hw.next_eligible_at,
            )
          : null,
      ],
    ];
    for (const [label, val] of items)
      if (val) {
        const group = node("div");
        group.append(node("dt", label), node("dd", val));
        record.append(group);
      }
    if (record.childElementCount) panel.append(record);
    if (hw?.physical && hw.backend && hw.job_id && hw.shots > 0 && hw.counts) {
      const bitWidth = Math.max(
        ...Object.values(hw.counts).flatMap((c) =>
          Object.keys(c).map((k) => k.length),
        ),
      );
      const bits = [2, 3].includes(bitWidth)
        ? Array.from({ length: 2 ** bitWidth }, (_, i) =>
            i.toString(2).padStart(bitWidth, "0"),
          )
        : [];
      const observed = Object.entries(hw.counts).filter(
        ([, counts]) =>
          bits.length &&
          Object.keys(counts).every((bit) => bits.includes(bit)) &&
          Object.values(counts).every(
            (n) => Number.isSafeInteger(n) && n >= 0,
          ) &&
          Object.values(counts).reduce((sum, n) => sum + n, 0) === hw.shots,
      );
      if (observed.length) {
        const historic = node("details", null, "measured-counts");
        historic.append(
          node("summary", "Disparos registrados por el procesador"),
          table(
            ["Par", ...bits.map((bit) => "Estado " + bit)],
            observed.map(([asset, counts]) => [
              asset.includes(":") ? asset : asset + "/CHF",
              ...bits.map((bit) => format(counts[bit] ?? 0)),
            ]),
            "",
            bits.map((_, i) => i + 1),
          ),
        );
        panel.append(historic);
      }
    }
    if (hw?.error) panel.append(node("p", hw.error, "source"));
    if (hw?.job_id && /^[a-f0-9]{64}$/.test(hw.input_hash || "")) {
      const fingerprint = node("details", null, "qpu-fingerprint");
      fingerprint.append(
        node("summary", "Huella de los datos enviados"),
        node("code", hw.input_hash),
      );
      panel.append(fingerprint);
    }
    return panel;
  }
  function quantumReport(a, state) {
    const quantum = state.quantum;
    const fromQpu = physicalVerdict(quantum);
    const result =
      quantum?.assets && Object.keys(quantum.assets).length
        ? quantum
        : a.last_result?.metrics?.allocation;
    const box = node("section", null, "analyst-detail quantum-reading");
    const journal = verdictRows(state);
    if (journal.length) box.append(verdictPanel(state, journal, true));
    if (state.belenos_decisions)
      box.append(belenosDecisionPanel(state.belenos_decisions, state.quantum_observer));
    for (const [provider, ledger] of Object.entries(state.provider_qpu_decisions || {}))
      box.append(belenosDecisionPanel(ledger, state.quantum_observer, provider));
    box.append(hardwareReport(quantum, Boolean(journal.length)));
    box.append(observerPanel(state.quantum_observer));
    if (!result?.assets) return box;
    box.append(
      node(
        "h3",
        fromQpu ? "Resultado por activo" : "Propuesta local por activo",
      ),
      node(
        "p",
        fromQpu
          ? "La procedencia y el techo de compra se muestran por separado para cada par."
          : "Las barras muestran las probabilidades del simulador de " +
              ({ 4: "dos", 8: "tres" }[result.targets_pct?.length] ||
                result.qubits ||
                "varios") +
              " cúbits para cada objetivo de cartera." +
              (quantum?.profile === "hardware_required"
                ? " Este cálculo local carece de autoridad para abrir o cerrar posiciones."
                : ""),
      ),
    );
    const grid = node("div", null, "quantum-assets");
    for (const [asset, row] of Object.entries(result.assets)) {
      const card = node("article", null, "quantum-asset");
      const head = node("div", null, "quantum-head");
      const matchedRow = Boolean(
        row.physical_job_id &&
          row.physical_backend &&
          row.physical_quality?.accepted &&
          Number.isFinite(row.physical_known_at) &&
          row.physical_known_at < row.physical_expires_at,
      );
      const measured = Boolean(
        (fromQpu || matchedRow) &&
          row.exposure_source === "qpu" &&
          row.physical_probabilities?.length,
      );
      const probabilities = measured
        ? row.physical_probabilities
        : row.probabilities;
      const targets =
        result.targets_pct || a.last_result?.metrics?.allocation?.targets_pct;
      const suggested = measured
        ? row.physical_target_pct
        : (row.local_buy_target_pct ?? row.max_buy_target_pct);
      card.dataset.source = measured ? "qpu" : "cpu";
      head.append(
        node("h4", asset.includes(":") ? asset : asset + "/CHF"),
        node(
          "strong",
          format(suggested) + (measured ? " % físico" : " % propuesto"),
        ),
      );
      card.append(head);
      if (row.physical_job_id)
        card.append(
          node(
            "p",
            "Trabajo del activo · " +
              row.physical_job_id +
              " · " +
              row.physical_backend,
            "source",
          ),
        );
      if (quantum?.profile === "committee_async_qpu" && !measured)
        card.append(
          node(
            "p",
            row.physical_state === "inconcluso"
              ? "Medición inconclusa · el comité evalúa sin dictamen QPU."
              : "Sin dictamen QPU · el comité evalúa este activo.",
            "source",
          ),
        );
      card.append(
        node(
          "small",
          measured
            ? "Distribución medida en la QPU"
            : "Distribución del simulador local",
          "source",
        ),
      );
      if (probabilities?.length && targets?.length === probabilities.length) {
        const probs = node("dl", null, "quantum-probs");
        targets.forEach((weight, i) => {
          const value = Number(probabilities[i]),
            frequency =
              measured &&
              (!row.physical_job_id ||
                row.physical_job_id === quantum.hardware?.job_id)
                ? quantum.hardware.counts?.[asset]?.[
                    i
                      .toString(2)
                      .padStart(Math.ceil(Math.log2(targets.length)), "0")
                  ]
                : null;
          probs.append(node("dt", "Objetivo " + format(weight) + " %"));
          const dd = node("dd");
          const meter = node("meter");
          meter.min = 0;
          meter.max = 1;
          meter.value = value;
          meter.setAttribute(
            "aria-label",
            "Probabilidad del objetivo " + format(weight) + " %",
          );
          dd.append(
            meter,
            node(
              "span",
              percentage(value, 1) +
                (frequency != null
                  ? " · " + format(frequency) + " disparos"
                  : ""),
            ),
          );
          probs.append(dd);
        });
        card.append(
          probs,
          node(
            "p",
            format(row.observations) +
              " velas · Último cierre " +
              timestamp(row.last_close_utc),
            "source",
          ),
        );
        if (row.known_at_utc)
          card.append(
            node(
              "p",
              "Cierres disponibles desde " + timestamp(row.known_at_utc),
              "source",
            ),
          );
      } else
        card.append(
          node(
            "p",
            "Faltan cierres consecutivos vigentes para calcular la distribución.",
            "source",
          ),
        );
      const applied = state.screen?.[asset]?.quantum_buy_cap_pct;
      if (measured && row.max_buy_target_pct != null)
        card.append(
          node(
            "p",
            "Techo autorizado por ambos cálculos · " +
              format(row.max_buy_target_pct) +
              " %",
            "source",
          ),
        );
      if (measured && Number.isFinite(row.physical_expires_at))
        card.append(
          node(
            "p",
            "Vigencia hasta " +
              timestamp(new Date(row.physical_expires_at * 1000).toISOString()),
            "source",
          ),
        );
      if (
        applied != null &&
        (quantum?.profile !== "hardware_required" ||
          (row.exposure_source === "qpu" && fromQpu))
      )
        card.append(
          node(
            "p",
            "Techo comprobado en el último ciclo del motor · " +
              format(applied) +
              " %",
            "source",
          ),
        );
      if (quantum?.profile === "hardware_required" && !measured)
        card.append(
          node("p", "Operativa en espera para este activo.", "source"),
        );
      grid.append(card);
    }
    box.append(grid);
    if (state.quantum?.signal_cycle != null)
      box.append(
        node(
          "p",
          "Última decisión del motor con el dictamen cuántico del ciclo " +
            state.quantum.signal_cycle +
            ". Informe mostrado del ciclo " +
            (a.last_cycle ?? "sin identificar") +
            ".",
          "source",
        ),
      );
    return box;
  }
  function referenceDate(value) {
    if (!value) return "Sin fecha acreditada";
    if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
      const date = new Date(value + "T00:00:00Z");
      if (Number.isFinite(date.getTime()))
        return new Intl.DateTimeFormat("es-CH", {
          dateStyle: "medium",
          timeZone: "UTC",
        }).format(date);
    }
    return timestamp(value);
  }
  function officialReference(link) {
    try {
      const url = new URL(link);
      const hosts = [
        "www.sec.gov",
        "data.sec.gov",
        "www.ecb.europa.eu",
        "data-api.ecb.europa.eu",
        "data.ecb.europa.eu",
        "www.newyorkfed.org",
        "markets.newyorkfed.org",
        "www.federalreserve.gov",
        "www.snb.ch",
        "data.snb.ch",
        "docs.coinmetrics.io",
        "community-api.coinmetrics.io",
        "arxiv.org",
        "www.bbc.com",
        "www.bbc.co.uk",
      ];
      if (
        url.protocol === "https:" &&
        !url.username &&
        !url.password &&
        !url.port &&
        hosts.includes(url.hostname)
      )
        return url.href;
    } catch {
      /* Algunos informes históricos solo conservan el nombre de la fuente. */
    }
    return null;
  }
  function sourcesPanel(references) {
    const box = node("section", null, "analyst-detail cited-data");
    box.append(node("h3", "Referencias del informe"));
    const list = node("ul");
    for (const ref of references) {
      const item = node("li"),
        href = officialReference(ref.url),
        title = node(
          href ? "a" : "strong",
          ref.etiqueta || ref.fuente || "Fuente",
        );
      if (href) {
        title.href = href;
        title.target = "_blank";
        title.rel = "noopener noreferrer";
      }
      item.append(title);
      if (ref.fuente && ref.fuente !== ref.etiqueta)
        item.append(node("p", ref.fuente));
      const dates = node("dl", null, "analyst-source");
      for (const [t, v] of [
        ["Observación", ref.fecha_observacion],
        ["Publicación", ref.publicado],
        ["Recepción", ref.capturado],
      ]) {
        const row = node("div");
        row.append(node("dt", t), node("dd", referenceDate(v)));
        dates.append(row);
      }
      item.append(dates);
      if (ref.ambito) item.append(node("p", "Alcance · " + ref.ambito));
      if (ref.limitacion) item.append(node("p", ref.limitacion, "source"));
      list.append(item);
    }
    box.append(list);
    return box;
  }
  function agentReport(a, state) {
    const body = node("div", null, "agent-body");
    const e = a.explanation || {};
    if (e.dictamen && e.dictamen !== e.resumen) {
      const opinion = node(
        "section",
        null,
        "analyst-detail analyst-verdict-detail",
      );
      opinion.append(node("h3", "Dictamen del algoritmo"), node("p", e.dictamen));
      body.append(opinion);
    }
    for (const [title, text] of [
      ["Qué significa", e.interpretacion],
      ["Influencia en el motor", e.influencia],
    ]) {
      if (text) {
        const block = node("section", null, "analyst-interpretation");
        block.append(node("h3", title), node("p", text));
        body.append(block);
      }
    }
    const special =
      a.id === 1
        ? technicalReport(a, state)
        : a.id === 7
          ? quantumReport(a, state)
          : null;
    if (special) body.append(special);
    const contributions = [];
    for (const [asset, sides] of Object.entries(
      state.committee?.assets || {},
    )) {
      for (const [side, decision] of Object.entries(sides)) {
        const role = decision?.contributors?.find(
          (c) => String(c.id) === String(a.id),
        );
        if (role)
          contributions.push([
            asset,
            actionName[side] || side,
            role.veto ? "Veto" : role.applied ? "Aplicado" : "Sin efecto",
            percentage(role.weight),
            percentage(role.effect),
            role.reason || "Sin comentario",
            decision.veto ? "Veto conjunto" : percentage(decision.factor),
          ]);
      }
    }
    if (contributions.length) {
      const section = node("section", null, "analyst-detail committee-reading");
      section.append(
        node("h3", "Intervención en el comité"),
        node("p", "Último dictamen del ciclo " + state.committee.signal_cycle),
        table(
          [
            "Activo",
            "Lado",
            "Intervención",
            "Peso",
            "Recorte",
            "Motivo",
            "Tamaño conjunto",
          ],
          contributions,
          "",
        ),
      );
      body.append(section);
    }
    if (e.evidencia?.length) {
      const block = node("section", null, "analyst-detail"),
        data = node("dl", null, "analyst-evidence");
      for (const fact of e.evidencia) {
        if (!fact.etiqueta || fact.valor == null) continue;
        const pair = node("div");
        pair.append(node("dt", fact.etiqueta), node("dd", fact.valor));
        data.append(pair);
      }
      if (data.childElementCount) {
        block.append(node("h3", "Evidencia"), data);
        body.append(block);
      }
    }
    if (e.referencias?.length) body.append(sourcesPanel(e.referencias));
    const provenance = node("dl", null, "analyst-source");
    for (const [title, value] of [
      ["Fuente", e.fuente || a.provenance || "Pendiente de recepción"],
      ["Fecha de los datos", referenceDate(e.fecha_datos)],
      [
        "Fecha del informe",
        e.fecha_informe || a.last_at
          ? timestamp(e.fecha_informe || a.last_at)
          : "Aún no emitido",
      ],
      ["Calidad de la evidencia", e.calidad],
    ]) {
      if (value) {
        const pair = node("div");
        pair.append(node("dt", title), node("dd", value));
        provenance.append(pair);
      }
    }
    body.append(provenance);
    return body;
  }
  function capabilityList(load) {
    const details = node("details", null, "agent-row");
    details.id = "hybrid-capabilities";
    details.dataset.verdictDisclosure = "capabilities";
    details.append(node("summary", "Capacidades del algoritmo"));
    const body = node("div", null, "agent-report");
    details.append(body);
    details.ontoggle = async () => {
      if (!details.open || body.childElementCount) return;
      body.append(node("p", "Consultando el catálogo…"));
      try {
        const {items} = await load();
        const areas = new Map();
        for (const item of items) {
          if (!areas.has(item.area)) areas.set(item.area, []);
          areas.get(item.area).push(item);
        }
        body.replaceChildren(node("p", "Estado declarado en el catálogo de esta versión. Los recibos de cada decisión indican qué métodos se utilizaron."));
        for (const [area, rows] of areas) {
          const group = node("details");
          group.dataset.verdictDisclosure = "capabilities-" + area;
          group.append(node("summary", area + " · " + rows.length));
          group.ontoggle = () => {
            if (!group.open || group.childElementCount > 1) return;
            for (const item of rows) {
              const entry = node("div", null, "agent-report");
              entry.append(node("strong", item.id + " · " + item.name),
                           node("p", item.status));
              if (item.limitation) entry.append(node("small", item.limitation));
              group.append(entry);
            }
          };
          body.append(group);
        }
      } catch {
        body.replaceChildren(node("p", "El servidor no ha entregado el catálogo de esta versión."));
      }
    };
    return details;
  }
  function opportunityCommittee(ctx) {
    const panel = node("details", null, "committee-opportunities");
    panel.id = "committee-opportunities";
    const summary = node("summary", "Comité por oportunidad"),
      controls = node("div", null, "committee-controls"), select = node("select"),
      label = node("label", "Oportunidad"), refresh = node("button", "Actualizar"),
      feedback = node("p", null, "source"), body = node("div");
    select.id = "committee-choice";
    label.htmlFor = select.id;
    feedback.setAttribute("role", "status");
    controls.append(label, select, refresh);
    panel.append(summary, controls, feedback, body);
    let entries = new Map(), pending = false;
    function put(key, name, verdict, readings) {
      if (!verdict?.contributors?.length) return;
      entries.set(key, { name, verdict, readings: Array.isArray(readings) ? readings : [] });
    }
    function draw() {
      body.replaceChildren();
      const entry = entries.get(select.value);
      if (!entry) {
        body.append(empty("Todavía no hay una oportunidad con votos registrados."));
        return;
      }
      const {verdict, readings} = entry;
      const votes = new Map(verdict.contributors.map(v => [String(v.id), v]));
      const roles = new Map(ctx.agents.map(r => [String(r.id),r.name]));
      votes.forEach((v,id) => roles.set(id,v.name || roles.get(id)));
      const verdictText = verdict.veto ? "Veto del comité" :
        verdict.factor != null ? "Tamaño autorizado por el comité · " + percentage(verdict.factor) : "Tamaño sin registrar";
      body.append(node("h3", verdictText));
      if (verdict.unallocated_bps > 0) body.append(node("p","Peso sin asignar · " + format(verdict.unallocated_bps / 100) + " %"));
      body.append(table(["Agente","Intervención","Peso efectivo","Motivo"], [...roles].sort((a,b)=>Number(a[0])-Number(b[0])).map(([id,name])=>{
        const vote = votes.get(id);
        if (!vote) return [name,"Sin registro","—","Este dictamen carece de voto para el agente."];
        const weight = Number.isFinite(vote.weight_bps) ? format(vote.weight_bps / 100)+" %" :
          Number.isFinite(vote.weight_pct) ? format(vote.weight_pct)+" %" :
          Number.isFinite(vote.weight) ? percentage(vote.weight) : "—";
        return [name, vote.veto ? "Veto" : vote.applied ? "Aplicado" : "Abstención", weight,
          [...new Set([vote.reason,vote.weight_reason].filter(Boolean))].join(" · ") || "Motivo sin registrar"];
      }), ""));
      body.append(node("h3","Dictámenes físicos de esta oportunidad"));
      if (!readings.length) body.append(empty("Sin dictamen físico asociado en este registro."));
      else body.append(table(["Proveedor","Procesador","Objetivo","Trabajo"],readings.map(r=>[
        r.provider || "Proveedor sin registrar",r.backend || "—",Number.isFinite(r.target_pct) ? format(r.target_pct)+" %" : "—",r.job_id || "—"
      ]),""));
    }
    async function update() {
      if (pending) return;
      pending = true;
      refresh.disabled = true;
      const selected = select.value;
      feedback.textContent = "";
      try {
        const state = ctx.getCommitteeState?.() || ctx.state;
        let extra = [];
        try {
          if (ctx.loadCommittees) extra = (await ctx.loadCommittees()).markets || [];
        } catch { feedback.textContent = "La consulta de mercados ampliados está pendiente."; }
        entries = new Map();
        for (const [market,sides] of Object.entries(state.committee?.assets || {})) {
          for (const [side,decision] of Object.entries(sides || {})) {
            const scan = state.screen?.[market], current = scan?.committee?.side === side && scan.committee.signal_cycle === state.committee.signal_cycle;
            const key = ["core",market,side].join("|");
            put(key, market+" · "+(actionName[side]||side)+" · ciclo "+(state.committee.signal_cycle ?? "—"),
                current && scan.committee_effective || decision, current ? [scan.committee_hardware, ...(scan.provider_measurements || [])].filter(Boolean) : []);
          }
        }
        for (const r of extra) {
          put(["market",r.market,r.side,r.signal_cycle].join("|"), r.market+" · "+(actionName[r.side]||r.side)+" · ciclo "+r.signal_cycle,
              r.verdict,r.provider_measurements);
        }
        for (const o of state.orders || []) {
          const c = o.committee;
          if (!c?.contributors?.length) continue;
          const measurements = [...(o.provider_measurements || c.provider_measurements || [])];
          if (o.quantum_job_id && !measurements.some(r=>r.job_id===o.quantum_job_id))
            measurements.unshift({provider:"IBM Quantum",backend:o.quantum_backend,job_id:o.quantum_job_id,target_pct:o.quantum_buy_cap_pct});
          put(["fill",o.id].join("|"),(o.asset||c.asset)+" · "+(actionName[o.side]||o.side)+" · orden "+o.id,c,measurements);
        }
        select.replaceChildren();
        for (const [key,entry] of entries) {
          const option=node("option",entry.name); option.value=key; select.append(option);
        }
        if (entries.has(selected)) select.value=selected;
        draw();
      } finally { pending=false; refresh.disabled=false; }
    }
    select.onchange=draw;
    refresh.onclick=update;
    panel.ontoggle=()=>{ if (panel.open && !entries.size) update(); };
    return panel;
  }

  const advisoryLabels = {
    pending: "Pendiente de análisis", running: "Analizando", retrying: "Reintentando",
    completed: "Análisis terminado", suspended: "Suspendido", failed: "Análisis fallido",
  };
  const skillLabels = {
    ready: "Comprobado", cached: "Última lectura guardada", refreshing: "Actualizando",
    unavailable: "Sin lectura", integrated: "Integrada en el rol", eligible: "Disponible",
    on_demand: "Comprobación bajo demanda", missing: "Faltan requisitos", disabled: "Deshabilitada", blocked: "Restringida",
  };
  function advisoryReceipt(advisory) {
    const receipt = advisory?.receipt;
    return receipt?.actual_model && receipt.state === "completed" &&
      receipt.check_version === "specialist-evidence-v1" && receipt.grounding === "supported" ? receipt : null;
  }
  function measuredAt(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "";
    const time = new Date(value * 1000);
    return Number.isNaN(time.getTime()) ? "" : dt.format(time);
  }
  function nativeSkillControl(ctx, role, skill) {
    const box = node("div", null, "agent-native-check");
    const button = node("button", "Ejecutar comprobación");
    button.type = "button";
    button.disabled = true;
    const status = node("small");
    status.setAttribute("role", "status");
    box.append(button, status);
    const active = () => box.isConnected && box.closest(".agent-skills")?.open && box.closest(".agent-row")?.open;
    async function read(start = false) {
      if (!active()) return;
      button.disabled = true;
      try {
        const data = await ctx.roleSkillCheck(role, skill, start);
        if (!active()) return;
        const receipt = data.receipt;
        const states = {never: "Sin comprobaciones anteriores.", running: "En curso", completed: "Comprobación terminada",
          failed: "Comprobación fallida", interrupted: "Comprobación interrumpida"};
        const lines = [states[data.state] || "Sin estado confirmado"];
        if (receipt) {
          lines.push(measuredAt(receipt.finished || receipt.started), receipt.native_command);
          const result = receipt.result;
          if (typeof result?.valid === "boolean")
            lines.push(result.valid ? "Configuración válida" : "La configuración requiere correcciones");
          if (result?.counts)
            lines.push("Críticos: " + result.counts.critical + " · Avisos: " + result.counts.warn + " · Informativos: " + result.counts.info);
          if (result?.error) lines.push(result.error);
          if (receipt.id) lines.push("Recibo " + receipt.id);
        }
        status.textContent = lines.filter(Boolean).join(" · ");
        button.disabled = data.state === "running";
        if (data.state === "running") setTimeout(() => { if (active()) void read(); }, 3000);
      } catch (error) {
        if (!active()) return;
        status.textContent = error.message || "El HP no ha devuelto el recibo.";
        button.disabled = false;
      }
    }
    button.addEventListener("click", () => void read(true));
    queueMicrotask(() => void read());
    return box;
  }
  function agentSkills(ctx, role, opened) {
    const key = role == null ? "all" : String(role);
    const box = node("details", null, "agent-skills");
    box.dataset.agentSkills = key;
    box.append(node("summary", role == null ? "Inventario de skills de OpenClaw" : "Skills de OpenClaw para este rol"));
    const status = node("p", "", "agent-skill-status");
    status.setAttribute("role", "status");
    const list = node("ul", null, "agent-skill-list");
    const refresh = node("button", "Actualizar");
    refresh.type = "button";
    let busy = false;
    async function read(force = false) {
      if (busy || !box.open) return;
      busy = true;
      refresh.disabled = true;
      status.textContent = "Consultando el registro del HP…";
      try {
        const data = await ctx.loadAgentSkills(role, force);
        if (!box.isConnected) return;
        const state = skillLabels[data.state] || "Estado desconocido";
        const when = measuredAt(data.checked_at);
        const skills = Array.isArray(data.skills) ? data.skills : [];
        status.textContent = [state, when, skills.length + (skills.length === 1 ? " skill" : " skills")].filter(Boolean).join(" · ");
        if (role == null && data.counts) {
          const counts = data.counts;
          status.textContent += " · " + counts.integrated + " integradas, " + counts.on_demand +
            " bajo demanda, " + counts.inventory_only + " solo en inventario, " + counts.ineligible + " sin habilitar";
        }
        const rows = document.createDocumentFragment();
        for (const skill of skills) {
          const item = node("li");
          item.append(node("strong", skill.name), node("span", skillLabels[skill.state] || "Estado desconocido"));
          if (skill.reason) item.append(node("small", skill.reason));
          if (Array.isArray(skill.missing) && skill.missing.length)
            item.append(node("small", "Requisitos pendientes · " + skill.missing.join(", ")));
          if (role == null && Array.isArray(skill.roles) && skill.roles.length)
            item.append(node("small", "Roles asignados · " + skill.roles.join(", ")));
          if (ctx.roleSkillCheck && role != null && Array.isArray(skill.native_roles) && skill.native_roles.includes(Number(role)))
            item.append(nativeSkillControl(ctx, role, skill.name));
          rows.append(item);
        }
        list.replaceChildren(rows);
      } catch {
        status.textContent = "El HP no ha devuelto las skills. Puedes volver a consultarlas.";
        list.replaceChildren();
      } finally {
        busy = false;
        refresh.disabled = false;
      }
    }
    box.append(status, list, refresh);
    refresh.addEventListener("click", () => void read(true));
    box.addEventListener("toggle", () => { if (box.open) void read(); });
    box.open = opened.has(key);
    return box;
  }
  function advisoryPanel(agent) {
    const advisory = agent.ai_advisory;
    const box = node("section", null, "agent-advisory");
    box.append(node("h3", "Análisis del modelo local"));
    if (!advisory) {
      box.append(node("p", "El servidor todavía no ha enviado el estado del modelo para este rol."));
      return box;
    }
    const receipt = advisoryReceipt(advisory);
    const facts = node("dl");
    const append = (label, value) => {
      if (value == null || value === "") return;
      const field = node("div");
      field.append(node("dt", label), node("dd", String(value)));
      facts.append(field);
    };
    append("Estado actual", advisoryLabels[advisory.state] || "Estado desconocido");
    if (advisory.state === "retrying" && advisory.error)
      append("Última incidencia del motor", advisory.error === "IncorrectSelection"
        ? "La respuesta no coincidía con los datos del ciclo. El HP volverá a consultarlo." : advisory.error);
    append("Modelo asignado", advisory.assigned_model);
    append("Especialista", advisory.specialist);
    append("Cometido", advisory.mandate);
    append("Motivo de la asignación", advisory.assignment_reason);
    append("Último ciclo observado", advisory.latest_source_cycle);
    if (receipt) {
      append("Respondió", receipt.actual_model);
      if (receipt.requested_model && receipt.requested_model !== receipt.actual_model)
        append("Modelo solicitado en esa respuesta", receipt.requested_model);
      append("Ciclo de la respuesta", receipt.cycle);
      if (receipt.source_at) append("Captura del ciclo", timestamp(receipt.source_at));
      if (receipt.data_at) append("Fecha de la fuente", typeof receipt.data_at === "number" ? measuredAt(receipt.data_at) : timestamp(receipt.data_at));
      if (receipt.source_quality) append("Calidad de la fuente", receipt.source_quality);
      if (receipt.source_status) append("Estado de esos datos", receipt.source_status);
      append("Respuesta terminada", measuredAt(receipt.finished));
      append("Comprobación", "Respuesta verificada con los datos del ciclo");
      if (Array.isArray(receipt.skills_supplied) && receipt.skills_supplied.length)
        append("Skills incluidas en esa consulta", receipt.skills_supplied.join(", "));
    }
    box.append(facts);
    if (!receipt && (advisory.receipt || advisory.historical)) {
      const prior = advisory.historical || advisory.receipt;
      const history = [prior.actual_model || prior.model, measuredAt(prior.finished)].filter(Boolean).join(" · ");
      box.append(node("p", "Hay una respuesta histórica sin validación para este ciclo." + (history ? " " + history : "")));
    }
    box.append(node("p", receipt ? (receipt.summary || "El recibo no incluye un resumen.") :
      "Todavía no consta una respuesta verificada del modelo para este rol.", "agent-advisory-answer"));
    if (receipt?.fingerprint) {
      const reference = node("details", null, "agent-evidence");
      reference.append(node("summary", "Referencia de la evidencia"), node("code", receipt.fingerprint));
      box.append(reference);
    }
    return box;
  }
  function agentsView(ctx) {
    const out = node("div", null, "agents-desk"),
      list = node("div", null, "analyst-list");
    const search = node("input");
    search.type = "search";
    search.className = "agent-search";
    search.placeholder = "Nombre, modelo o estado";
    search.value = ctx.filter || "";
    search.id = "agent-search";
    const label = node("label", "Buscar agente");
    label.htmlFor = search.id;
    const toolbar = node("div", null, "analyst-toolbar");
    const field = node("div");
    field.append(label, search);
    const totals = node("div", null, "analyst-totals");
    totals.append(
      metric("Agentes", format(ctx.agents.length)),
      metric("Con respuesta de IA", format(ctx.agents.filter(a => advisoryReceipt(a.ai_advisory)).length)),
      metric(
        "Con dictamen del analista",
        format(
          ctx.agents.filter((a) => a.last_result && a.status === "funcional")
            .length,
        ),
      ),
    );
    toolbar.append(field, totals);
    const openedSkills = new Set(ctx.openedSkills || []);
    function redraw() {
      if (list.childElementCount) {
        for (const detail of list.querySelectorAll("[data-agent-skills]")) {
          const key = detail.dataset.agentSkills;
          if (detail.open) openedSkills.add(key);
          else openedSkills.delete(key);
        }
        for (const detail of list.querySelectorAll(".agent-row")) {
          if (detail.open) ctx.opened.add(detail.dataset.id);
          else ctx.opened.delete(detail.dataset.id);
        }
      }
      list.replaceChildren();
      const normalized = (value) =>
        String(value)
          .normalize("NFD")
          .replace(/[\u0300-\u036f]/g, "")
          .toLocaleLowerCase("es");
      const term = normalized(search.value.trim());
      ctx.onFilter(search.value);
      const found = ctx.agents.filter((a) =>
        normalized([a.id, a.name, a.status, agentStatus(a), a.ai_advisory?.assigned_model,
          a.ai_advisory?.specialist, advisoryLabels[a.ai_advisory?.state],
          advisoryReceipt(a.ai_advisory)?.actual_model].join(" ")).includes(term),
      );
      for (const a of found) {
        const detail = node("details", null, "agent-row");
        detail.dataset.id = a.id;
        detail.open = ctx.opened.has(String(a.id));
        detail.dataset.status = a.status || "pendiente";
        const summary = node("summary");
        summary.append(
          node("strong", a.name, "agent-name"),
          node("span", agentStatus(a), "agent-state"),
        );
        let fallback = "Todavía no hay un dictamen publicado.";
        if (a.status === "sin datos")
          fallback = "Falta evidencia para completar el cálculo.";
        if (a.status === "error")
          fallback = "El cálculo no produjo un resultado válido.";
        if (a.status === "suspendido") fallback = "El agente está suspendido.";
        summary.append(
          node(
            "span",
            "Dictamen del algoritmo · " + (a.explanation?.resumen ||
              (a.status === "funcional" ? a.last_result?.summary : null) ||
              fallback),
            "agent-verdict",
          ),
        );
        summary.append(
          node("small", format(a.runs) + " evaluaciones", "agent-runs"),
        );
        const receipt = advisoryReceipt(a.ai_advisory);
        if (a.ai_advisory) summary.append(node("span", receipt
          ? "Última respuesta · " + receipt.actual_model
          : "IA · " + (advisoryLabels[a.ai_advisory.state] || "Estado sin confirmar"), "agent-model"));
        detail.append(summary, advisoryPanel(a), agentReport(a, ctx.state));
        if (ctx.loadAgentSkills) detail.append(agentSkills(ctx, a.id, openedSkills));
        list.append(detail);
      }
      if (!found.length) list.append(empty("No hay agentes que coincidan."));
    }
    search.oninput = redraw;
    out.append(ctx.committeePanel || opportunityCommittee(ctx), toolbar);
    if (ctx.loadAgentSkills) out.append(agentSkills(ctx, null, openedSkills));
    out.append(list);
    if (ctx.loadCapabilities) out.append(ctx.capabilityPanel || capabilityList(ctx.loadCapabilities));
    redraw();
    return out;
  }
  function optimizerPanel(status, current) {
    const panel = section("Optimización del motor");
    panel.classList.add("optimizer-panel");
    if (!status || status.phase === "unavailable") {
      panel.append(empty("El informe de optimización está pendiente de lectura."));
      return panel;
    }
    const num = (v, suffix="") => Number.isFinite(v) ? v.toLocaleString("es-ES",{maximumFractionDigits:4}) + suffix : "Sin medida";
    const date = v => Number.isFinite(v) ? new Date(v*1000).toLocaleString("es-ES") : "Pendiente";
    const phase = value => ({running:"En curso", completed:"Completado", failed:"Fallido", pending:"Pendiente",
      idle:"En espera",waiting:"En espera", blocked:"Bloqueado", skipped:"Omitido"}[value] || value || "Pendiente");
    const facts = (parent, fields) => {
      const list = node("dl", null, "optimizer-facts");
      for (const [label, value] of fields) {
        const pair = node("div");
        pair.append(node("dt",label),node("dd",value));
        list.append(pair);
      }
      parent.append(list);
    };
    const fold = title => {
      const box = node("details");
      box.append(node("summary", title));
      panel.append(box);
      return box;
    };
    const worker=status.worker;
    const labels={starting:"Iniciando en el HP",watching:"Activo · esperando datos nuevos",analyzing:"Analizando datos nuevos",
      retrying:"Incidencia · volverá a intentarlo",stopped:"Aprendizaje detenido"};
    facts(panel,[["Estado del aprendizaje",labels[worker?.state]||"Sin confirmación del HP"],
      ["Última comprobación",date(worker?.checked)],["Último análisis terminado",date(status.last_cycle)]]);
    if(worker?.state==="watching") panel.append(node("p","El HP sigue atento a las operaciones y a las respuestas de los procesadores cuánticos. Volverá a analizar cuando haya novedades."));

    if (status.error) panel.append(node("p", "Incidencia del ciclo · "+status.error));
    const report = status.report;
    if (!report) {
      panel.append(empty("Todavía no hay un ciclo de optimización con informe."));
      return panel;
    }
    const f=report.financial || {}, x=report.experiments || {}, r=report.resources || {}, q=report.quantum || {};
    facts(panel,[["Resultado neto",num(f.net_pnl_chf," CHF")],["Realizado",num(f.realized_pnl_chf," CHF")],
      ["En posiciones abiertas",num(f.unrealized_pnl_chf," CHF")],["Comisiones",num(f.fees_chf," CHF")],
      ["Mayor caída",num(f.drawdown_pct," %")],["Operaciones",num(f.operations)]]);
    const money=fold("Riesgo y conciliación");
    facts(money,[["Saldo valorado",num(f.equity_chf," CHF")],["Capital aportado",num(f.capital_contributed_chf," CHF")],
      ["Fecha de valoración",date(f.as_of)],["Compras",num(f.buys)],["Ventas",num(f.sells)],
      ["Días con retorno",num(f.daily_returns_count)],["Sharpe",num(f.sharpe)],["Sortino",num(f.sortino)],
      ["Diferencia con la cartera del motor",num(f.reconciliation?.difference_chf," CHF")]]);
    for (const message of f.diagnostics || []) money.append(node("p",message));
    for (const position of f.instruments || []) {
      const quantity = typeof position.quantity === "string" && position.quantity.trim() ? Number(position.quantity) : position.quantity;
      money.append(node("p",position.instrument+" · "+num(quantity," unidades")+" · realizado "+
        num(position.realized_pnl_chf," CHF")+" · abierto "+num(position.unrealized_pnl_chf," CHF")+" · comisiones "+num(position.fees_chf," CHF")));
    }
    const experiments=fold("Experimentos y cambios de modelo");
    facts(experiments,[["Revisión",x.model_revision ?? "Pendiente"],["Experimentos",num(x.trials)],
      ["Predicciones",num(x.predictions)],["Resultados observados",num(x.outcomes)]]);
    for (const row of x.hypotheses || []) experiments.append(node("p", [row.name,phase(row.state),row.reason].filter(Boolean).join(" · ")));
    for (const row of x.routes || []) experiments.append(node("p",[row.symbol,row.route,row.action,date(row.effective)].filter(Boolean).join(" · ")));
    if (x.episode_study) {
      const study=x.episode_study;
      facts(experiments,[["Posiciones cerradas reproducidas",num(study.episodes)],["Operaciones omitidas en la reproducción",num(study.skipped)],
        ["Neto observado en esas posiciones",num(study.observed_net_chf," CHF")],["Neto hipotético del filtro",num(study.hypothetical_net_chf," CHF")]]);
      if (study.scope) experiments.append(node("p",study.scope));
    }
    const hardware=fold("Oportunidades y participación física");
    facts(hardware,[["Oportunidades vigentes en el ciclo",num(q.current_offers)],["Muestras de aprendizaje físico",num(q.physical_learning?.trained_samples)]]);
    for (const [provider, pending] of Object.entries(q.pending_jobs || {})) hardware.append(node("p",provider+" · "+num(pending," trabajos pendientes")));
    if (current) {
      hardware.append(node("h3","Lectura actual del HP · "+date(current.as_of)));
      for (const row of current.inventory || []) {
        if (!row.direct_hardware_adapter) continue;
        const d=row.dispatch || {}, changed=row.history?.latest_change;
        hardware.append(node("p",[row.provider, row.backend, d.reason, num(d.eligible_offers," candidaturas con plazo"),
          changed ? "Cantidad modificada · "+changed.instrument+" · "+changed.before_qty+" → "+changed.after_qty+" · trabajo "+changed.job_id+" · "+date(changed.evaluated) :
          "Sin cambio de cantidad acreditado en este informe"].filter(Boolean).join(" · ")));
      }
    }
    const resources=fold("Consumo y respaldo");
    facts(resources,[["Tiempo de CPU",num(r.cpu_seconds," s")],["Duración del ciclo",num(r.wall_seconds," s")],
      ["Llamadas externas",num(r.external_calls)],["Tokens externos",num(r.external_tokens)],["Coste externo",num(r.external_cost_eur," €")],
      ["Cuota restante",num(r.remaining_quota)],["Respaldo verificado",date(report.backup?.verified_at)],
      ["Bases verificadas",num(report.backup?.verified_databases)]]);
    const history=fold("Historial de ciclos");
    for (const row of status.history || []) history.append(node("p",[date(row.slot),phase(row.phase),date(row.finished)].join(" · ")));
    return panel;
  }

  function quantumEvidencePanel(q) {
    const panel = section("Control cuántico");
    panel.classList.add("quantum-evidence");
    if (!q) {
      panel.append(empty("El HP todavía no ha enviado el informe cuántico."));
      return panel;
    }
    const date = value => Number.isFinite(value) ? new Date(value * 1000).toLocaleString("es-ES") : "Sin fecha";
    const unit = (value, suffix) => Number.isFinite(value) ? value.toLocaleString("es-ES") + suffix : "Sin medida";
    const side = value => ({buy:"Compra", sell:"Venta"}[value] || "Lado pendiente");
    const item = (parent, label, value) => parent.append(node("p", label + " · " + value));
    const op = q.opportunity;
    if (op) {
      panel.append(node("h3", side(op.side) + " de " + op.instrument));
      item(panel, "Entrada", op.input_hash);
      item(panel, "Vigencia", date(op.created) + " — " + date(op.expires));
      for (const result of op.local || []) {
        item(panel, result.origin === "classical_exact" ? "Óptimo clásico" : "Simulador local", unit(result.target_pct, " % de exposición"));
      }
      for (const result of op.hardware_receipts || []) {
        item(panel, result.provider + " · " + result.backend,
          unit(result.target_pct, " % de exposición") + " · " + unit(result.detections, " mediciones") + " · trabajo " + result.job_id);
      }
      item(panel, "Proveedores pendientes para el acuerdo físico", op.quorum?.missing?.join(", ") || "Ninguno");
    } else {
      panel.append(node("p", q.status === "unverifiable_input" ? "La entrada del circuito no superó la verificación." : "El motor todavía no tiene una oportunidad vigente para comparar."));
    }
    item(panel, "Cargo externo máximo autorizado", unit(q.max_authorized_external_charge_eur, " €"));
    const labels = {physical_jobs:"Adaptador de hardware", local_bqm:"Optimización local",
      local_simulation:"Simulador local", catalog_only:"Catálogo", reference_only:"Referencia sin conexión directa",
      no_direct_adapter:"Sin adaptador directo", no_hardware_adapter:"Sin adaptador físico"};
    for (const row of q.inventory || []) {
      const card = node("details", null, "qpu-provider");
      card.append(node("summary", row.provider + (row.backend ? " · " + row.backend : "") + " · " + (labels[row.adapter] || "Sin clasificar")));
      if (row.technology) item(card, "Tecnología", row.technology);
      if (row.direct_hardware_adapter) {
        item(card, "Último estado comunicado", row.probe_state || "Pendiente de confirmación");
        item(card, "Fecha del informe", date(row.probe_at ?? row.observer_at));
        item(card, "Cuota gratuita restante", unit(row.quota_remaining_seconds, " s"));
        if (row.dispatch) {
          item(card, "Selección de oportunidades", row.dispatch.reason);
          item(card, "Candidaturas con plazo suficiente", unit(row.dispatch.eligible_offers, ""));
          item(card, "Latencia observada (percentil 80)", unit(row.dispatch.recent_latency_s, " s") + " · " + unit(row.dispatch.latency_samples, " trabajos"));
        }
        const jobs = row.jobs_by_state;
        if (jobs != null) item(card, "Trabajos del diario", (jobs.pending || 0) + " pendientes · " + (jobs.completed || 0) +
          " completados · " + (jobs.failed || 0) + " fallidos" + (jobs.submitting ? " · " + jobs.submitting + " en envío" : ""));
        const measurement = row.history?.measurement;
        if (measurement) item(card, "Último resultado recibido", measurement.job_id + " · " + date(measurement.received) +
          " · " + (measurement.accepted ? "aceptado" : "descartado") + (measurement.expired ? " · caducado" : ""));
        const decision = row.history?.latest_change;
        item(card, "Última decisión modificada", decision ? side(decision.side) + " de " + decision.instrument + " · " +
          decision.before_qty + " → " + decision.after_qty + " unidades · trabajo " + decision.job_id + " · " + date(decision.evaluated) : "Sin cambio documentado en este informe");
      }
      panel.append(card);
    }
    const model = q.physical_learning;
    panel.append(node("h3", "Aprendizaje con mediciones físicas"));
    item(panel, "Muestras entrenadas", unit(model?.trained_samples, ""));
    item(panel, "Pendientes de etiqueta", unit(model?.pending, ""));
    item(panel, "Último ajuste", date(model?.last_training_at));
    if (model?.model_version) item(panel, "Versión", model.model_version);
    if (model?.status) item(panel, "Estado del entrenamiento", model.status);
    if (model?.protected_gate) {
      const gate = model.protected_gate;
      item(panel, "Predicción usada en el estudio", gate.selected === "hybrid" ? "Híbrida" : "Clásica");
      item(panel, "Días prospectivos evaluados", gate.days + " de " + gate.required_days);
    }
    if (model && Number.isFinite(model.receipts)) item(panel, "Recibos examinados", unit(model.receipts, ""));
    if (Number.isFinite(model?.independent_utc_days)) item(panel, "Cobertura temporal", unit(model.independent_utc_days, " días UTC"));
    for (const [reason, count] of Object.entries(model?.rejected || {})) {
      item(panel, "Descartes de entrenamiento", unit(count, "") + " · " + reason);
    }
    for (const [provider, samples] of Object.entries(model?.by_provider || {})) {
      item(panel, provider, unit(samples, " ventanas utilizadas en entrenamiento"));
    }
    if (model?.comparison_basis) item(panel, "Evaluación", model.comparison_basis);
    const errorPct = n => Number.isFinite(n) ? (100*n).toLocaleString("es-ES", {maximumFractionDigits:5}) + " %" : "Sin medida";
    for (const [arm, metrics] of Object.entries(model?.metrics || {})) {
      item(panel, "Error absoluto medio reconstruido · " + (arm === "hybrid" ? "híbrido" : "clásico"), errorPct(metrics.mae));
    }
    if (model?.prospective) {
      item(panel, "Comparación prospectiva", unit(model.prospective.mature, " ventanas cerradas") + " · " +
        unit(model.prospective.pending, " pendientes"));
      item(panel, "Error prospectivo clásico", errorPct(model.prospective.classical_mae));
      item(panel, "Error prospectivo híbrido", errorPct(model.prospective.hybrid_mae));
    }
    item(panel, "Promoción a producción", model?.promoted ? "Documentada" : "Pendiente de validación");
    return panel;
  }

  return {
    optimizerPanel,
    quantumEvidencePanel,
    marketCoverage,
    weeklyBudget,
    reasons,
    node,
    section,
    empty,
    assets,
    trades,
    overview,
    statistics,
    lifetime,
    agentsView,
    newsView,
    format,
    timestamp,
    francs,
  };
})();
