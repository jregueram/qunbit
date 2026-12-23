"use strict";
(() => {
  const {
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
  } = UI;
  const $ = (s) => document.querySelector(s),
    links = [...document.querySelectorAll('nav a[href^="#"]')];
  const themeSwitch = $("#theme-switch");
  function theme(value) {
    document.documentElement.dataset.theme = value;
    themeSwitch.textContent = value === "dark" ? "Tema claro" : "Tema oscuro";
  }
  let preference;
  try { preference = localStorage.getItem("qunbit.theme"); } catch {}
  theme(preference || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
  themeSwitch.onclick = () => {
    const value = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    theme(value);
    try { localStorage.setItem("qunbit.theme", value); } catch {}
  };
  const routes = new Map(
    links.map((a) => [a.hash.slice(1), a.querySelector(".fi-symbol + span")?.textContent || a.textContent.trim()]),
  );
  let who = null,
    state = null,
    stats = null,
    agents = [],
    watch = [],
    online = false,
    pending = false,
    accountBusy = false,
    loading = null,
    requestEpoch = 0,
    filter = "",
    previousRoute = "",
    fundIntent = null;
  let config = { registration_available: false },
    configLoaded = false,
    lastOk = null;
  let auxiliarySync = [];
  let latestNews = null,
    newsChecked = 0,
    newsEpoch = -1;
  let verificationToken = null;
  let connectionIssue = "", checking = false;
  const portalUnavailable = "No se puede contactar con el portal de Qunbit. Se volverá a comprobar la conexión.";
  const engineUnavailable = "El portal responde, pero ha perdido la conexión con el motor del HP. Se volverá a comprobar.";
  function updateLiveResult(field) {
    if (!field) return;
    const p=state?.native_portfolio||state?.display_portfolio;
    const pnl=p?.pnl_since_cutover_usd??p?.pnl_usd_mark;
    field.textContent = state?.asof && pnl!=null && Number.isFinite(Number(pnl))
      ? (online ? (state?.native_portfolio ? "Variación paper al bid en USD" : "Resultado paper en la última valoración USD") : "Última valoración guardada")
        + " · " + timestamp(state.asof) + " · " + format(pnl, UI.dollars)
      : "Esperando una valoración de la cartera paper.";
  }
  function marketComputeSection() {
    const section = node("section", null, "market-compute");
    const heading = node("h3", "Comparaciones de mercados");
    const status = node("p", "Esperando una lectura del HP.", "market-compute-status");
    const metrics = node("dl");
    const sources = node("p", "", "market-compute-sources");
    const sample = node("details");
    sample.append(node("summary", "Ver muestra y recibo"));
    const body = node("div");
    sample.append(body);
    sample.hidden = true;
    section.append(heading, status, metrics, sources, sample);
    const numeric = new Intl.NumberFormat("es-ES", {maximumFractionDigits: 2});
    const date = t => Number.isFinite(t) ? new Date(t * 1000).toLocaleString("es-ES") : "";
    const has = Number.isFinite;
    const age = (current, start) => {
      if (!has(current) || !has(start) || start > current) return "";
      const delta = Math.floor(current - start);
      return delta < 60 ? delta + " s" : delta < 3600 ? Math.floor(delta / 60) + " min" : Math.floor(delta / 3600) + " h";
    };
    const names = {same_pair: "Mismo par entre plazas", cross_asset: "Diferenciales de activos distintos"};
    let lastSampleAt;
    function draw(data, asOf, failed = false) {
      metrics.replaceChildren();
      body.replaceChildren();
      sources.textContent = "";
      sample.hidden = true;
      if (!data || failed) {
        status.textContent = (failed ? "Sin conexión con el medidor." : "Medidor sin datos.") +
          (has(lastSampleAt) ? " Última medición recibida el " + date(lastSampleAt) + "." : "");
        return;
      }
      const measured = date(data.measured_at);
      if (has(data.measured_at)) lastSampleAt = data.measured_at;
      const stale = has(asOf) && has(data.measured_at) && asOf - data.measured_at > Math.max(15, 3 * (data.window_seconds || 1));
      const live = data.state === "running" && measured && !stale;
      const states = {running: live ? "En marcha" : "Última medición guardada", measuring: "Midiendo la primera ventana",
        no_fresh_data: "Esperando cotizaciones recientes", stopped: "Medidor detenido"};
      status.textContent = (states[data.state] || "Estado pendiente") +
        (measured ? " · Medición del " + measured : "");
      const add = (label, value, unit = "") => {
        if (!has(value)) return;
        const row = node("div");
        row.append(node("dt", label), node("dd", numeric.format(value) + unit));
        metrics.append(row);
      };
      if (live || measured) {
        add(live ? "Comparaciones por segundo" : "Última tasa medida", data.per_second, " /s");
        add("Media de los últimos 60 s", data.rolling_60s, " /s");
        add("Comparaciones en 5 min", data.last_5m_count);
        add("Mismo par entre plazas · 5 min", data.same_pair_count_5m);
        add("Activos distintos · 5 min", data.cross_asset_count_5m);
        add("Segundos procesados en 5 min", data.processed_seconds_5m, " s");
      }
      const parts = [];
      if (has(data.window_count) && has(data.window_seconds) && measured)
        parts.push("Última ventana: " + numeric.format(data.window_count) + " comparaciones en " + numeric.format(data.window_seconds) + " s.");
      if (Array.isArray(data.sources) && data.sources.length)
        parts.push("Plazas: " + data.sources.join(", ") + ".");
      if (has(data.products)) parts.push(numeric.format(data.products) + " productos observados.");
      if (has(data.newest_source_at)) {
        const old = age(asOf, data.newest_source_at);
        parts.push("Cotización más reciente: " + date(data.newest_source_at) + (old ? " (hace " + old + ")" : "") + ".");
      }
      if (has(data.oldest_source_at)) parts.push("Más antigua: " + date(data.oldest_source_at) + ".");
      if (has(data.target_per_second)) parts.push("Objetivo: " + numeric.format(data.target_per_second) + " comparaciones/s.");
      sources.textContent = parts.join(" ");
      const s = data.sample;
      if (s?.left && s?.right) {
        sample.hidden = false;
        body.append(node("p", (names[s.comparison] || "Comparación de cotizaciones") + " · " + s.left + " / " + s.right));
        const facts = [];
        if (s.quote) facts.push("Divisa " + s.quote);
        if (has(s.left_spread_bps) && has(s.right_spread_bps))
          facts.push("Diferenciales de cada plaza " + numeric.format(s.left_spread_bps) + " y " + numeric.format(s.right_spread_bps) + " pb");
        if (has(s.difference_bps)) facts.push("Diferencia " + numeric.format(s.difference_bps) + " pb");
        if (facts.length) body.append(node("p", facts.join(" · ")));
        if (has(s.left_at) && has(s.right_at))
          body.append(node("p", "Cotizaciones de la muestra · " + date(s.left_at) + " / " + date(s.right_at)));
        if (s.receipt) body.append(node("p", "Recibo SHA-256 · " + s.receipt, "compute-receipt"));
      }
    }
    return {section, draw};
  }
  function teamCapacitySection() {
    const box=node("section",null,"team-capacity");
    const title=node("h3","Trabajo por equipo");
    const status=node("p","Consultando recibos del equipo…","team-live-status");
    const metrics=node("dl",null,"team-capacity-metrics");
    const list=node("div",null,"team-capacity-devices");
    const note=node("small","Cada registro de cómputo cuenta una vez, aunque use varios hilos. El contacto indica presencia. Un equipo puede estar disponible sin recibir tareas. Una tarea puede resumir varias variaciones de precio. La IA y los lotes privados se muestran aparte.");
    const breakdown=node("div",null,"team-capacity-devices");
    box.append(title,status,metrics,breakdown,list,note);
    const n=v=>Number.isFinite(v)?new Intl.NumberFormat("es-ES",{maximumFractionDigits:2}).format(v):"—";
    function draw(data,failed=false) {
      if(failed || !data || !Array.isArray(data.devices) || data.sources?.queue!==true || data.sources?.volunteers!==true || data.sources?.cluster!==true || !data.kinds_5m) {
        status.textContent="Medición no disponible o incompleta. No se afirma que la red esté parada.";
        box.dataset.stale="true";metrics.replaceChildren();breakdown.replaceChildren();list.replaceChildren();return;
      }
      box.dataset.stale="false";
      const t=data.totals_5m || {},h=data.totals_24h||{};
      status.textContent="ZBook · "+new Date(data.as_of*1000).toLocaleTimeString("es-ES")+" · últimos 5 min";
      metrics.replaceChildren();list.replaceChildren();
      for(const [label,value] of [
        ["Con contacto en 90 s, incluido el ZBook",data.recent_devices],
        ["Equipos de cómputo registrados",data.registered_devices],
        ["Equipos con tareas aceptadas · 5 min",data.public_contributing_devices],
        ["Tareas públicas aceptadas · 5 min",t.tasks],
        ["Tareas por minuto",data.tasks_per_min],
        ["Variaciones de precio por minuto",data.returns_per_min],
        ["Tareas reservadas y vigentes",data.active_tasks],
        ["Tareas públicas · 24 h",h.tasks],
        ["Tiempo medido de revisión IA · 5 min (s)",data.measured_review_s]
      ]) {
        const cell=node("div");cell.append(node("dt",label),node("dd",n(value)));metrics.append(cell);
      }
      const kinds=k=>[["histories","históricos"],["risk","análisis de riesgo"],["summaries","resúmenes"],
        ["news","noticias"],["grid","simulaciones de estrategias"],["forecasts","pronósticos"]]
        .filter(([key])=>k?.[key]>0).map(([key,name])=>name+" "+n(k[key])).join(" · ");
      breakdown.replaceChildren();
      const active=data.devices.filter(d=>d.recent_contact).map(d=>d.family==="hp"?"ZBook":d.name);
      if(active.length)breakdown.append(node("small","Contacto reciente · "+active.join(" · ")));
      if(t.tasks>0)breakdown.append(node("small","Tareas por tipo · "+kinds(data.kinds_5m)));
      breakdown.append(node("small","Por minuto · "+n(data.numerical_per_min)+" cálculos numéricos y "+
        n(data.forecasts_per_min)+" pronósticos. Las reservas indican el trabajo en curso en el momento de la lectura."));
      if(data.unattributed_5m?.tasks)breakdown.append(node("small",n(data.unattributed_5m.tasks)+" tareas sin equipo identificado en esta ventana."));
      if(data.sources?.specialists===false)breakdown.append(node("small","Medición de especialistas no disponible."));
      for(const s of data.specialists_5m||[]) breakdown.append(node("small",
        s.executor+" · Lotes privados de especialistas verificados "+n(s.batches)+
        " · Consultados en el registro "+n(s.viewed)+" · Enviados a revisión IA "+n(s.advisory)));
      for(const d of data.devices) {
        const item=node("article",null,"team-device-row"),heading=node("div");
        heading.append(node("strong",d.family==="hp"?"ZBook · servidor":d.name),node("small",d.paused?"Pausado":d.recent_contact?"Contacto reciente":"Sin contacto reciente","team-presence"));
        const w=d.window_5m||{},day=d.window_24h||{};
        const value=node("p",n(w.tasks)+" tareas en 5 min · "+n(w.tasks/5)+" por minuto");
        const detail=node("small",n(day.tasks)+" tareas en 24 h · "+n(d.active_tasks)+" reservas vigentes");
        item.append(heading,value);
        if(w.tasks>0)item.append(node("small",kinds(d.kinds_5m)));
        if(Number.isFinite(d.verified_5m))item.append(node("small",n(d.verified_5m)+" recibos del nodo verificados · "+
          n(d.consumed_5m-d.clock_anomalies_5m)+" usados por Qunbit con fecha válida · "+n(d.slots)+" hilos asignados"));
        if(d.clock_anomalies_5m)item.append(node("small",n(d.clock_anomalies_5m)+" recibos con desfase temporal en el consumo."));
        if(w.returns>0)item.append(node("small",n(w.returns)+" variaciones de precio resumidas"));
        item.append(detail);
        if(Number.isFinite(d.share_pct)) {
          const bar=node("progress");bar.max=100;bar.value=d.share_pct;
          item.append(node("small",n(d.share_pct)+" % de las tareas públicas de la red (5 min)"),bar);
        }
        const spec=[];
        if(d.cores!=null)spec.push("Núcleos lógicos declarados: "+String(d.cores));
        if(d.model_available)spec.push("Contexto local: "+n(d.model_context)+" tokens");
        if(Number.isFinite(d.reported_tokens_per_s))spec.push("Muestra declarada: "+n(d.reported_tokens_per_s)+" tokens/s");
        if(d.review_ms>0)spec.push("Revisión IA medida: "+n(d.review_ms/1000)+" s");
        if(spec.length)item.append(node("small",spec.join(" · ")));
        list.append(item);
      }
      if(data.unattributed_24h?.tasks)list.append(node("small",
        "Recibos históricos sin dispositivo atribuible: "+n(data.unattributed_24h.tasks)+" en 24 h. Incluidos en el total, no en el número de dispositivos."));
      if(data.omitted_devices)list.append(node("small",n(data.omitted_devices)+" dispositivos adicionales incluidos en los totales."));
    }
    return {section:box,draw};
  }
  function computeShareWidget() {
    const card = node("section", null, "compute-share");
    const header = node("header"), updated = node("small", "Consultando al HP…");
    header.append(node("h2", "Cómputo del equipo"), updated);
    const description = node("p", "El HP decide las compras y ventas con sus controles de riesgo. Cada equipo toma de la cola común estadísticas y comparaciones de mercado según su capacidad. La actividad cubre los últimos cinco minutos.");
    const rows = node("ul"), note = node("p", "", "compute-note");
    const general = node("section");
    const generalText = node("p", "", "compute-note");
    general.append(node("h3", "Último cálculo general"), generalText);
    general.hidden = true;
    const market = marketComputeSection(), team = teamCapacitySection();
    card.append(header,team.section,node("h3", "Revisiones y actividad del equipo propietario"), description, rows, note, general, market.section);
    const toggle = node("button");
    const feedback = node("small");
    toggle.hidden = true;
    const shareChoice=node("label"), shareInput=node("input");
    shareInput.type="checkbox";
    shareChoice.hidden=true;
    shareChoice.append(shareInput,document.createTextNode(" Compartir capacidad para estadísticas y comparaciones"));
    shareInput.onchange=()=>{
      const bridge=window.QunbitLocalQwen;
      if(bridge?.general)shareInput.checked=bridge.general(shareInput.checked?"start":"stop")==="on";
      backgroundStatus();
    };
    card.append(shareChoice,toggle,feedback);
    function backgroundStatus() {
      const bridge = window.QunbitLocalQwen;
      shareChoice.hidden=!bridge?.general;
      if(bridge?.general)shareInput.checked=bridge.general("status")==="on";
      if (!bridge?.background) return;
      toggle.hidden = false;
      const active = bridge.background("status") === "on";
      toggle.textContent = active ? "Detener cómputo en segundo plano" : "Aportar en segundo plano";
      toggle.disabled = !active && !!bridge.general && !shareInput.checked;
      toggle.onclick = () => {
        const response = bridge.background(active ? "stop" : "start");
        feedback.textContent = ["on","off"].includes(response) ? "" : response;
        setTimeout(backgroundStatus, 500);
      };
    }
    const percent = new Intl.NumberFormat("es-ES", {style: "percent", maximumFractionDigits: 1});
    const seconds = new Intl.NumberFormat("es-ES", {maximumFractionDigits: 2});
    const epoch = requestEpoch;
    let lastRead = "";
    let lastSnapshot = null;
    function deviceRow(device, result, cached = false) {
      const row = node("li"), heading = node("div"), metrics = node("dl", null, "device-metrics");
      const presence = cached ? "Conexión sin confirmar" : device.online === true ? "Conectado" : device.online === false ? "Sin conexión reciente" : "Conexión sin confirmar";
      heading.append(node("strong", device.name), node("small", presence, "device-presence"));
      const windowMinutes = Number.isFinite(result.window_s) ? Math.round(result.window_s / 60) : 5;
      const relative = t => {
        if (!Number.isFinite(t) || !Number.isFinite(result.as_of) || t > result.as_of) return "";
        const secondsAgo = Math.floor(result.as_of - t);
        if (secondsAgo < 5) return "ahora";
        if (secondsAgo < 60) return "hace " + secondsAgo + " s";
        if (secondsAgo < 3600) return "hace " + Math.floor(secondsAgo / 60) + " min";
        if (secondsAgo < 86400) return "hace " + Math.floor(secondsAgo / 3600) + " h";
        return "hace " + Math.floor(secondsAgo / 86400) + " d";
      };
      function metric(label, reading, last, context) {
        const cell = node("div"), title = node("dt", label);
        const total = reading?.window_count;
        const count = Number.isInteger(total) && total >= 0 ? total + " en " + windowMinutes + " min" : "Recuento sin datos";
        const value = node("dd", count);
        cell.append(title, value);
        const age = cached && Number.isFinite(last) ? new Date(last*1000).toLocaleString("es-ES") : relative(last);
        if (age) {
          const latest = node("small", [context,age].filter(Boolean).join(" · "));
          latest.title = new Date(last * 1000).toLocaleString("es-ES");
          cell.append(latest);
        } else if (reading && reading.last === null && total === 0) {
          cell.append(node("small", "Sin recibo anterior disponible"));
        }
        metrics.append(cell);
      }
      const paper = device.paper, last = paper?.last;
      const reported = Number.isFinite(last?.finished);
      const stamp = reported ? last.finished : device.last_at;
      const round = reported ? last.seq : device.last_seq;
      const duration = reported ? last.duration_ms : device.last_ms;
      const reviewContext = [Number.isInteger(round) ? "Ronda " + round : "Última revisión"];
      if (Number.isFinite(duration)) reviewContext.push(seconds.format(duration / 1000) + " s");
      metric("Revisiones paper", paper, stamp, reviewContext.join(" · "));
      if (device.controls) {
        const check = device.controls.last;
        const detail = check ? ["Ronda " + check.seq, check.opinion] : [];
        if (check?.native_only) detail.push("control nativo");
        else if (Number.isInteger(check?.observed) && check.observed > 0) detail.push("con especialistas");
        if (Number.isFinite(check?.duration_ms)) detail.push(check.duration_ms + " ms");
        metric("Controles de propuestas del HP", device.controls, check?.finished, detail.join(" · "));
      }
      const generalJob = device.general?.last;
      const generalContext = ["Último cálculo", generalJob?.instrument, generalJob?.source].filter(Boolean).join(" · ");
      metric("Cálculos generales", device.general, generalJob?.finished, generalContext);
      row.append(heading,metrics);
      if (device.capacity) {
        const c = device.capacity;
        const caption = c.fresh && c.input_token_budget > 0
          ? "Modelo local · contexto " + c.context_tokens + " tokens · entrada hasta " +
            c.input_token_budget + " · salida reservada " + c.max_output_tokens + " · margen " + c.safety_tokens
          : (c.fresh ? "Disponible para cálculo numérico. Modelo pendiente de confirmación."
                     : "Perfil de inferencia pendiente de actualización.");
        row.append(node("small", caption));
      }
      const generalCounts = result.devices.map(d => d.general?.window_count);
      if (generalCounts.every(n => Number.isSafeInteger(n) && n >= 0)) {
        const total = generalCounts.reduce((sum, count) => sum + count, 0);
        if (total > 0) row.append(node("small", percent.format(device.general.window_count / total) +
          " de " + total + " cálculos generales del equipo en " + windowMinutes + " min"));
      }
      const offer = paper?.last_offer;
      const offerEvents = {open:"ofrecida", expired_without_result:"vencida sin resultado recibido",
        abstained:"con abstención comunicada", late:"con respuesta fuera de plazo", error:"con respuesta inválida o error local"};
      if (offer && Number.isInteger(offer.seq) && offer.seq !== round && Object.hasOwn(offerEvents,offer.state)) {
        const observation = offer.observation?.status === offer.state ? offer.observation : null;
        const when = observation?.received ?? (offer.state === "open" ? offer.issued :
          offer.state === "expired_without_result" ? offer.expires : null);
        const at = cached && Number.isFinite(when) ? new Date(when*1000).toLocaleString("es-ES") : relative(when);
        const parts = ["Revisión " + offer.seq + " " + offerEvents[offer.state],at];
        const causes = {context_limit:"la entrada superó el contexto del modelo", input_limit:"entrada demasiado larga",
          runner_timeout:"inferencia fuera de plazo", runner_failure:"falló el ejecutable del modelo",
          invalid_output:"respuesta sin dictamen válido", device_busy:"dispositivo ocupado", model_missing:"modelo ausente",
          unsupported:"entorno incompatible", local_io:"error de lectura o escritura local"};
        if (offer.state === "error" && Object.hasOwn(causes, observation?.error_code)) parts[0] = "Revisión " + offer.seq + " · " + causes[observation.error_code];
        if (Number.isFinite(observation?.duration_ms)) parts.push(seconds.format(observation.duration_ms/1000) + " s de inferencia");
        row.append(node("small",parts.filter(Boolean).join(" · ")));
      }
      const validShare = Number.isFinite(device.pct) && device.pct >= 0 && device.pct <= 100;
      if (validShare && Number.isFinite(device.ms) && device.ms > 0) {
        const track=node("progress");
        track.max=100;
        track.value=device.pct;
        track.setAttribute("aria-hidden","true");
        row.append(node("small",percent.format(device.pct / 100) + " del tiempo de revisión · " +
                        seconds.format(device.ms / 1000) + " s"),track);
      } else if (Number.isFinite(device.last_pct) && Number.isInteger(device.last_seq) && Number.isFinite(device.last_at)) {
        const history = node("details");
        history.append(node("summary","Último reparto histórico"), node("small", percent.format(device.last_pct / 100) +
          " del tiempo de la ronda " + device.last_seq + " · " + new Date(device.last_at * 1000).toLocaleString("es-ES")));
        row.append(history);
      }
      if (device.unmeasured > 0) row.append(node("small",device.unmeasured + " revisiones sin duración registrada"));
      return row;
    }


    async function refresh() {
      if (!card.isConnected || epoch !== requestEpoch) return;
      if (!document.hidden && !card.hidden) {
        backgroundStatus();
        try {
          const result = await api("qwen", {action: "compute_share"});
          if (!card.isConnected || epoch !== requestEpoch) return;
          if (!Array.isArray(result.devices)) throw Error("Respuesta incompleta");
          const list = document.createDocumentFragment();
          for (const device of result.devices) list.append(deviceRow(device,result));
          rows.replaceChildren(list);
          lastSnapshot = {devices:result.devices, as_of:result.as_of, window_s:result.window_s};
          market.draw(result.market_comparisons, result.as_of);
          team.draw(result.team_capacity);
          const batch = result.general;
          general.hidden = !batch;
          if (batch) {
            generalText.textContent = batch.worker+" calculó "+batch.count+" variaciones de "+batch.instrument+
              " en "+batch.source+". "+batch.positive+" fueron positivas. Intervalo observado: "+
              seconds.format(batch.minimum_bp/100)+" % a "+seconds.format(batch.maximum_bp/100)+
              " %. Datos hasta "+new Date(batch.end*1000).toLocaleString("es-ES")+"."+
              (Number.isFinite(batch.finished) ? " Trabajo terminado el "+new Date(batch.finished*1000).toLocaleString("es-ES")+"." : "");
          }
          note.textContent = result.devices.some(d => Number.isFinite(d.pct))
            ? "" : "El HP puede operar aunque todos los móviles se desconecten.";
          lastRead = new Date().toLocaleTimeString("es-ES");
          updated.textContent = "Actualizado a las " + lastRead;
        } catch {
          if (!card.isConnected || epoch !== requestEpoch) return;
          market.draw(null, null, true);
          team.draw(null,true);
          if (lastSnapshot) {
            rows.replaceChildren(...lastSnapshot.devices.map(d => deviceRow(d,lastSnapshot,true)));
          } else {
            rows.replaceChildren();
            general.hidden = true;
          }
          updated.textContent = lastRead ? "Sin actualizar desde las " + lastRead : "Datos del HP pendientes";
          note.textContent = lastSnapshot ? "Se muestran los trabajos de la última lectura a las " + lastRead + "." : "Esperando la primera lectura del HP.";
        }
      }
      if (card.isConnected && epoch === requestEpoch) setTimeout(refresh, 5000);
    }
    queueMicrotask(refresh);
    return card;
  }
  function algorithmSummary() {
    const card=node("section",null,"priority-analysis");
    card.append(node("h2","Análisis del algoritmo"));
    const status=node("p","Consultando el último análisis del HP…");
    const figures=node("p");
    const analysis=node("p");
    const link=node("a","Ver análisis y pruebas");
    link.href="#aprendizaje";
    const live=node("p");
    live.dataset.livePaperResult="";
    updateLiveResult(live);
    card.append(live,status,figures,analysis,link);
    async function refreshAnalysis(){
      try {
        const {optimizer:o}=await api("learning/evidence");
        const f=o.report?.financial, h=o.report?.quantum?.physical_learning;
        const states={watching:"Siguiendo las operaciones",analyzing:"Analizando datos nuevos",starting:"Iniciando",retrying:"Reintentando el análisis",stopped:"Aprendizaje detenido"};
        const when=value=>Number.isFinite(value)?new Date(value*1000).toLocaleString("es-ES"):"pendiente";
        status.textContent=(states[o.worker?.state]||"Estado sin confirmar")+" · Última comprobación del motor: "+when(o.worker?.checked)+". Último análisis terminado: "+when(o.last_cycle)+".";
        const money=v=>UI.equivalent(v);
        const native=state?.native_portfolio;
        if(native?.kind==="native_portfolio_v1") figures.textContent="Comisiones de la campaña actual: "+UI.nativeFees(native)+".";
        else figures.textContent=f?"Resultado al cierre de ese análisis: "+money(f.net_pnl_chf)+". Comisiones acumuladas: "+money(f.fees_chf)+".":"Esperando una valoración de la cartera.";
        analysis.textContent=h?("Muestras cuánticas estudiadas: "+(h.trained_samples??0)+". "+(h.promoted?"Modelo híbrido validado.":"El modelo híbrido sigue a prueba.")):"Pendiente de resultados cuánticos.";
      }catch(e){status.textContent=err(e);figures.textContent="";analysis.textContent="";}
      if(card.isConnected)setTimeout(checkAnalysis,15000);
    }
    function checkAnalysis(){
      if(!card.isConnected)return;
      if(document.hidden)setTimeout(checkAnalysis,15000);
      else void refreshAnalysis();
    }
    void refreshAnalysis();
    return card;
  }
  let deviceTurn=null, localWidgetListener;
  window.addEventListener("qunbit-local-qwen",async event=>{
    const d=event.detail||{}, turn=deviceTurn;
    if(!turn || d.id!==turn.id || turn.epoch!==requestEpoch || turn.saving)return;
    const notify=text=>window.dispatchEvent(new CustomEvent("qunbit-turn-update",{detail:text}));
    if(d.status==="error"){deviceTurn=null;notify(d.text||"La respuesta local ha fallado.");return;}
    if(d.status!=="answer" || typeof d.text!=="string" || !d.text.trim())return;
    turn.answer=d.text;if(d.model)turn.model=d.model;turn.saving=true;
    notify("Guardando la conversación en el HP…");
    try{
      await api("qwen",{action:"device_turn",id:turn.id,question:turn.question,answer:turn.answer,...(turn.model?{model:turn.model}:{})});
      deviceTurn=null;notify("Conversación guardada.");
    }catch(error){
      turn.saving=false;notify("Respuesta disponible en la tablet. Pendiente de guardar en el HP.");
    }
  });
  const androidPeer=window.createQunbitPeer?.({
    api,bridge:()=>window.QunbitLocalQwen,
    notify:text=>window.dispatchEvent(new CustomEvent("qunbit-peer-state",{detail:text})),
    session:()=>who && online && !document.hidden && !deviceTurn ? requestEpoch+":"+who : null
  });
  window.addEventListener("qunbit-local-qwen",e=>androidPeer?.onLocal(e.detail));
  window.addEventListener("qunbit-local-ready",()=>void androidPeer?.tick());
  function qwenWidget() {
    const panel = document.createElement("section");
    panel.className = "card";
    panel.id = "qwen-widget";
    panel.innerHTML = `<h2>Habla con el equipo</h2>
      <div role="log" aria-label="Conversación con el equipo" aria-live="polite" class="qwen-chat"></div>
      <form class="qwen-compose"><label>Tu pregunta<input maxlength="600" required placeholder="¿Por qué esperaste para comprar?"></label>
      <button type="submit">Enviar</button>
      <label class="qwen-device-choice" hidden><input type="checkbox"> Responder con el modelo de este dispositivo</label></form>
      <p class="qwen-status" role="status"></p><button class="qwen-install" hidden>Preparar Qwen en esta tablet</button>
      <section class="qwen-feed" aria-label="Actividad reciente"><h3>Actividad reciente</h3>
        <article class="qwen-latest-trade" hidden><h4>Última operación simulada</h4><div></div></article>
        <div class="qwen-recent-fills" hidden></div><ol></ol><p role="status"></p><button hidden type="button">Ver actividad anterior</button></section>
      <details class="qwen-activity"><summary>Decisiones y actividad</summary><p class="qwen-audit"></p>
        <div class="qwen-decisions"></div>
        <details><summary>Reglas, trabajos y propuestas</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere"></pre></details>
      </details>`;
    const form=panel.querySelector("form"), input=form.querySelector("input"), button=form.querySelector("button");
    const note=panel.querySelector(".qwen-audit"), chat=panel.querySelector("[role=log]"),
      feedback=panel.querySelector(".qwen-status"), install=panel.querySelector(".qwen-install");
    const historyWarning=node("p");
    historyWarning.hidden=true;
    chat.before(historyWarning);
    if(deviceTurn && deviceTurn.epoch!==requestEpoch)deviceTurn=null;
    const deviceChoice=form.querySelector(".qwen-device-choice");
    let local=window.QunbitLocalQwen;
    const activity=panel.querySelector(".qwen-activity");
    const feed=panel.querySelector(".qwen-feed"), stream=feed.querySelector("ol"),
      earlier=feed.querySelector("button"), announcement=feed.querySelector("[role=status]");
    const timeline=new Map();
    const pinned=feed.querySelector(".qwen-latest-trade");
    const recentFills=feed.querySelector(".qwen-recent-fills");
    let recentIds=new Set(), recentSignature="", pinnedSignature="";
    let before=null, fetching=false, initialized=false, pinnedId, campaign;
    const visibleReceipts=new Set();
    const seen=typeof IntersectionObserver!=="undefined" ? new IntersectionObserver(entries=>{
      for(const entry of entries){
        if(entry.isIntersecting && entry.intersectionRatio>=0.1)visibleReceipts.add(entry.target);
        else visibleReceipts.delete(entry.target);
      }
      requestAnimationFrame(ackVisible);
    },{threshold:[0,0.1]}) : null;
    function ackVisible(){
      if(document.hidden || !panel.isConnected)return;
      for(const el of visibleReceipts){
        if(el.isConnected && !el.hidden && el.dataset.receipt)void androidPeer?.acknowledge(el.dataset.receipt);
        else visibleReceipts.delete(el);
      }
    }
    function presentActivity(item){
      if(!item || item.title!=="Segunda opinión de Qwen")return item;
      // Older HPs sent the same label for pretrade and shadow records without a policy identifier.
      const text = (value) => typeof value==="string" ? value.replace(/Qwen está revisando/g,"El HP está revisando")
        .replace(/\s*Esta comparación sirve para evaluar el modelo\./g,"").trim() : value;
      const caption="Revisión registrada en el HP";
      return {...item, title:caption, headline:caption, summary:text(item.summary || item.detail),
        detail:[text(item.detail),"Este registro antiguo no identifica el modelo ni la etapa de la revisión."].filter(Boolean).join(" ")};
    }
    function participation(proof){
      if(!proof || proof.policy!=="hp-specialists-on-demand-v1")return null;
      const entries=Array.isArray(proof.participants)?proof.participants:[];
      const box=node("details",null,"proposal-participants");
      const count=new Set(entries.map(p=>p.model)).size;
      box.append(node("summary","Especialistas de la propuesta · "+count+(count===1?" modelo con aportación":" modelos con aportación")));
      const roleNames = ids => ids.map(id=>{
        const a=agents.find(item=>item.id===id);
        return a ? id+" · "+a.name : String(id);
      }).join("; ");
      if(proof.requested_roles?.length)
        box.append(node("p","Roles pertinentes · "+roleNames(proof.requested_roles)));
      if(proof.queued_roles?.length && proof.queue_receipt)
        box.append(node("p","Solicitud de cálculo registrada para después · "+roleNames(proof.queued_roles)));
      if(entries.length){
        const list=node("ul");
        const origins={prior_verified_observation:"Observación anterior verificada",historical:"Contexto de un ciclo anterior",prior:"Contexto de un ciclo anterior",prior_cycle:"Contexto de un ciclo anterior",
          verified_history:"Evidencia histórica verificada",current:"Dictamen específico de esta propuesta",
          proposal:"Dictamen específico de esta propuesta",proposal_specific:"Dictamen específico de esta propuesta",
          retrieval:"Recuperación de evidencia",embedding:"Recuperación de evidencia"};
        for(const row of entries){
          const info=[row.model,row.kind==="embedding"?"Memoria vectorial":"Razonamiento"];
          if(row.origin)info.push(origins[row.origin] || String(row.origin).replaceAll("_"," "));
          if(row.roles?.length)info.push("Roles "+roleNames(row.roles));
          if(row.cycle!=null)info.push("Ciclo "+row.cycle);
          if(Number.isFinite(row.finished))info.push(new Date(row.finished*1000).toLocaleString("es-ES"));
          const item=node("li",info.join(" · "));
          for(const observation of row.observations || []){
            const note=[observation.cycle!=null?"Ciclo "+observation.cycle:null];
            if(observation.data_at)note.push("Fuente del "+new Date(typeof observation.data_at==="number"?observation.data_at*1000:observation.data_at).toLocaleString("es-ES"));
            if(Number.isFinite(observation.finished))note.push("Revisión del "+new Date(observation.finished*1000).toLocaleString("es-ES"));
            if(observation.effect==="risk_veto")note.push("Confirmó un veto de riesgo");
            if(observation.effect==="context")note.push("Aportó contexto");
            if(observation.summary)note.push(observation.summary);
            item.append(node("small",note.filter(Boolean).join(" · ")));
          }
          list.append(item);
        }
        box.append(list);
      }else{
        box.append(node("p",proof.passed_controls
          ? "La operación pasó los controles del motor. En esta propuesta no consta una aportación de un modelo local."
          : "En esta propuesta no consta una aportación de un modelo local."));
      }
      if(proof.request_id)box.append(node("small","Identificador de la propuesta · "+proof.request_id));
      if(proof.proposal_hash)box.append(node("small","Huella de la propuesta · "+proof.proposal_hash));
      if(proof.digest)box.append(node("small","Huella del recibo · "+proof.digest));
      return box;
    }
    function eventContent(raw){
      const item=presentActivity(raw);
      const time=node("time",new Date(item.at*1000).toLocaleString());
      time.dateTime=new Date(item.at*1000).toISOString();
      const parts=[time,node("strong",item.headline || item.title),node("p",item.summary || item.detail)];
      if(item.summary && item.detail && item.summary !== item.detail){
        const details=node("details");
        details.append(node("summary","Ver el detalle"),node("p",item.detail));
        parts.push(details);
      }
      const proof=participation(item.routing_evidence);
      if(proof)parts.push(proof);
      return parts;
    }
    async function readActivity(older=false){
      if(fetching || document.hidden || (older && before===null))return;
      fetching=true;
      earlier.disabled=true;
      try{
        const data=await api("qwen",older?{action:"activity",before}:{action:"activity"});
        if(!Array.isArray(data.items))throw new Error("No se pudo leer la actividad.");
        if(campaign!==data.campaign_started){
          if(initialized){
            timeline.clear();
            visibleReceipts.clear();
            stream.replaceChildren();
            recentFills.replaceChildren();
            recentFills.hidden=true;
            pinned.hidden=true;
            pinnedId=null;
            pinnedSignature="";
            recentSignature="";
            recentIds.clear();
            before=null;
            initialized=false;
          }
          campaign=data.campaign_started;
          if(older)return;
        }
        const wasReading=stream.scrollTop>1;
        const anchor=wasReading && [...stream.children].find(el=>el.offsetTop+el.offsetHeight>stream.scrollTop);
        const position=anchor?anchor.offsetTop-stream.scrollTop:0;
        const overlap=data.items.some(item=>timeline.has(item.id));
        if(older || !initialized || (data.items.length && !overlap))before=data.next??null;
        const previousPin=pinnedId;
        let fillsChanged=false;
        if(!older && Array.isArray(data.latest_trades)){
          const fills=data.latest_trades.slice(1);
          const signature=JSON.stringify(fills);
          if(signature!==recentSignature){
            recentSignature=signature;
            recentIds=new Set(fills.map(item=>item.id));
            recentFills.replaceChildren(...fills.map(item=>{
              const entry=node("article");
              entry.append(...eventContent(item));
              return entry;
            }));
            recentFills.hidden=!fills.length;
            fillsChanged=true;
          }
        }
        if(!older && Object.hasOwn(data,"latest_trade")){
          const trade=data.latest_trade;
          pinnedId=trade?.id;
          const signature=JSON.stringify(trade || null);
          if(signature!==pinnedSignature){
            pinnedSignature=signature;
            pinned.querySelector("div").replaceChildren(...(trade?eventContent(trade):[]));
            pinned.hidden=!trade;
            pinned.dataset.receipt=pinnedId||"";
            if(trade)seen?.observe(pinned);
          }
        }
        let added=0, change="";
        for(const raw of data.items){
          const item=presentActivity(raw);
          const previous=timeline.get(item.id);
          const signature=JSON.stringify(item);
          if(previous?.signature===signature)continue;
          if(!change)change=(previous?"Actividad actualizada · ":"Nueva actividad · ")+(item.headline || item.title);
          const el=node("li");
          el.append(...eventContent(item));
          if(item.kind==="consensus"){el.dataset.receipt=item.id;seen?.observe(el);}
          if(previous){seen?.unobserve(previous.el);visibleReceipts.delete(previous.el);}
          timeline.set(item.id,{at:item.at,id:item.id,signature,el});added++;
        }
        if(added || fillsChanged || previousPin!==pinnedId){
          const entries=[...timeline.values()].filter(item=>item.id!==pinnedId && !recentIds.has(item.id)).sort((a,b)=>b.at-a.at || String(b.id).localeCompare(String(a.id)));
          stream.replaceChildren(...entries.map(entry=>entry.el));
          if(anchor?.isConnected)stream.scrollTop=anchor.offsetTop-position;
          else if(!wasReading)stream.scrollTop=0;
        }
        if(!timeline.size)announcement.textContent="Aún no hay actividad registrada.";
        else if(added && !older && initialized)announcement.textContent=change;
        else if(!initialized || older)announcement.textContent="";
        initialized=true;
        earlier.hidden=before===null;
      }catch(error){announcement.textContent=err(error);}
      finally{fetching=false;earlier.disabled=false;}
    }
    earlier.onclick=()=>void readActivity(true);
    void readActivity();
    let deviceState="missing", turns=[], chatSignature, serverBusy=false, decisionContext="";
    function drawChat(){
      const items=turns.slice();
      const pending=deviceTurn?.epoch===requestEpoch ? deviceTurn : null;
      if(pending&&!items.some(t=>t.id===pending.id && t.role==="user"))
        items.push({role:"user",id:pending.id,text:pending.question});
      if(pending?.answer&&!items.some(t=>t.id===pending.id && t.role!=="user"))
        items.push({role:"assistant",id:pending.id,source:"android",model:pending.model,text:pending.answer});
      const signature=JSON.stringify(items);
      if(signature!==chatSignature){
        chatSignature=signature;
        const previousScroll=chat.scrollTop;
        const atEnd=chat.scrollHeight-chat.scrollTop-chat.clientHeight<24;
        const turnKey=t=>t.id ? t.role+"/"+t.id : "";
        const remaining=new Set(items.map(turnKey));
        const bounds=chat.getBoundingClientRect();
        const visible=!atEnd && Array.from(chat.children).find(el=>{
          if(!el.dataset.turn || !remaining.has(el.dataset.turn))return false;
          const rect=el.getBoundingClientRect();
          return rect.bottom>bounds.top+chat.clientTop && rect.top<bounds.bottom;
        });
        const offset=visible ? visible.getBoundingClientRect().top-bounds.top : 0;
        let retained=null;
        chat.replaceChildren(...items.map(t=>{
          const message=node("article",null,t.role==="user"?"qwen-user":"qwen-assistant");
          message.dataset.turn=turnKey(t);
          if(visible && message.dataset.turn===visible.dataset.turn)retained=message;
          message.append(node("strong",t.role==="user"?"Tú":
            (t.model || (t.source==="android"
            ?"IA local · Android"
            :"Equipo IA · HP"))),node("p",t.text));
          return message;
        }));
        if(!items.length)chat.append(node("p","Pregúntame por la última operación o por una decisión que quieras entender."));
        if(atEnd)chat.scrollTop=chat.scrollHeight;
        else if(retained)chat.scrollTop+=retained.getBoundingClientRect().top-chat.getBoundingClientRect().top-offset;
        else chat.scrollTop=previousScroll;
      }
      button.disabled=Boolean(serverBusy || pending);
      chat.setAttribute("aria-busy",String(button.disabled));
    }
    function onLocal(event){
      const d=event.detail||{};
      if(d.id)return;
      deviceState=d.status;
      deviceChoice.hidden=deviceState!=="ready";
      if(deviceChoice.hidden)deviceChoice.querySelector("input").checked=false;
      install.hidden=deviceState!=="missing" && deviceState!=="error";
      feedback.textContent=d.text || (deviceState==="ready"?"Qwen está listo en esta tablet.":"");
    }
    localWidgetListener?.abort();
    localWidgetListener=new AbortController();
    localWidgetListener.signal.addEventListener("abort",()=>seen?.disconnect());
    const peerStatus=node("p",androidPeer?.status()||"");
    peerStatus.hidden=!peerStatus.textContent;
    install.after(peerStatus);
    window.addEventListener("qunbit-peer-state",e=>{
      peerStatus.textContent=e.detail;peerStatus.hidden=!e.detail;
    },{signal:localWidgetListener.signal});
    window.addEventListener("qunbit-local-ready",()=>{
      local=window.QunbitLocalQwen;
      if(local)try{local.status();}catch(e){feedback.textContent=err(e);}
    },{signal:localWidgetListener.signal});
    window.addEventListener("qunbit-local-qwen",onLocal,{signal:localWidgetListener.signal});
    window.addEventListener("qunbit-turn-update",e=>{
      if(!panel.isConnected)return;
      feedback.textContent=e.detail;
      drawChat();
      if(!deviceTurn)void read();
    },{signal:localWidgetListener.signal});
    install.onclick=()=>{try{local.install();}catch(e){feedback.textContent=err(e);}};
    if(local)try{local.status();}catch(e){feedback.textContent=err(e);}
    let timer, reading=false, shownRevision;
    function revision(){
      return Number.isInteger(state?.qwen_decision_revision)
        ? [state.qwen_decision_revision,state.qwen_chat_revision ?? 0].join("/") : null;
    }
    panel.updateDecision = () => {
      void readActivity();
      ackVisible();
      const current=revision();
      if(deviceTurn?.epoch===requestEpoch && deviceTurn.answer && !deviceTurn.saving){
        window.dispatchEvent(new CustomEvent("qunbit-local-qwen",{detail:{id:deviceTurn.id,status:"answer",text:deviceTurn.answer}}));
      }
      if(current!==null && current!==shownRevision && !reading && !document.hidden)void read();
    };
    async function read() {
      if(reading)return;
      reading=true;
      const requestedRevision=revision();
      clearTimeout(timer);
      try {
        const d=await api("qwen");
        note.textContent=d.native
          ? "Campaña paper USD/USDT actual · "+(d.last?new Date(d.last*1000).toLocaleString():"sin lectura terminada")+
            " · "+(d.native.counts.buy||0)+" compras · "+(d.native.counts.sell||0)+" ventas"
          : (d.last ? "Última auditoría del HP "+new Date(d.last*1000).toLocaleString()+" · " : "")+
            (d.audit.incidents_reviewed||0)+" incidencias revisadas · "+d.rules.filter(r=>r.status==="active").length+" reglas activas";
        panel.querySelector(".qwen-decisions").replaceChildren(...d.decisions.map(item=>{
          const card=node("article",null,"qwen-decision");
          card.append(node("strong",item.action),node("p",item.basis),node("p",item.impact));
          return card;
        }));
        const decisions=panel.querySelector(".qwen-decisions");
        decisions.prepend(node("h3","Propuestas que está evaluando"));
        const latest=document.createElement("div");
        latest.append(node("h3","Revisiones de la cartera simulada"));
        if(!d.recent.length) latest.append(node("p","Todavía no me ha llegado ninguna compra ni venta para revisar."));
        for(const r of d.recent){
          const label=r.side==="buy"?"compra":"venta";
          const sources=[...new Set((r.physical || []).map(x=>x.provider).filter(Boolean))];
          latest.append(node("p",new Date(r.at*1000).toLocaleTimeString()+" · "+r.market+" · "+
            (r.action==="wait"?"La propuesta de "+label+" quedó en espera.":r.action==="pass"?"La propuesta de "+label+" pasó a los siguientes controles.":"La revisión está pendiente.")+" "+
            (sources.length?"Tenía resultados de "+sources.join(", ")+".":"Solo tenía los datos del bot. En ese momento no había un resultado cuántico reciente.")));
          const review=r.model_review;
          if(review?.state){
            if(review.title)latest.append(node("strong",review.title));
            latest.append(node("small",review.detail || "El modelo y la etapa de esta revisión no están identificados."));
          }
          const proof=participation(r.proposal_routing);
          if(proof)latest.append(proof);
        }
        decisions.prepend(latest);
        const reading=d.audit.public_research;
        if(reading?.lessons?.length){
          const section=node("details");
          section.append(node("summary","Qué estoy leyendo para buscar ideas"));
          section.append(node("p","Leo a "+reading.author+" para elegir qué merece una prueba con la cartera simulada."));
          for(const lesson of [...reading.lessons,...(reading.principles||[])]){
            const entry=node("p"), link=node("a",lesson.author ? lesson.author+" · "+lesson.title : lesson.title);
            if(new URL(lesson.url).protocol==="https:"){link.href=lesson.url;link.target="_blank";link.rel="noopener noreferrer";}
            entry.append(link);section.append(entry);
          }
          decisions.append(section);
        }
        const states={testing:"en evaluación",active:"activa",rejected:"rechazada",retired:"retirada",late:"tardío",failed:"fallido",timely:"a tiempo",expired:"caducado"};
        panel.querySelector("pre").textContent=[
          d.audit.model,"Reglas",...d.rules.map(r=>r.scope+" · "+r.choice+" · "+(states[r.status]||r.status)),
          "Trabajos",...d.jobs.map(j=>j.provider+" · "+(states[j.outcome]||j.outcome)+" · "+j.total),
          "Últimas propuestas",...d.proposals.map(p=>new Date(p.created*1000).toLocaleString()+" · "+p.provider+" · "+p.choice),
          "Comparaciones prospectivas",...(d.audit.prospective?.length?d.audit.prospective.map(r=>r.join(" · ")):["Pendientes de resultados"]),
          ...(d.audit.coverage_gaps||[]).map(r=>"Fuente pendiente · "+r[0])].join("\n");
        historyWarning.hidden=!(d.unavailable_turns>0);
        if(!historyWarning.hidden) historyWarning.textContent="Este equipo no ha podido leer parte del historial cifrado ("+
          d.unavailable_turns+"). Los mensajes originales se conservan. Puedes seguir escribiendo.";
        turns=d.chat;
        decisionContext=d.native
          ? JSON.stringify({scope:"campaña paper USD/USDT actual",counts:d.native.counts,
                latest_trade:d.native.latest_trade,latest:d.native.latest,positions:d.native.positions})
          : (d.recent||[]).slice(0,3).map(r=>[r.market,r.side,r.action,new Date(r.at*1000).toISOString()].join(" ")).join("\n");
        serverBusy=d.busy;
        drawChat();
        if(!deviceTurn && (!local || d.busy))feedback.textContent=d.busy?"El equipo del HP está preparando tu respuesta.":"";
        shownRevision=requestedRevision;
        if (panel.isConnected) timer=setTimeout(checkWidget,d.busy?3000:15000);
      } catch(e) { note.textContent=err(e); drawChat(); if(panel.isConnected) timer=setTimeout(checkWidget,30000); }
      finally { reading=false; }
    }
    function checkWidget(){
      if(!panel.isConnected)return;
      if(document.hidden)timer=setTimeout(checkWidget,15000);
      else void read();
    }
    form.onsubmit=async e=>{
      e.preventDefault(); if (!input.value.trim()) return;
      const bytes=crypto.getRandomValues(new Uint8Array(16));
      bytes[6]=(bytes[6]&15)|64;
      bytes[8]=(bytes[8]&63)|128;
      const hex=Array.from(bytes,b=>b.toString(16).padStart(2,"0")).join("");
      const id=[hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join("-");
      const question=input.value.trim();
      button.disabled=true;
      try {
        const portfolioQuestion=Boolean(state?.native_portfolio) &&
          /operaci|compr|vend|venta|cartera|saldo|patrimonio|posici|trading|motor|hora|cu.nt|ltim/i.test(question);
        if(local && deviceState==="ready" && deviceChoice.querySelector("input").checked && !portfolioQuestion){
          deviceTurn={id,question,epoch:requestEpoch};
          local.ask(JSON.stringify({id,question,context:decisionContext}));
          feedback.textContent="Qwen está preparando tu respuesta en la tablet.";
          drawChat();
        }else{
          await api("qwen",{question,id});
          feedback.textContent="Pregunta enviada al HP.";
          await read();
        }
        input.value="";
      }catch(error){if(deviceTurn?.id===id)deviceTurn=null;feedback.textContent=err(error);drawChat();}
    };
    const publish=node("button","Publicar versión validada");
    const releaseNote=node("p");
    publish.onclick=async()=>{publish.disabled=true;try{const result=await api("qwen",{action:"publish_validated"});releaseNote.textContent=result.message;}
      catch(e){releaseNote.textContent=err(e);}finally{publish.disabled=false;}};
    activity.append(publish,releaseNote);
    const historyPanel=node("details");
    const kind=node("select");
    const label=node("label","Mostrar ");
    label.append(kind);
    for(const [value,title] of Object.entries({decisions:"Compras y ventas revisadas",jobs:"Todos los trabajos cuánticos",incidents:"Trabajos con incidencias",errors:"Errores de revisión",proposals:"Propuestas sobre envíos",reviews:"Revisiones periódicas",rules:"Reglas y su estado actual",changes:"Cambios de reglas",publications:"Peticiones de publicación"})){
      const opt=node("option",title);opt.value=value;kind.append(opt);
    }
    const records=node("ol"), counter=node("p"),prev=node("button","Anterior"),next=node("button","Siguiente");
    counter.setAttribute("aria-live","polite");
    let offset=0,snapshot=null,sequence=0;
    async function readHistory(){
      const seq=++sequence;
      prev.disabled=next.disabled=true;
      counter.textContent="Consultando el historial…";
      try{
        const data=await api("qwen",{action:"history",kind:kind.value,offset,snapshot});
        if(seq!==sequence)return;
        snapshot=data.snapshot;
        records.replaceChildren(...data.items.map(item=>{
          const li=node("li");li.append(...eventContent(item));return li;
        }));
        counter.textContent=data.total ? (offset+1)+"–"+(offset+data.items.length)+" de "+data.total : "Todavía no hay registros de este tipo.";
        prev.disabled=!offset;next.disabled=data.next_offset===null;
        prev.onclick=()=>{offset=Math.max(0,offset-15);readHistory();};
        next.onclick=()=>{offset=data.next_offset;readHistory();};
      }catch(error){if(seq===sequence){records.replaceChildren();counter.textContent=err(error);}}
    }
    const restartHistory=()=>{offset=0;snapshot=null;readHistory();};
    kind.onchange=restartHistory;
    historyPanel.ontoggle=()=>{if(historyPanel.open)restartHistory();};
    historyPanel.append(node("summary","Historial completo del equipo"),label,counter,records,prev,next);
    activity.append(historyPanel);
    const monitor=document.createElement("details");
    monitor.innerHTML=`<summary>Intervenciones de Codex</summary><p></p><pre style="white-space:pre-wrap"></pre>
      <button data-action="run">Ejecutar revisión</button> <button data-action="pause">Suspender</button> <button data-action="resume">Reanudar</button>
      <form><label>Intervalo <select><option>30</option><option>60</option><option>120</option></select> min</label>
      <label>Máximo de sesiones por semana <input type="number" min="0" max="336" required></label> <button>Guardar</button></form>`;
    activity.append(monitor);
    const info=monitor.querySelector("p");
    let due=0, clock, refreshAt=0, scheduleNote="Consultando el horario del HP…";
    async function reload() {
      const d=await api("codex-cycle");
      const schedule=d.scheduler||{};
      refreshAt=Date.now()+(schedule.state==="Running"?15000:60000);
      const paused=!d.config.enabled || schedule.state==="Disabled";
      due=paused ? 0 : schedule.next||0;
      scheduleNote=paused ? "Revisiones suspendidas" : "El HP aún no ha confirmado la próxima revisión";
      monitor.querySelector("select").value=d.config.minutes;
      monitor.querySelector("input").value=d.config.weekly_calls;
      monitor.querySelector("pre").textContent=["Sesiones esta semana: "+(d.weekly_calls||0)+" · Tokens registrados: "+(d.measured_tokens||0),
        ...d.history.map(r=>new Date(r.started*1000).toLocaleString()+" · "+({
          COLLECTING:"Recogiendo datos", ANALYZING:"Revisando los resultados", DEVELOPING:"Preparando un cambio",
          TESTING:"Probando el cambio", DEPLOYING:"Publicando la actualización", REPORTING:"Guardando el informe",
          IDLE_SCHEDULED:"Revisión terminada", QUOTA_LIMITED:"Presupuesto agotado", ERROR_RECOVERABLE:"Hubo un fallo",
          USER_PAUSED:"Revisiones suspendidas"
        }[r.state]||r.state)+"\n"+(r.error||r.summary))].join("\n");
    }
    function tick() {
      clearTimeout(clock);
      if(!monitor.open || !panel.isConnected)return;
      const seconds=Math.max(0,Math.ceil(due-Date.now()/1000));
      info.textContent=due?"Próxima revisión: "+new Date(due*1000).toLocaleTimeString()+" · "+Math.floor(seconds/60)+" min "+seconds%60+" s":scheduleNote;
      if (Date.now()>=refreshAt || (due && seconds===0)) {
        clock=setTimeout(async()=>{try{await reload();}catch(e){due=0;refreshAt=Date.now()+60000;scheduleNote=err(e);}tick();},1000);
      } else clock=setTimeout(tick,1000);
    }
    monitor.ontoggle=async()=>{if(monitor.open){try{await reload();tick();}catch(e){info.textContent=err(e);}}};
    async function change(body){try{await api("codex-cycle",body);await reload();tick();}catch(e){info.textContent=err(e);}}
    monitor.querySelectorAll("[data-action]").forEach(b=>b.onclick=()=>change({action:b.dataset.action}));
    monitor.querySelector("form").onsubmit=e=>{e.preventDefault();void change({action:"settings",minutes:Number(monitor.querySelector("select").value),weekly_calls:Number(monitor.querySelector("input").value)});};
    void read();
    return panel;
  }
  function connectionStatus(message) {
    connectionIssue = message;
    $("#connect-panel").hidden = !message;
    $("#connect-status").textContent = message;
    authMode();
  }
  let bankReturn=null;
  if(location.pathname==="/index.html" && location.search){const q=new URLSearchParams(location.search);
    if(q.has("state")&&(q.has("code")||q.has("error"))){bankReturn={state:q.get("state"),code:q.get("code")};history.replaceState(null,"","/#finanzas");}}
  function readVerification() {
    if (!location.hash.startsWith("#verificar=")) {
      if (location.hash !== "#confirmar-correo") verificationToken = null;
      return;
    }
    const token = location.hash.slice("#verificar=".length);
    verificationToken = /^[A-Za-z0-9_-]{20,256}$/.test(token) ? token : null;
    history.replaceState(
      null,
      "",
      verificationToken ? "#confirmar-correo" : "#acceso",
    );
    if (!verificationToken)
      $("#access-msg").textContent = "El enlace de verificación no es válido.";
  }
  readVerification();
  const err = (e) => e.message || "La solicitud no se ha completado.";
  async function api(endpoint, value) {
    const init = {
      method: value === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
      signal: AbortSignal.timeout(12000),
    };
    if (value !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(value);
    }
    const res = await fetch("/api/" + endpoint, init);
    let data = {};
    try {
      data = await res.json();
    } catch {
      throw new Error("Respuesta de servidor no válida.");
    }
    if (!res.ok) {
      const e = new Error(
        typeof data.error === "string"
          ? data.error
          : "Error del servidor (" + res.status + ").",
      );
      e.status = res.status;
      throw e;
    }
    return data;
  }
  const exportsInProgress = new Set();
  function exportControl(kind) {
    const box = document.createElement("p");
    const link = document.createElement("a");
    link.textContent = kind === "operations" ? "Exportar operaciones en JSON" : "Exportar autoaprendizaje en JSON";
    link.href = "/guardar-json?kind=" + kind;
    box.append(link);
    if (navigator.userAgent.includes("QunbitExport/1")) return box;
    link.onclick = async event => {
      event.preventDefault();
      if (exportsInProgress.has(kind)) return;
      exportsInProgress.add(kind);
      try {
        const start = await api("export/json", {kind});
        if (!Number.isSafeInteger(start.size) || start.size <= 0) throw new Error("Tamaño de archivo inválido.");
        const parts = [];
        let offset = 0;
        while (offset < start.size) {
          const part = await api("export/json", {id:start.id, offset});
          const bytes = Uint8Array.from(atob(part.data), c => c.charCodeAt(0));
          if (!bytes.length || part.next !== offset + bytes.length || part.next > start.size)
            throw new Error("Descarga incompleta. Vuelve a intentarlo.");
          parts.push(bytes);
          offset = part.next;
        }
        const url = URL.createObjectURL(new Blob(parts, {type:"application/json"}));
        const save = document.createElement("a");
        save.href = url;
        save.download = start.filename;
        document.body.append(save);
        save.click();
        save.remove();
        setTimeout(() => URL.revokeObjectURL(url), 60000);
      } catch (error) {
        window.alert(err(error));
      } finally {
        exportsInProgress.delete(kind);
      }
    };
    return box;
  }
  // The role is decided by the server, not by the selected screen.
  // Never send ordinary registration to the owner's single-account API.
  function memberDestination(current, page, sessionRejected = false) {
    if (current.owner_exists !== true || current.service_pending || current.engine_connected === false) return null;
    if (page.hash === "#alta-correo") return "/mi-cuenta.html#crear-cuenta";
    const local = ["127.0.0.1", "localhost", "[::1]"].includes(page.hostname);
    if (sessionRejected && !local && !page.hash && !page.search) return "/mi-cuenta.html";
    return null;
  }
  function ownerBootstrap(current) {
    return current.owner_exists !== true && current.registration_available === true;
  }
  function authMode() {
    const memberPage = memberDestination(config, location);
    if (memberPage) { location.replace(memberPage); return; }
    const googleGrant = location.hash === "#registro";
    const confirmedMail =
      location.hash === "#confirmar-correo" && Boolean(verificationToken);
    const identityReady = googleGrant || confirmedMail;
    const register = identityReady || (location.hash === "#alta-correo" && ownerBootstrap(config));
    $("#auth-title").textContent = register
      ? "Crear cuenta de propietario"
      : "Acceso del administrador";
    $("#auth-desc").textContent = googleGrant
      ? "Configura una contraseña de Qunbit para el correo verificado por Google."
      : confirmedMail
        ? "Elige la contraseña con la que accederás a Qunbit."
        : register
          ? "Crea tu cuenta con el correo del propietario y una contraseña de Qunbit."
          : "Acceso reservado al propietario. Para registrarte como usuario normal, entra en Mi cuenta.";
    $("#member-entry").hidden = identityReady;
    $("#create-account").href = ownerBootstrap(config) ? "#alta-correo" : "/mi-cuenta.html#crear-cuenta";
    $("#create-account").textContent = ownerBootstrap(config) ? "Crear propietario" : "Crear cuenta individual";
    $("#email-field").hidden = identityReady;
    $("#email").required = !identityReady;
    $("#email").disabled = identityReady;
    $("#alias-field").hidden = !googleGrant;
    $("#password").autocomplete = register
      ? "new-password"
      : "current-password";
    $("#password").minLength = register ? 12 : 1;
    $("#signup").hidden = register;
    for (const [id, selected] of [
      ["#back-login", !register],
      ["#create-account", register],
    ]) {
      if (selected) $(id).setAttribute("aria-current", "page");
      else $(id).removeAttribute("aria-current");
    }
    showBiometricControls();
    $("#auth-submit").textContent = register
      ? "Crear cuenta"
      : "Entrar en Qunbit";
    $("#auth-submit").disabled = Boolean(
      !configLoaded || config.service_pending || connectionIssue || accountBusy ||
        (googleGrant && !config.google_available) ||
        (register && !identityReady && !config.registration_available),
    );
    if (config.service_pending)
      $("#access-msg").textContent =
        "Servicio pendiente de publicación. El acceso estará disponible cuando esté activo el servidor de Qunbit.";
    const google = $("#google");
    google.hidden = !config.google_available;
    google.setAttribute("aria-disabled", String(!config.google_available));
    $("#create-account").hidden = false;
    if (
      register &&
      !config.service_pending &&
      !identityReady &&
      !config.registration_available
    ) {
      $("#access-msg").textContent = config.owner_exists
        ? "El propietario ya existe. Crea tu cuenta individual mediante el acceso de usuarios."
        : "El alta por correo estará disponible cuando se configure el servicio de registro.";
    }
  }
  $("#google").onclick = (e) => {
    if (!config.google_available) {
      e.preventDefault();
      $("#access-msg").textContent =
        config.registration_reason ||
        "El servidor todavía no tiene configurado el registro con Google.";
    }
  };
  $("#remember-login").onchange = () => {
    $("#google").href =
      "/auth/google/start?remember=" +
      ($("#remember-login").checked ? "1" : "0");
  };
  function clearScreen() {
    androidPeer?.reset();
    PersonalFinance.clear();
    UI.setDisplayReference(null);
    requestEpoch++;
    learningData = null; learningAt = 0; learningBusy = false;
    who = null;
    state = null;
    stats = null;
    agents = [];
    watch = [];
    auxiliarySync = [];
    lastOk = null;
    latestNews = null;
    newsChecked = 0;
    newsEpoch = -1;
    fundIntent = null;
    online = false;
    previousRoute = "";
    filter = "";
    disposeCharts();
    $("#view").replaceChildren();
    $("#who").textContent = "";
    $("#sync").textContent = "";
    $("#terminal").hidden = true;
    $("#access").hidden = false;
    $("#message").textContent = "";
    $("#password").value = "";
    $("#remember-login").checked = false;
    $("#google").href = "/auth/google/start?remember=0";
    authMode();
    checkBiometrics();
    start(false);
  }
  const privateAndroid = location.protocol === "https:" && !location.port &&
    location.hostname.endsWith(".ts.net") && /Android|QunbitUpdates\/1/i.test(navigator.userAgent);
  let loadedEngine = null;
  function editingPanel() {
    if (pending || accountBusy || fundIntent || exportsInProgress.size ||
        document.readyState !== "complete" || document.querySelector("dialog[open]")) return true;
    return [...document.querySelectorAll("#terminal input,#terminal textarea,#terminal select,#terminal [contenteditable=true]")]
      .some(field => {
        if (field.disabled || field.type === "hidden") return false;
        if (field.isContentEditable || field.matches(":focus")) return true;
        if (field.matches("select")) {
          const selected = [...field.options].findIndex(option => option.defaultSelected);
          return field.selectedIndex !== Math.max(selected, 0);
        }
        if (field.matches("[type=checkbox],[type=radio]")) return field.checked !== field.defaultChecked;
        return field.value !== field.defaultValue;
      });
  }
  function showHpRelease(current) {
    const notice=document.getElementById("hp-release-notice");
    if (!notice) return;
    if (privateAndroid) {
      const version = current.ai_engine_version;
      if (current.origin !== location.origin || current.mode !== "paper" || current.engine_connected !== true ||
          typeof version !== "string" || !/^\d{4}\.\d{1,2}\.\d{1,2}\.\d{1,5}$/.test(version)) {
        notice.hidden = true;
        return;
      }
      if (loadedEngine === null) loadedEngine = version;
      notice.hidden = false;
      if (notice.dataset.engine === version) return;
      notice.dataset.engine = version;
      // The signed APK has its own update channel and separate installation receipts.
      notice.textContent = "Servidor paper del ZBook · " + version;
      if (loadedEngine !== version) {
        notice.textContent += " · Servidor actualizado. ";
        const refresh = document.createElement("button");
        refresh.type = "button";
        refresh.className = "text-btn";
        refresh.textContent = "Actualizar panel";
        const status = document.createElement("span");
        refresh.onclick = () => {
          if (!who || document.hidden || notice.hidden) return;
          if (editingPanel()) {
            status.textContent = " Termina la tarea o guarda los cambios antes de actualizar.";
            return;
          }
          location.reload();
        };
        notice.append(refresh, status);
      }
      return;
    }
    if (location.hostname!=="127.0.0.1" || !current.ai_engine_version) return;
    const release=current.verified_android_release;
    const message="Motor IA del HP · "+current.ai_engine_version+
      (release ? " · APK publicada · "+release.versionName : "");
    if(notice.textContent!==message)notice.textContent=message;
    notice.hidden=false;
  }
  if(location.hostname==="127.0.0.1" || privateAndroid){
    let checkingRelease=false;
    const updateRelease=async()=>{
      if(document.hidden || !who || checkingRelease)return;
      const epoch=requestEpoch;
      checkingRelease=true;
      try{
        const latest=await api("config");
        if(who && epoch===requestEpoch)showHpRelease(latest);
      }catch{/* The next visible check retries. */}
      finally{checkingRelease=false;}
    };
    setInterval(updateRelease,60000);
    document.addEventListener("visibilitychange",updateRelease);
  }
  async function start(checkSession = true) {
    if (checking || accountBusy || who) return;
    checking = true;
    $("#connect-retry").disabled = true;
    const epoch = requestEpoch;
    try {
      const current = await api("config");
      if (epoch !== requestEpoch || who || accountBusy) return;
      config = current;
      configLoaded = true;
      const memberPage = memberDestination(config, location);
      if (memberPage) { location.replace(memberPage); return; }
      showHpRelease(current);
      connectionStatus(config.engine_connected === false && !config.service_pending ? engineUnavailable : "");
      if (connectionIssue || config.service_pending || !checkSession) return;
      try {
        const user = await api("me");
        if (epoch === requestEpoch && !who && !accountBusy) await enter(user);
      } catch (e) {
        if (epoch === requestEpoch && !who && !accountBusy) {
          if (e.status === 401 || e.status === 403) {
            const memberPage = memberDestination(config, location, true);
            if (memberPage) location.replace(memberPage);
          } else {
            connectionStatus("El portal responde, pero la sesión aún no se ha podido comprobar. Se volverá a intentar.");
          }
        }
      }
    } catch {
      if (epoch === requestEpoch && !who) connectionStatus(portalUnavailable);
    } finally {
      checking = false;
      $("#connect-retry").disabled = false;
    }
  }
  let bioState = "unavailable";
  function showBiometricControls() {
    $("#bio-unlock").hidden = Boolean(who) || bioState !== "enabled" || $("#back-login").getAttribute("aria-current") !== "page";
    $("#bio-enroll-field").hidden = Boolean(who) || bioState !== "available" || $("#back-login").getAttribute("aria-current") !== "page";
    if ($("#bio-enroll-field").hidden) $("#bio-enroll").checked = false;
  }
  function checkBiometrics() {
    const current = window.QunbitBiometric?.status();
    if (["enabled","available","unavailable"].includes(current)) bioState = current;
    showBiometricControls();
  }
  window.addEventListener("qunbit-biometric-ready", checkBiometrics);
  window.addEventListener("qunbit-biometric", ({detail}) => {
    if (!detail) return;
    if (["enabled","available","unavailable"].includes(detail.status)) bioState = detail.status;
    if (detail.message) $(who ? "#message" : "#access-msg").textContent = detail.message;
    showBiometricControls();
    if (detail.status === "unlocked" && !who) start(true);
  });
  $("#bio-unlock").onclick = () => window.QunbitBiometric?.unlock();
  function enrollAfterPassword() {
    return new Promise(resolve => {
      function finish(message) {
        clearTimeout(timer);
        window.removeEventListener("qunbit-biometric", receive);
        resolve(message);
      }
      function receive({detail}) {
        if (detail && ["enabled","cancelled","error","expired","unavailable"].includes(detail.status)) {
          finish(detail.status === "enabled" ? "" : "Has entrado con tu contraseña. La biometría no se ha activado.");
        }
      }
      const timer=setTimeout(()=>finish("La confirmación biométrica ha caducado. Has entrado con tu contraseña."),90000);
      window.addEventListener("qunbit-biometric",receive);
      window.QunbitBiometric.enable();
    });
  }
  checkBiometrics();
  $("#connect-retry").onclick = start;
  async function enter(user) {
    if (!user?.email && !user?.username) return;
    ++requestEpoch;
    who = user.email || user.username;
    $("#who").textContent = user.username
      ? "@" + user.username.replace(/^@/, "")
      : who;
    $("#access-msg").textContent = "";
    $("#access").hidden = true;
    $("#terminal").hidden = false;
    checkBiometrics();
    if (!routes.has(location.hash.slice(1)))
      history.replaceState(null, "", "#inicio");
    const bankEpoch=requestEpoch;
    let bankMessage="";
    if(bankReturn){const reply=bankReturn;bankReturn=null;
      try{if(!reply.code)throw Error("Autorización cancelada en el banco.");await api("personal-finance",{action:"bank_finish",...reply});bankMessage="Cuenta enlazada. Ya puedes consultar el saldo en Finanzas."; }
      catch(e){bankMessage=e.message;}
    }
    render();
    await refresh();
    if(bankMessage && bankEpoch===requestEpoch)$("#message").textContent=bankMessage;
  }
  $("#account-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (accountBusy || !configLoaded || config.service_pending || connectionIssue) return;
    if (location.hash === "#alta-correo" && !ownerBootstrap(config)) {
      location.replace("/mi-cuenta.html#crear-cuenta");
      return;
    }
    accountBusy = true;
    $("#auth-submit").disabled = true;
    const googleGrant = location.hash === "#registro";
    const confirmedMail =
      location.hash === "#confirmar-correo" && Boolean(verificationToken);
    const reg =
      googleGrant || confirmedMail || location.hash === "#alta-correo";
    try {
      const data = {
        password: $("#password").value,
        remember: $("#remember-login").checked,
      };
      if (googleGrant) {
        const alias = $("#alias").value.trim().replace(/^@/, "");
        if (alias) data.username = alias;
      }
      if (confirmedMail) data.verification_token = verificationToken;
      else if (!googleGrant) data.email = $("#email").value.trim();
      const result = await api(reg ? "register" : "login", data);
      verificationToken = null;
      $("#password").value = "";
      if (reg) {
        history.replaceState(null, "", "#acceso");
        authMode();
      }
      if (result.verification_required) {
        $("#access-msg").textContent =
          result.message ||
          "Revisa tu correo y verifica la cuenta antes de iniciar sesión.";
        return;
      }
      let user;
      try {
        user = await api("me");
      } catch (e) {
        if (reg && e.status === 401) {
          $("#access-msg").textContent =
            "Cuenta creada. Inicia sesión con tu correo y contraseña de Qunbit.";
          return;
        }
        throw e;
      }
      let biometricMessage="";
      if (!reg && $("#bio-enroll").checked && bioState === "available" && window.QunbitBiometric) {
        $("#access-msg").textContent="Confirma tu identidad en el diálogo de Android.";
        biometricMessage=await enrollAfterPassword();
      }
      await enter(user);
      if (biometricMessage) $("#message").textContent=biometricMessage;
    } catch (e) {
      if (!e.status || e.status >= 500) {
        $("#access-msg").textContent = "La respuesta al formulario se interrumpió. Comprueba el estado antes de volver a enviarlo.";
        connectionStatus("Se comprobará si el portal y la sesión están disponibles.");
      } else $("#access-msg").textContent = err(e);
    } finally {
      accountBusy = false;
      authMode();
    }
  });
  $("#logout").onclick = async () => {
    try {
      await api("logout", {});
      window.QunbitBiometric?.forget();
      history.replaceState(null, "", "#acceso");
      clearScreen();
    } catch (e) {
      $("#message").textContent = "No se ha podido cerrar la sesión. " + err(e);
    }
  };
  function disposeCharts() {
    document.querySelector(".markets-desk")?.release?.();
    document.querySelectorAll("figure.chart").forEach((f) => f.release?.());
  }
  function wallet() {
    const out = node("div");
    const balances = section("Saldos disponibles");
    balances.append(assets(state));
    out.append(balances);
    const split = node("div", null, "split");
    const add = section("Capital de simulación");
    add.append(
      node(
        "p",
        "Añade unidades virtuales para la operativa automática.",
        "muted",
      ),
    );
    const form = node("form");
    form.id = "fund-form";
    const a = assetSelect(
      ["USD", "EUR", "BTC", "ETH"],
      "fund-asset",
      form,
    );
    const q = node("input");
    q.id = "fund-quantity";
    q.inputMode = "decimal";
    q.required = true;
    q.maxLength = 32;
    q.placeholder = "0,00";
    const ql = node("label", "Unidades virtuales");
    ql.htmlFor = q.id;
    const submit = node("button", "Añadir saldo virtual", "action");
    submit.disabled = !online || pending;
    const fStatus = node("p", null, "source");
    fStatus.setAttribute("role", "status");
    if (fundIntent) {
      a.value = fundIntent.asset;
      q.value = fundIntent.quantity;
      submit.textContent = "Reintentar el mismo abono";
      a.disabled = q.disabled = true;
    }
    form.append(ql, q, submit, fStatus);
    form.onsubmit = async (e) => {
      e.preventDefault();
      if (pending) return;
      const qty = q.value.trim().replace(",", ".");
      if (!/^\d+(?:\.\d+)?$/.test(qty) || Number(qty) <= 0) {
        fStatus.textContent = "Introduce una cantidad positiva.";
        return;
      }
      if (!fundIntent)
        fundIntent = {
          asset: a.value,
          quantity: qty,
          request_id: crypto.randomUUID(),
        };
      pending = true;
      submit.disabled = true;
      try {
        await api("paper-fund", fundIntent);
        fundIntent = null;
        $("#message").textContent = "Abono virtual registrado.";
      } catch (e) {
        if (e.status && e.status < 500) fundIntent = null;
        $("#message").textContent = err(e);
      } finally {
        pending = false;
        await refresh(true);
      }
    };
    add.append(form);
    const cold = section("Direcciones en frío");
    cold.append(
      node(
        "p",
        "Seguimiento de direcciones públicas de BTC y ETH. Las claves de firma permanecen fuera del bot.",
        "muted",
      ),
    );
    if (watch.length) {
      const items = node("ul", null, "watch-list");
      watch.forEach((r) => {
        const item = node("li", r.asset + " · " + r.address);
        item.append(
          node(
            "p",
            r.observation
              ? r.observation.quantity +
                  " " +
                  r.asset +
                  " · " +
                  timestamp(r.observation.observed_utc) +
                  " · " +
                  r.observation.source
              : "Saldo sin verificar",
            "source",
          ),
        );
        const refreshWatch = node(
          "button",
          "Consultar nodo propio",
          "text-btn",
        );
        refreshWatch.type = "button";
        refreshWatch.disabled = pending || !online;
        refreshWatch.onclick = async () => {
          if (pending) return;
          pending = true;
          refreshWatch.disabled = true;
          try {
            await api("watch/refresh", { asset: r.asset, address: r.address });
            $("#message").textContent = "Lectura del nodo actualizada.";
          } catch (e) {
            $("#message").textContent = err(e);
          } finally {
            pending = false;
            await refresh(true);
          }
        };
        item.append(refreshWatch);
        items.append(item);
      });
      cold.append(items);
    }
    const wf = node("form");
    wf.id = "watch-form";
    const asset = assetSelect(["BTC", "ETH"], "watch-asset", wf);
    const wl = node("label", "Dirección pública");
    wl.htmlFor = "watch-address";
    const addr = node("input");
    addr.id = "watch-address";
    addr.autocomplete = "off";
    addr.spellcheck = false;
    addr.required = true;
    addr.maxLength = 120;
    const save = node("button", "Guardar dirección pública", "action");
    save.disabled = !online || pending;
    wf.append(wl, addr, save);
    wf.onsubmit = async (e) => {
      e.preventDefault();
      if (pending) return;
      pending = true;
      save.disabled = true;
      try {
        await api("watch", { asset: asset.value, address: addr.value.trim() });
        $("#message").textContent = "Dirección guardada.";
      } catch (e) {
        $("#message").textContent = err(e);
      } finally {
        pending = false;
        await refresh(true);
      }
    };
    cold.append(wf);
    split.append(add, cold);
    out.append(split);
    return out;
  }
  function assetSelect(values, id, form) {
    const label = node("label", "Activo");
    label.htmlFor = id;
    const select = node("select");
    select.id = id;
    values.forEach((item) => {
      const option = node("option", item);
      option.value = item;
      select.append(option);
    });
    form.append(label, select);
    return select;
  }
  async function control(action) {
    if (pending || !online) return;
    pending = true;
    render(true);
    try {
      await api("control", { action });
      $("#message").textContent =
        action === "halt" ? "Nuevas órdenes en pausa." : "Motor reanudado.";
    } catch (e) {
      $("#message").textContent = err(e);
    } finally {
      pending = false;
      await refresh(true);
    }
  }
  let cataloguePromise;
  let learningData = null, learningAt = 0, learningBusy = false;
  function learningPanel() {
    const out = section("Autoaprendizaje");
    if (!learningBusy && Date.now() - learningAt > 15000) {
      learningBusy = true;
      const epoch = requestEpoch;
      Promise.all([api("learning/evidence"), api("quantum/orchestration").catch(() => null)])
        .then(([evidence, quantum]) => { if (epoch === requestEpoch) learningData = {evidence, quantum}; })
        .catch(() => { if (epoch === requestEpoch) learningData = {error:true}; })
        .finally(() => {
          if (epoch !== requestEpoch) return;
          learningBusy = false;
          learningAt = Date.now();
          if (location.hash === "#aprendizaje") render(true);
        });
    }
    const group = (title, items) => {
      const card = section(title);
      for (const text of items.length ? items : ["Sin registros en este corte."]) card.append(node("p", text));
      out.append(card);
    };
    if (!learningData || learningData.error) {
      out.append(empty(learningData ? "No se pudo leer el registro. Se volverá a consultar." : "Consultando el registro del HP…"));
      return out;
    }
    const {evidence:e, quantum:q} = learningData;
    const study = e.specialist_trial;
    const studyTitle = "Aportación económica de los especialistas";
    if (study?.protocol === "specialist-postseal-book-v1") {
      const chf = value => UI.equivalent(value);
      const lines = [
        "Compras simuladas evaluadas a 15 minutos con un libro posterior al voto.",
        "Oportunidades registradas · " + study.opportunities + " · con especialista · " + study.specialist +
          " · decisiones distintas · " + study.changed_decisions,
        "Pares valorados · " + study.priced + " · pendientes · " + study.pending +
          " · sin entrada a tiempo · " + study.missing_entry + " · sin salida a tiempo · " + study.missing_exit +
          " · descartados por precio o recibo · " + (study.invalid_price + study.invalid_receipt),
      ];
      if (study.priced) {
        lines.push("Control con reglas · " + chf(study.baseline_chf) + " · con especialistas · " + chf(study.committee_chf));
        lines.push("Diferencia tras costes de negociación · " + chf(study.incremental_chf));
        lines.push("Diferencia tras incorporar el coste de cómputo · " + chf(study.after_compute_incremental_chf));
      } else {
        lines.push("El resultado económico queda pendiente del primer par con precios válidos de entrada y salida.");
      }
      group(studyTitle, lines);
    } else {
      group(studyTitle, ["La medición de compras con precios posteriores al voto está pendiente de lectura."]);
    }
    out.append(UI.optimizerPanel(e.optimizer, q, state.native_portfolio));
    if (q?.federation) {
      const fed=q.federation, card=section("Destinos de cómputo cuántico");
      const economy=fed.stats?.economic, host=fed.stats?.host;
      const archived=Object.entries(fed.archived||{}).map(([k,n])=>k+" "+n).join(" · ");
      card.append(node("p",fed.routes.length+" rutas · "+(fed.market_questions||0)+" circuitos de mercado registrados · "+
        (fed.priced_research_inputs||0)+" observaciones físicas independientes de mercado."));
      if (archived) card.append(node("p","Estados históricos de propuestas conservados · "+archived));
      if (host) card.append(node("p","HP · "+(host.free_ram_mib??"sin lectura")+" MiB libres · "+
        host.max_research_workers+" trabajador de ampliación · "+host.loaded_models.length+" modelos residentes."));
      for (const [key,label] of [["study_health","Aprendizaje físico"],["ibm_cycle_health","Observador IBM"],["dispatch_health","Planificador QPU"]]) {
        const h=fed.stats?.[key];
        if (!h || !Number.isFinite(h.at)) {
          card.append(node("p",label+" · sin lectura verificable"));
          continue;
        }
        const age=Math.max(0,Math.round(Date.now()/1000-h.at));
        card.append(node("p",label+" · "+(h.state==="ok"?(age>240?"última lectura antigua":"ciclo operativo"):"error: "+(h.error||"no identificado"))+" · "+age+" s"+(h.outcome?" · "+h.outcome:"")));
      }
      if (economy) card.append(node("p","Comparación prospectiva · "+economy.plans+" decisiones selladas · "+
        economy.covered+" con medición reciente · "+economy.priced+" pares con precios válidos · diferencia "+
        (economy.matched_incremental_chf==null?"pendiente":UI.equivalent(economy.matched_incremental_chf))));
      for(const late of fed.late||[])card.append(node("p","Recibo tardío de "+late.physical+" · "+late.market+
        " · "+Math.round(late.received-late.expires)+" s después del plazo · incorporado al historial."));
      for (const r of fed.routes) {
        const detail=node("details"), label=node("summary",r.name+" · "+
          (r.latest?.state==="completed"||r.latest?.state==="late"?"recibo disponible":r.local?.ok?"preparación comprobada":"pendiente"));
        detail.append(label,node("p",[r.provider,r.gateway,r.machine].filter(Boolean).join(" · ")),
          node("p","Cuota · "+r.pool+" ("+r.unit+"). Derechos de uso · "+r.rights),
          node("p","Acceso · "+r.access+". Activación · "+r.activation));
        if(r.local)detail.append(node("p","Prueba local · "+(r.local.ok?r.local.format:r.local.reason)));
        if(r.latest)detail.append(node("p","Trabajo · "+(r.latest.remote_id||"pendiente de conciliación")+
          " · "+r.latest.state+" · "+r.latest.physical_id+" · "+(r.latest.shots??"sin dato")+" disparos válidos"+
          (r.latest.cost_chf==null?"":" · "+UI.equivalent(r.latest.cost_chf))));
        if(r.established)detail.append(node("p","Trabajador instalado · "+r.established.physical_id+" · "+
          r.established.remote_id+" · "+r.established.state+" · "+(r.established.shots??"sin dato")+" disparos."));
        if(r.blocker && !r.latest)detail.append(node("p",r.blocker));
        const button=node("button",r.enabled?"Pausar nuevos envíos":"Permitir envíos en sombra");button.type="button";
        button.onclick=async()=>{button.disabled=true;try{await api("qwen",{action:"research_route",route:r.slug,enabled:!r.enabled});
          r.enabled=!r.enabled;button.textContent=r.enabled?"Pausar nuevos envíos":"Permitir envíos en sombra";}
          catch(error){detail.append(node("p",err(error)));}finally{button.disabled=false;}};
        if(!r.existing)detail.append(button);
        else detail.append(node("p","Esta vía conserva los controles del trabajador instalado."));
        card.append(detail);
      }
      out.append(card);
    }

    const when = n => new Date(n*1000).toLocaleString("es-ES");
    const pct = n => Number.isFinite(n) ? (100*n).toLocaleString("es-ES",{maximumFractionDigits:3})+" %" : "pendiente";
    const count = v => v == null ? "Sin datos" : v;
    const rows = (items, f) => items == null ? ["Registro no disponible en esta versión del diario."] : items.map(f);
    const total = (list,pred) => list == null ? null : list.filter(pred).reduce((n,r)=>n+r.samples,0);
    group("Modelos en producción",rows(e.routes,r=>r.symbol+" · "+(r.route||"En observación")+" · "+(r.active ? "vigente" : "sin vigencia confirmada")));
    group("Última promoción",rows(e.promotion,r=>r.symbol+" · "+r.route+" · "+when(r.effective)));
    const dates = [...(e.training||[]),...(e.calibration||[])].map(r=>r.latest).filter(Number.isFinite);
    group("Entrenamiento registrado",[
      dates.length ? "Última actualización completada el "+when(Math.max(...dates)) : "Pendiente de una actualización verificable.",
      "Muestras del modelo propio y mixto · propias "+count(total(e.training,r=>r.source==="qunbit_paper"))+" · externas "+count(total(e.training,r=>r.source!=="qunbit_paper")),
      "Predicciones pendientes de etiqueta · "+count(e.pending?.[0]?.n),
      ...rows(e.calibration,r=>r.method+" · "+r.samples+" etiquetas de calibración")
    ]);
    group("Fuentes y verificación",[
      ...rows(e.training,r=>r.source+" · "+r.samples+" muestras utilizadas"),
      ...rows(e.verification,r=>({retrospective_declaration:"Declaraciones retrospectivas",insufficient_evidence:"Publicaciones con evidencia insuficiente"}[r.classification]||r.classification)+" · "+r.samples),
      ...rows(e.quarantine,r=>r.source+" · en cuarentena · "+r.reason),
      ...rows(e.source_health,r=>r.error ? "Incidencia del lector público · "+r.error : "Última lectura pública · "+(r.last_success ? when(r.last_success) : "pendiente"))
    ]);
    const signalStages = {pending:"Pendiente de apertura",observed:"Apertura observada; pendiente de cierre",
      ineligible:"Fuera del plazo de admisión",inconclusive:"Sin observaciones suficientes",
      trained:"Utilizada en entrenamiento",rejected:"Rechazada",duplicate:"Duplicada",
      quarantined:"En cuarentena",withdrawn:"Publicación retirada"};
    const signalReasons = {edited:"Publicación editada",withdrawn:"Publicación retirada",
      economic_group:"Mismo evento económico","missing dated observation":"Falta una observación fechada"};
    group("Diarios de señales prospectivas",[
      ...rows(e.public_journals,r=>r.source+" · "+(r.status==="blocked"?"Bloqueado · "+r.detail:"Leído · "+r.detail+" publicaciones")+" · "+when(r.fetched)),
      ...rows(e.public_edits,r=>r.source+" · "+r.revisions+" revisiones detectadas · "+when(r.latest))
    ]);
    group("Seguimiento de señales públicas",[
      ...rows(e.public_stages,r=>(signalStages[r.stage]||r.stage)+" · "+r.samples),
      ...rows(e.public_signals,r=>r.market+" · "+(r.side==="buy"?"Compra":"Venta")+" · "+r.source+" #"+r.id+" · "+
        (signalStages[r.stage]||r.stage)+(r.reason?" · "+(signalReasons[r.reason]||r.reason):""))
    ]);
    group("Rechazos y deterioro",[...rows(e.rejects,r=>r.source+" · "+r.samples+" · "+r.reason),
      ...rows(e.deterioration,r=>r.symbol+" · retirada del modelo · "+when(r.effective))]);
    group("Comparación prospectiva",rows(e.comparisons,r=>{
      const arms=Object.entries(r.measures?.metrics||{}).map(([m,v])=>
        ({reference:"Referencia",own:"Modelo propio",mixed:"Modelo mixto"}[m]||m)+" · neto "+pct(v.net_return)+" · riesgo por intervalo "+pct(v.risk_per_period)+" · costes acumulados "+pct(Object.values(v.cost_fractions_sum||{}).reduce((s,c)=>s+c,0)));
      const tests = Object.entries(r.measures?.comparisons||{}).flatMap(([model, peers])=>
        Object.entries(peers).map(([peer,p])=>model+" frente a "+peer+" · p="+Number(p).toLocaleString("es-ES",{maximumSignificantDigits:3})));
      return [r.symbol,when(r.evaluated),count(r.measures?.windows)+" ventanas",...arms,...tests].join(" · ");
    }));
    const native=state.native_portfolio;
    if(native?.kind==="native_portfolio_v1"){
      group("Cartera paper de referencia",["Variación al bid desde la apertura "+format(native.pnl_since_cutover_usd,UI.dollars),
        "Resultado neto en efectivo USD "+(native.campaign?.settled_pnl_usd!=null?format(native.campaign.settled_pnl_usd,UI.dollars):"pendiente de liquidación"),
        "Comisiones por divisa "+UI.nativeFees(native)]);
    }else{
      group("Cartera paper",["Resultado neto "+format(stats.pnl_chf,francs)+" · comisiones "+format(stats.fees_chf,francs)]);
    }
    out.append(UI.quantumEvidencePanel(q));
    const storage = {readable:"lectura confirmada",unavailable:"no disponible",missing:"pendiente de creación"};
    group("Persistencia",["Diario de modelos · "+storage[e.ledger_status],"Diario de fuentes públicas · "+storage[e.discovery_status],
      e.recovery ? "Restauración comprobada de "+count(e.recovery.database_count)+" bases · "+when(e.recovery.verified)+
        " · SHA-256 "+e.recovery.archive_sha256 : "Restauración de este servidor pendiente de verificación."]);
    return out;
  }

  const agentSkillRequests = new Map();
  let agentSkillEpoch;
  function loadAgentSkills(role, force = false) {
    const epoch = requestEpoch;
    if (epoch !== agentSkillEpoch) {
      agentSkillRequests.clear();
      roleSkillChecks.clear();
      agentSkillEpoch = epoch;
    }
    if (!who || !online) return Promise.reject(new Error("HP sin conexión"));
    const key = role == null ? "all" : String(role);
    const cached = agentSkillRequests.get(key);
    if (cached?.pending || (!force && cached?.expires > Date.now())) return cached.promise;
    const request = {pending: true, expires: 0};
    const payload = role == null ? {action: "installed_skills"} : {action: "role_skills", role: Number(role)};
    request.promise = api("qwen", payload).then(data => {
      if (epoch !== requestEpoch || !Array.isArray(data.skills)) throw new Error("Registro sin lectura");
      request.expires = Date.now() + (data.state === "ready" || data.state === "cached" ? 60000 : 10000);
      return data;
    }).finally(() => { request.pending = false; });
    agentSkillRequests.set(key, request);
    return request.promise;
  }
  const roleSkillChecks = new Map();
  function roleSkillCheck(role, skill, start = false) {
    const epoch = requestEpoch;
    if (!who || !online) return Promise.reject(new Error("HP sin conexión"));
    const key = String(role) + "/" + skill;
    let entry = roleSkillChecks.get(key);
    if (!entry || entry.epoch !== epoch) {
      entry = {epoch, expires: 0, pending: null, data: null};
      roleSkillChecks.set(key, entry);
    }
    if (entry.pending) return entry.pending;
    if (!start && entry.expires > Date.now()) return Promise.resolve(entry.data);
    const action = start ? "run_role_skill" : "role_skill_receipt";
    entry.pending = api("qwen", {action, role: Number(role), skill}).then(data => {
      if (requestEpoch !== epoch || (data.receipt &&
          (data.receipt.role !== Number(role) || data.receipt.skill !== skill)))
        throw new Error("El recibo no corresponde a esta consulta.");
      entry.data = data;
      entry.expires = Date.now() + (data.state === "running" ? 1800 : 20000);
      return data;
    }).finally(() => { entry.pending = null; });
    return entry.pending;
  }
  function loadCapabilities() {
    if (!cataloguePromise) {
      cataloguePromise = api("hybrid/capabilities").catch(error => {
        cataloguePromise = null;
        throw error;
      });
    }
    return cataloguePromise;
  }
  async function loadNews() {
    const epoch = requestEpoch;
    if (newsEpoch === epoch || Date.now() - newsChecked < 60000) return;
    newsEpoch = epoch;
    try {
      const feed = await api("news");
      if (epoch === requestEpoch) latestNews = feed;
    } catch (e) {
      if (epoch === requestEpoch)
        latestNews = { status: "unavailable", items: [], error: err(e) };
    } finally {
      if (epoch === requestEpoch) {
        newsChecked = Date.now();
        newsEpoch = -1;
        if (location.hash === "#noticias") render(true);
      }
    }
  }
  function render(force = false) {
    if (!who) return;
    const route = location.hash === "#inversion" ? "resumen" : routes.has(location.hash.slice(1))
      ? location.hash.slice(1)
      : "inicio";
    const changed = route !== previousRoute;
    links.forEach((a) =>
      a.hash === "#" + route
        ? a.setAttribute("aria-current", "page")
        : a.removeAttribute("aria-current"),
    );
    $("#title").textContent = routes.get(route);
    $("#sync").dataset.online = String(online && Boolean(lastOk));
    $("#sync").textContent = lastOk
      ? (online ? "Sincronizado · " : "Sin conexión · última lectura ") +
        timestamp(lastOk) + (online && auxiliarySync.length ? " · Pendiente: " + auxiliarySync.join(", ") : "")
      : "Conectando…";
    const personal = Object.hasOwn(PersonalFinance.titles, route);
    $(".fi-investment").hidden = personal;
    document.querySelector('.fi-primary a[href="#inversion"]').dataset.sectionCurrent = String(!personal);
    $("#main").dataset.domain = personal ? "personal" : "paper";
    $(".heading .eyebrow").textContent = personal ? "Finanzas personales" : "Inversión paper";
    if (personal) {
      if (changed) disposeCharts();
      PersonalFinance.mount($("#view"), route, api,{qwen:qwenWidget,compute:computeShareWidget,analysis:algorithmSummary});
      previousRoute = route;
      return;
    }
    if (!state || !stats) return;
    if (route === "mercados" && !changed && $("#view .markets-desk")) {
      $("#view .markets-desk").refresh();
      return;
    }
    if (route === "noticias") {
      loadNews();
      if (!force && !changed) return;
    }
    const active = document.activeElement;
    const hasFocus =
      $("#view").contains(active) &&
      active.matches("input,select,summary,canvas,button");
    const activeId = hasFocus ? active.id : "";
    const detail = active?.closest?.("details");
    const selection =
      activeId === "agent-search"
        ? [active.selectionStart, active.selectionEnd]
        : null;
    if (
      !force &&
      !changed &&
      hasFocus &&
      online &&
      (route === "cartera" || active.matches("canvas"))
    )
      return;
    const disclosures = new Set(
      changed
        ? []
        : [
            ...document.querySelectorAll(
              "#view [data-verdict-disclosure][open]",
            ),
          ].map((el) => el.dataset.verdictDisclosure),
    );
    const opened = new Set(
      [...document.querySelectorAll(".agent-row[open],.order-row[open]")].map(
        (el) => el.dataset.id,
      ),
    );
    let productPanel = null;
    if (route === "resumen") {
      productPanel =
        $("#view .product-ranking") ||
        marketDesk(
          api,
          () => state,
          () => refresh(true),
          true,
        );
      if (productPanel.isConnected) {
        productPanel.refresh();
        productPanel.remove();
      }
    }
    disposeCharts();
    const ctx = {
      committeePanel: route === "agentes" ? document.getElementById("committee-opportunities") : null,
      getCommitteeState: () => state,
      loadCommittees: () => api("committee/opportunities"),
      capabilityPanel: route === "agentes" ? document.getElementById("hybrid-capabilities") : null,
      loadCapabilities,
      loadAgentSkills,
      roleSkillCheck,
      openedSkills: new Set(changed ? [] : [...document.querySelectorAll("#view [data-agent-skills][open]")].map(el => el.dataset.agentSkills)),
      productPanel,
      state,
      stats,
      agents,
      filter,
      control,
      opened,
      online,
      busy: pending,
      onFilter: (v) => (filter = v),
    };
    const content =
      route === "resumen"
        ? overview(ctx)
        : route === "mercados"
          ? marketDesk(
              api,
              () => state,
              () => refresh(true),
            )
          : route === "aprendizaje" ? learningPanel()
          : route === "estadisticas"
            ? statistics(ctx)
            : route === "cartera"
              ? wallet()
              : route === "resultados"
                ? lifetime(stats)
                : route === "actividad"
                  ? trades(state.orders, opened)
                  : route === "noticias"
                    ? newsView(latestNews)
                    : agentsView(ctx);
    if (route === "actividad" || route === "aprendizaje") {
      const control = exportControl(route === "actividad" ? "operations" : "learning");
      content.insertBefore(control, content.firstElementChild?.nextSibling || null);
    }
    const readingChat=!changed && route==="resumen" ? document.querySelector("#priority-panels .qwen-chat") : null;
    const chatTop=readingChat?.scrollTop;
    const pageTop=window.scrollY;
    const chatFocus=readingChat?.closest("#qwen-widget")?.contains(active) ? active : null;
    if (route === "resumen") {
      let priority=document.getElementById("priority-panels");
      if (!priority) {
        priority=node("div",null,"priority-panels");
        priority.id="priority-panels";
        priority.append(qwenWidget(),computeShareWidget(),algorithmSummary());
      }
      const capital = content.querySelector(".capital-sheet");
      priority.querySelector(".capital-sheet")?.remove();
      priority.prepend(capital);
      content.prepend(priority);
    }
    $("#view").replaceChildren(content);
    if(readingChat?.isConnected){
      readingChat.scrollTop=chatTop;
      chatFocus?.focus({preventScroll:true});
      if(window.scrollY!==pageTop)window.scrollTo(0,pageTop);
    }
    for (const el of content.querySelectorAll("[data-verdict-disclosure]")) {
      if (disclosures.has(el.dataset.verdictDisclosure)) el.open = true;
    }
    if (changed) window.scrollTo(0, 0);
    if (!changed && hasFocus) {
      const restored = activeId
        ? document.getElementById(activeId)
        : detail &&
          $("#view").querySelector(
            'details[data-id="' + CSS.escape(detail.dataset.id) + '"] summary',
          );
      restored?.focus({ preventScroll: true });
      if (restored && selection) restored.setSelectionRange(...selection);
    }
    previousRoute = route;
  }
  async function refresh(force = false) {
    if (!who) return;
    if (loading) await loading;
    if (!who) return;
    const epoch = requestEpoch;
    loading = (async () => {
      try {
        const readings = await Promise.allSettled([
          api("state"),
          api("stats"),
          api("agents"),
          api("watch"),
        ]);
        if (epoch !== requestEpoch) return;
        // An authorization failure from any endpoint is never hidden as a
        // partial synchronization, even when the owner state was received.
        const denied = readings.find(r => r.status === "rejected" && [401,403].includes(r.reason?.status));
        if (denied) throw denied.reason;
        for (const r of readings.slice(0,2)) if(r.status !== "fulfilled") throw r.reason;
        const [s,t] = readings.slice(0,2).map(r=>r.value);
        const a = readings[2].status === "fulfilled" && Array.isArray(readings[2].value) ? readings[2].value : null;
        const w = readings[3].status === "fulfilled" && Array.isArray(readings[3].value) ? readings[3].value : null;
        if (
          !Array.isArray(s.balances) ||
          !Array.isArray(s.orders) ||
          !Array.isArray(t.equity)
        )
          throw new Error("Formato de datos incompatible.");
        const wasOffline = !online;
        state = s;
        UI.setDisplayReference(s);
        stats = t;
        auxiliarySync = [];
        if (a !== null) agents = a; else auxiliarySync.push("agentes");
        if (w !== null) watch = w; else auxiliarySync.push("mercados");
        online = true;
        lastOk = new Date().toISOString();
        if (wasOffline) $("#message").textContent = "";
      } catch (e) {
        if (epoch !== requestEpoch) return;
        if (e.status === 401 || e.status === 403) {
          clearScreen();
          $("#access-msg").textContent = e.status === 401
            ? "La sesión ha caducado. Vuelve a iniciar sesión."
            : "Esta sesión no tiene permiso para ver la cartera del titular.";
          return;
        }
        online = false;
        let detail = portalUnavailable;
        try {
          const current = await api("config");
          detail = current.engine_connected === false ? engineUnavailable : "El portal responde. Aún no se ha podido sincronizar la cartera.";
        } catch { /* The public health read also failed. */ }
        if (epoch !== requestEpoch) return;
        $("#message").textContent = "Datos sin actualizar. " + detail;
      }
      render(force);
      updateLiveResult($("#view [data-live-paper-result]"));
      if(online){$("#view #qwen-widget")?.updateDecision();void androidPeer?.tick();}
    })();
    try {
      await loading;
    } finally {
      loading = null;
    }
  }
  let timer;
  async function loop() {
    if (who && document.visibilityState === "visible" && !pending && !loading)
      await refresh();
    else if (
      !who &&
      !accountBusy &&
      document.visibilityState === "visible" &&
      connectionIssue
    )
      await start();
    timer = setTimeout(loop, 4000);
  }
  addEventListener("hashchange", () => {
    readVerification();
    if (who) render(true);
    else {
      $("#access-msg").textContent = "";
      authMode();
    }
  });
  addEventListener("online", () => {
    if (who) refresh(true);
    else if (connectionIssue) start();
  });
  addEventListener("offline", () => {
    online = false;
    if (who) {
      $("#message").textContent = "Sin conexión. Mostrando la última lectura.";
      render(true);
    }
  });
  start();
  timer = setTimeout(loop, 4000);
})();
