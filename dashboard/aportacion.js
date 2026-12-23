"use strict";
(() => {
  // Same-origin worker entry. No account state or credentials enter a compute thread.
  function shard(job, lane, width) {
    const v=job.payload.returns_bp;
    const slice=n=>[Math.floor(n*lane/width), Math.floor(n*(lane+1)/width)];
    if (job.kind==="public_history_5m_v1") {
      const [a,b]=slice(v.length-18), scores=[];
      const tail=v.slice(-6);
      for(let i=a;i<b;i++) scores.push(tail.reduce((s,x,j)=>s+(v[i+j]-x)**2,0));
      return scores;
    }
    const rows=job.payload.rows, sets=rows.map(r=>new Set(r.slice(1)));
    const [a,b]=slice(rows.length);
    let pairs=0;
    for(let i=a;i<b;i++) for(let j=0;j<i;j++){
      let common=0;
      for(const x of sets[i]) if(sets[j].has(x)) common++;
      if(5*common>=3*(sets[i].size+sets[j].size-common)) pairs++;
    }
    return pairs;
  }
  if(typeof document==="undefined" && typeof self!=="undefined"){
    self.onmessage=({data})=>self.postMessage(shard(data.job,data.lane,data.width));
    return;
  }
  let pool=[];
  function stopPool(){
    pool.forEach(w=>w.terminate());
    pool=[];
  }
  async function parallel(job) {
    const v=job.payload?.returns_bp, rows=job.payload?.rows;
    if(typeof Worker==="undefined" || !(
      (job.kind==="public_history_5m_v1" && Array.isArray(v) && v.length>=32 && v.length<=141) ||
      (job.kind==="public_news_overlap_v1" && Array.isArray(rows) && rows.length && rows.length<=48)
    )) return solve(job,true);
    const width=Math.min(4,navigator.hardwareConcurrency||1);
    try {
      while(pool.length<width) pool.push(new Worker("/aportacion.js"));
      const parts=await Promise.all(pool.map((worker,lane)=>new Promise((resolve,reject)=>{
        const timer=setTimeout(reject,4000);
        worker.onmessage=e=>{clearTimeout(timer);resolve(e.data);};
        worker.onerror=()=>{clearTimeout(timer);reject();};
        worker.postMessage({job:{kind:job.kind,payload:job.payload},lane,width});
      })));
      return solve(job,true,parts);
    } catch {
      stopPool();
      return solve(job,true);
    }
  }
  const $ = id => document.getElementById(id);
  const nativeAndroid = navigator.userAgent.includes("QunbitVolunteer/1");
  const nativeIOS = navigator.userAgent.includes("QunbitIOS");
  const slot = "qunbit.public-work.v1";
  let running = false, timer, busy = false;

  function native(action, value = "") {
    return JSON.parse(window.prompt("qunbit-volunteer:" + action, value) || "{}");
  }
  function state() {
    return nativeAndroid ? native("status") : JSON.parse(localStorage.getItem(slot) || "{}");
  }
  function save(data) {
    if (!nativeAndroid) localStorage.setItem(slot, JSON.stringify(data));
  }
  const limitsSlot = "qunbit.public-limits.v1";
  function preferences() {
    return (nativeAndroid ? native("status").limits : JSON.parse(localStorage.getItem(limitsSlot) || "null"))
      || {hourly:4, model:nativeAndroid};
  }
  function credential() {
    return Array.from(crypto.getRandomValues(new Uint8Array(32)), n => n.toString(16).padStart(2, "0")).join("");
  }
  async function api(name, body) {
    const response = await fetch("/api/contributions/" + name, {
      method: body ? "POST" : "GET", credentials: ["enroll","report","totals"].includes(name) ? "same-origin" : "omit",
      cache: "no-store", headers: body ? {"Content-Type":"application/json"} : {},
      body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(14000)
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(Error(data.error || "No se pudo conectar."), {status:response.status});
    return data;
  }
  let statsBusy = false, statsTimer;
  const number = n => Number.isSafeInteger(n) && n >= 0 ? n.toLocaleString("es-ES") : "—";
  function summaryText(row) {
    return number(row.numerical_tasks) + " tareas numéricas · " + number(row.returns) +
      " rendimientos · " + number(row.forecasts) + " pronósticos · " + number(row.research_tasks || 0) + " estudios.";
  }
  async function refreshStats() {
    if (statsBusy || nativeIOS || !$("my-compute")) return;
    statsBusy = true;
    try {
      const current = state();
      let info;
      if (current.mode === "on" && current.credential) {
        if (nativeAndroid) {
          info = native("stats");
          if (!info?.global_total || Date.now()/1000 - info.as_of > 120) {
            $("my-compute").textContent = "Tu aportación: esperando una lectura reciente de este dispositivo.";
            info = await api("totals");
          }
        } else info = await api("stats", {credential:current.credential});
      } else {
        info = await api("totals");
      }
      const after = state();
      if (after.mode !== current.mode || after.credential !== current.credential) return;
      $("global-compute").textContent = "Red global · " + summaryText(info.global_total);
      $("compute-share").textContent = "";
      if (info.mine && current.mode === "on") {
        $("my-compute").textContent = "Tú · " + summaryText(info.mine);
        const total = info.global_total.tasks;
        if (total > 0) $("compute-share").textContent =
          (100 * info.mine.tasks / total).toLocaleString("es-ES",{maximumFractionDigits:2})+
          " % de las tareas públicas recibidas en 24 h.";
      } else if (current.mode !== "on") $("my-compute").textContent =
        "Activa la aportación si te apetece. No es un requisito para usar Qunbit.";
    } catch (error) {
      $("global-compute").textContent = "Contadores temporalmente no disponibles.";
      $("my-compute").textContent = "No se ha podido confirmar tu aportación.";
      $("compute-share").textContent = "";
    } finally { statsBusy = false; }
  }
  function show(message) {
    const s = state();
    $("enable").hidden = Boolean(s.credential);
    $("enable").disabled = busy;
    $("disable").disabled = busy;
    $("disable").hidden = !s.credential;
    $("disable").textContent = s.mode === "revoke" ? "Confirmar la baja" : "Dejar de compartir";
    $("status").textContent = message || (s.mode === "on" ? "Aportación activada · trabajando cuando el dispositivo esté disponible." :
      s.mode === "revoke" ? "Cómputo detenido. Falta confirmar el borrado en el servidor." :
      s.credential ? "Alta pendiente. Puedes cancelar el registro." : "Aportación desactivada.");
  }
  function solve(job, dedicated, parts) {
    const v = job.payload?.returns_bp;
    const valid = Array.isArray(v) && v.every(n => Number.isInteger(n) && Math.abs(n)<=10000);
    if (job.kind === "public_return_summary_v1" && valid && v.length && v.length<=32)
      return {count:v.length, minimum_bp:Math.min(...v), maximum_bp:Math.max(...v),
        sum_bp:v.reduce((a,b)=>a+b,0), positive:v.filter(n=>n>0).length};
    if (!dedicated) return;
    if (job.kind === "public_history_5m_v1" && valid && v.length>=32 && v.length<=141) {
      const starts=[];
      const scores=parts ? parts.flat() : Array.from({length:v.length-18}, (_,i) =>
        v.slice(-6).reduce((s,x,j)=>s+(v[i+j]-x)**2,0));
      while (starts.length<5) {
        let best=-1;
        for (let i=0; i<scores.length; i++)
          if (starts.every(j=>Math.abs(i-j)>=13) && (best<0 || scores[i]<scores[best])) best=i;
        if (best<0) break;
        starts.push(best);
      }
      const moments=[6,12,24].map(n=>v.slice(-n).reduce(([a,b],x)=>[a+x,b+x*x],[0,0]));
      return {starts,moments};
    }
    const rows=job.payload?.rows;
    if (job.kind==="public_news_overlap_v1" && Array.isArray(rows) && rows.length && rows.length<=48 &&
        rows.every(r=>Array.isArray(r) && r.length>=2 && r.length<=25 && r[0]<32 &&
          r.every(x=>Number.isInteger(x) && x>=0 && x<=1152))) {
      const sets=rows.map(r=>new Set(r.slice(1)));
      let similar_pairs=parts ? parts.reduce((a,b)=>a+b,0) : 0;
      if(!parts) sets.forEach((a,i)=>sets.slice(0,i).forEach(b=>{
        const common=Array.from(a).filter(n=>b.has(n)).length;
        if (5*common>=3*(a.size+b.size-common)) similar_pairs++;
      }));
      const topics=Array.from({length:5},(_,i)=>rows.filter(r=>r[0]&(1<<i)).length);
      return {articles:rows.length,similar_pairs,topics};
    }
  }
  function scheduleWork() {
    clearInterval(timer);
    timer=setInterval(work, preferences().dedicated ? 3000 : 30000);
  }
  async function work() {
    if (nativeAndroid || busy) return;
    const s = state();
    if (s.mode === "revoke") { await disable(); return; }
    if (s.mode !== "on" || running) return;
    running = true;
    try {
      const pref = preferences(), dedicated = pref.dedicated === true;
      if (pref.hourly === 0) return;
      const limits = {hourly:pref.hourly, model:false};
      const {job} = await api("claim", {credential:s.credential,limits,...(dedicated?{research_v1:true}:{})});
      if (!job || state().mode !== "on" || state().credential !== s.credential) return;
      if (preferences().hourly === 0 || (dedicated && !preferences().dedicated)) return;
      const result = dedicated ? await parallel(job) : solve(job,false);
      if(state().mode!=="on" || state().credential!==s.credential || preferences().hourly===0 || (dedicated && !preferences().dedicated)) return;
      if (!result) return;
      await api("complete", {credential:s.credential, id:job.id, token:job.token, result});
      if (state().mode === "on") {
        const kind = result.starts ? "Histórico y medias" : result.topics ? "Noticias" : "Rendimientos";
        show(kind + (dedicated && pool.length && (result.starts || result.topics) ? " · "+pool.length+" hilos" : "") + " · tarea verificada a las " + new Date().toLocaleTimeString("es-ES"));
        if (!dedicated) refreshStats();
      }
    } catch (error) {
      if (state().mode === "on") show(error.message);
    } finally { running = false; }
  }
  async function enable() {
    if (busy) return;
    if (!nativeAndroid && (Boolean($("dedicated").checked)!==Boolean(preferences().dedicated)
        || Number($("hourly").value)!==preferences().hourly)) {
      if (!$("save-limits").onclick()) return;
    }
    busy = true; $("enable").disabled = true;
    try {
      const n = navigator.hardwareConcurrency || 0;
      const s = nativeAndroid ? native("prepare") : {credential:credential(), family:"web",
        cores:n === 0 ? "unknown" : n <= 2 ? "1-2" : n <= 4 ? "3-4" : n <= 8 ? "5-8" : "9+"};
      if (!s.credential) throw Error("El dispositivo no ha podido preparar el alta.");
      save({...s, mode:"pending"});
      const registration={credential:s.credential,consent:true,family:s.family,cores:s.cores};
      if(nativeAndroid && s.capacity?.protocol===1){
        try{await api("enroll",{...registration,capacity:s.capacity});}
        catch(error){if(error?.status!==400)throw error;await api("enroll",registration);}
      }else await api("enroll",registration);
      if (nativeAndroid && !native("start", s.credential).ok) throw Error("Android no ha podido programar la tarea. Puedes detener el registro.");
      save({...s, mode:"on"}); show(); refreshStats();
    } catch(error) {
      if (!nativeAndroid && (error.status===401 || error.status===403)) {
        localStorage.removeItem(slot);
        show("Entra en Mi cuenta y vuelve a activar la aportación.");
      } else show(error.message);
    }
    finally { busy = false; $("enable").disabled=false; $("disable").disabled=false; }
    if (!nativeAndroid) await work();
  }
  async function disable() {
    stopPool();
    if (busy) return;
    busy = true; $("disable").disabled = true;
    try {
      const s = nativeAndroid ? native("stop") : state();
      if (s.credential) {
        save({...s, mode:"revoke"});
        await api("revoke", {credential:s.credential});
        if (nativeAndroid) native("forget", s.credential);
        else localStorage.removeItem(slot);
      }
      show(); refreshStats();
    } catch(error) { show("Cómputo detenido. Borrado pendiente. " + error.message); }
    finally { busy = false; $("enable").disabled=false; $("disable").disabled=false; }
  }
  let after = "", priorPages = [];
  async function report() {
    $("refresh").disabled=true;
    try {
      const page = await api("report", after ? {after} : undefined);
      const devices = page.devices;
      $("rows").replaceChildren();
      $("summary").textContent = page.total_devices + " dispositivos inscritos · " + page.total_verified_tasks_24h +
        " tareas verificadas";
      const global = page.public_compute?.global_total;
      if (global) {
        const p = document.createElement("p");
        p.textContent = "Red global: " + summaryText(global);
        $("rows").append(p);
      }
      const card=(heading,lines)=>{
        const box=document.createElement("article"), title=document.createElement("h2");
        title.textContent=heading;
        box.append(title);
        for (const text of lines) {
          const p=document.createElement("p");
          p.textContent=text;
          box.append(p);
        }
        $("rows").append(box);
      };
      const date=stamp=>new Date(stamp*1000).toLocaleString("es-ES");
      const station=page.station, research=page.research;
      if (station?.revision) {
        const p=station.paper, g=station.vectors, q=station.qpu;
        const lines=[station.logical_threads+" hilos disponibles · hasta "+station.forecast_workers+
          " pronósticos en paralelo · "+station.inference_threads+" hilos de inferencia local.",
          "Última lectura · "+date(station.at)];
        if (Date.now()/1000-station.at>120 || station.error) lines.push("Lectura retrasada o incompleta. Comprueba el motor.");
        if (g) lines.push(g.model+" · "+g.headlines+" titulares, "+g.pairs+" comparaciones semánticas · "+
          (g.vram_bytes>0?Math.round(g.vram_bytes/1048576)+" MiB en GPU":"sin memoria GPU acreditada")+" · "+date(g.at));
        if (p) {
          lines.push("Cartera simulada · "+(p.halted?"pausada":"activa")+" · ciclo "+p.last_cycle+
            " · "+p.ledger.fills+" ejecuciones conciliadas.");
          const first=p.first_after_update;
          lines.push(first?"Primera compra tras la actualización · "+first.market+" · "+first.cost_usd+
            " USD · "+date(first.at):"Pendiente de la primera compra automática tras la actualización.");
          if (first) {
            lines.push("Cantidad "+first.quantity+" · comisión "+first.fee+" "+first.currency+
              " · "+(first.decision?.verified?"decisión y ejecución conciliadas":"decisión pendiente de validar")+".");
            lines.push("Huella del recibo · "+first.receipt_sha256);
          }
        }
        card("Servidor ZBook",lines);
        const ibm=q?.ibm_market,h=q?.historical;
        if (ibm?.jobs || h?.counts) {
          const summary=[];
          if (ibm?.jobs) {
            summary.push("Estudio de mercado de IBM · "+ibm.jobs+" lotes, "+ibm.shots+
              " disparos y "+ibm.since_epoch+" resultados desde el inicio de la etapa.");
            if (ibm.screen==="research_budget_limit") summary.push("Límite local de investigación · "+
              ibm.budget_seconds+" de "+ibm.cap_seconds+" s comprometidos. El siguiente lote requiere reservar "+ibm.next_reservation_seconds+" s.");
          }
          if (h?.counts) {
            summary.push("Histórico intradía · "+h.counts.intraday_jobs+" trabajos, "+h.counts.accepted_in_time+
              " lecturas válidas a tiempo y "+h.linked_orders.length+" ejecuciones vinculadas.");
            for (const o of h.linked_orders.slice(-4)) summary.push(o.market+" · "+o.backend+" · "+
              (o.changed===false?"misma cantidad sin QPU":o.changed?"cantidad modificada":"sin referencia comparable"));
          }
          for (const [name,v] of Object.entries(q.providers || {})) if (Number.isInteger(v.jobs))
            summary.push(name+" · "+v.jobs+" mediciones, "+v.accepted_in_time+" válidas a tiempo.");
          if (q.learning?.prospective?.mature) {
            const l=q.learning;
            summary.push("Error absoluto medio sobre "+l.prospective.mature+" resultados · clásico "+
              Number(l.prospective.classical_mae).toFixed(6)+" · híbrido "+Number(l.prospective.hybrid_mae).toFixed(6)+".");
          }
          summary.push("Las QPU participan en investigación. La autorización de órdenes permanece en el ZBook. Actualización · "+date(q.at));
          card("Recibos de QPU",summary);
        }
      }
      if (research?.counts) {
        const completed=research.counts.filter(x=>x.state==="completed");
        const sum=source=>completed.filter(x=>x.source===source).reduce((s,x)=>s+x.n,0);
        const lines=["Últimas 24 h · "+sum("local")+" locales, "+sum("volunteer")+" voluntarios, "+
          sum("android")+" de Android del propietario."];
        const market=research.market, news=research.news;
        if (market) lines.push(market.instrument+" · Rendimientos por vela en puntos básicos · "+date(market.end),
          ...market.windows.map(w=>w.minutes+" min · media "+w.mean_bp+" · desviación "+w.std_bp));
        if (news) lines.push(news.articles+" titulares · "+news.similar_pairs+" pares con vocabulario similar · "+date(news.at),
          Object.entries(news.topics).map(([k,v])=>k+" "+v).join(" · "));
        card("Estadísticas y noticias",lines);
      }
      const pool = page.pool;
      if (pool) {
        const box = document.createElement("article"), title = document.createElement("h2");
        title.textContent = "Cómputo compartido de Qunbit";
        box.append(title);
        const line = text => { const p = document.createElement("p"); p.textContent = text; box.append(p); };
        line("Últimas 24 horas · " + pool.numerical_receipts + " cálculos numéricos, " +
          pool.forecast_receipts + " pronósticos recibidos y " + pool.cpu_batches + " análisis conjuntos del HP.");
        if (pool.numerical_by_worker) {
          const n = pool.numerical_by_worker;
          line("Cálculos numéricos terminados · HP " + (n.hp || 0) + ", Android del propietario " +
            (n.owner_android || 0) + ", instalaciones voluntarias " + (n.community || 0) + ".");
        }
        if (pool.volunteer_profiles) {
          const v = pool.volunteer_profiles;
          line("Instalaciones voluntarias con perfil reciente · " + v.recent + " de " + v.registered +
            ". Con modelo disponible: " + v.with_model + (v.largest_input > 0 ?
            ". Mayor entrada admisible por una instalación: " + v.largest_input + " tokens." : "."));
        }
        if (pool.latest_cpu) {
          const c = pool.latest_cpu;
          line("Último análisis del HP · " + c.markets + " mercados, " + c.intervals +
            " intervalos comunes de cinco minutos y " + c.pairs.length + " correlaciones medibles. " +
            new Date(c.end * 1000).toLocaleString("es-ES"));
          if (c.pairs.length) {
            const strongest = c.pairs.reduce((a,b) => Math.abs(a.correlation) >= Math.abs(b.correlation) ? a : b);
            line("Mayor correlación en valor absoluto · " + strongest.a + " / " + strongest.b +
              " · " + strongest.correlation.toLocaleString("es-ES",{maximumFractionDigits:3}));
          }
        }
        if (pool.scored) line("Pronósticos con desenlace · " + pool.scored + ". Aciertos del modelo: " +
          pool.correct + ". De la última dirección: " + pool.persistence_correct + ". De mercado plano: " + pool.flat_correct + ".");
        else line("Pronósticos pendientes de resultados comparables.");
        if (pool.quantum) {
          const q = pool.quantum;
          line("Análisis cuántico de mercado · " + (Number.isInteger(q.completed) ? q.completed +
            " lotes físicos confirmados" : "esperando recibos físicos") + ".");
          const receipt = q.latest;
          if (receipt?.state === "completed" && Array.isArray(receipt.comparisons)) {
            const results = receipt.comparisons;
            const shots = results.reduce((sum, r) => sum + Object.values(r.counts || {}).reduce((a,b) => a+b,0),0);
            const matches = results.filter(r => r.classical_optima?.includes(r.physical_mode)).length;
            line("Último lote · " + receipt.backend + " · " + results.length + " mercados, " +
              shots.toLocaleString("es-ES") + " disparos. El resultado más frecuente coincidió con el óptimo clásico en " +
              matches + " de " + results.length + " mercados.");
          }
        }
        $("rows").append(box);
      }
      const totalReturns = page.total_verified_returns_24h;
      for (const d of devices) {
        const box = document.createElement("article");
        const title = document.createElement("h2"), detail = document.createElement("p");
        title.textContent = d.family + " · " + d.device;
        const last = d.last_verified_hour ? new Date(d.last_verified_hour * 1000).toLocaleString("es-ES",
          {day:"numeric",month:"short",hour:"2-digit"}) + " h" : "sin muestra reciente";
        detail.textContent = "Núcleos: " + d.reported_cores + ". Tareas: " + d.verified_tasks_24h +
          ". Rendimientos verificados: " + d.verified_returns_24h + (totalReturns ? " (" +
          (100 * d.verified_returns_24h / totalReturns).toLocaleString("es-ES", {maximumFractionDigits:1}) +
          " % del cómputo voluntario registrado)." : ".") + " Última hora con trabajo: " + last + ".";
        box.append(title, detail);
        const profile = d.capacity;
        if (profile) {
          const limit = document.createElement("p");
          limit.textContent = profile.input_token_budget > 0
            ? "Modelo " + profile.model_id + " · contexto de " + profile.context_tokens +
              " tokens · presupuesto de entrada de " + profile.input_token_budget + " tokens."
            : "Disponible para cálculos numéricos cuando el dispositivo ofrezca tiempo.";
          box.append(limit);
          const t = profile.telemetry;
          if (t) {
            const m = document.createElement("p");
            const speed = t.sample_elapsed_ms > 0 ? (1000*t.sample_input_tokens/t.sample_elapsed_ms).toFixed(1) : null;
            m.textContent = (Number.isFinite(t.free_ram_mib) ? t.free_ram_mib+" MiB libres · " : "") +
              (t.concurrency || 1)+" trabajo simultáneo" + (speed ? " · "+speed+" tokens de entrada/s en la inferencia completa" : "") +
              (Number.isFinite(profile.last_seen) ? " · perfil recibido "+new Date(profile.last_seen*1000).toLocaleString("es-ES") : "");
            box.append(m);
          }
        }
        $("rows").append(box);
      }
      function paginate(label, action) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "quiet"; button.textContent = label;
        button.onclick = () => { action(); report(); };
        $("rows").append(button);
      }
      if (priorPages.length) paginate("Anterior", () => { after = priorPages.pop(); });
      if (page.next_after) paginate("Siguiente", () => { priorPages.push(after); after = page.next_after; });
    } catch(error) {
      if (error.status===401 || error.status===403) {
        $("rows").replaceChildren();
        $("summary").textContent = error.message;
      } else $("summary").textContent = "Sin actualizar. "+error.message;
    } finally { $("refresh").disabled=false; }
  }
  if (location.hash === "#panel") {
    $("volunteer").hidden = true; $("panel").hidden = false;
    $("refresh").onclick = report; report();
    const refreshPanel=setInterval(()=>{
      if (!document.hidden && !$("refresh").disabled && !$("rows").contains(document.activeElement)) report();
    },30000);
    window.addEventListener("pagehide",()=>clearInterval(refreshPanel));
    return;
  }
  if (nativeIOS) $("limits").hidden=true;
  else {
    const pref=preferences();
    $("hourly").value=String(pref.hourly); $("allow-model").checked=pref.model;
    $("model-choice").hidden=!nativeAndroid;
    const dedicatedBox=$("dedicated");
    if (!nativeAndroid) {
      $("dedicated-controls").hidden=false;
      dedicatedBox.checked=!!pref.dedicated;
      $("hourly").max=dedicatedBox.checked?"1200":"60";
      dedicatedBox.onchange=()=>{
        $("hourly").max=dedicatedBox.checked?"1200":"60";
        $("hourly").value=dedicatedBox.checked?"1200":"4";
        $("compute-options").open=true;
        show("Revisa el límite por hora y guarda el cambio.");
      };
    }
    $("save-limits").onclick=()=>{
      const dedicated=!nativeAndroid && dedicatedBox.checked, cap=dedicated?1200:60;
      const hourly=$("hourly").valueAsNumber;
      if (!Number.isInteger(hourly)||hourly<0||hourly>cap) {show("Elige un límite entre 0 y "+cap+".");return;}
      const next={hourly,model:nativeAndroid && $("allow-model").checked};
      if (dedicated) next.dedicated=true;
      if(!dedicated || !hourly) stopPool();
      if(nativeAndroid && !native("limits",JSON.stringify(next)).ok){show("Actualiza la app para guardar el límite.");return;}
      if(!nativeAndroid)localStorage.setItem(limitsSlot,JSON.stringify(next));
      if (!nativeAndroid) { scheduleWork(); work(); }
      show((dedicated?"Modo dedicado":"Modo normal")+" · "+hourly+" tareas/h como máximo. "+
        (state().mode==="on"?"Aportación activa.":"Pulsa Activar aportación para empezar."));
      return true;
    };
    if (!nativeAndroid) $("apply-dedicated").onclick=$("save-limits").onclick;
  }
  if (nativeIOS) { $("compute-thanks").hidden = true; $("conditions").textContent = "Abre Cómputo en la barra de la app para elegir si quieres aportar."; return; }
  $("conditions").textContent = nativeAndroid
    ? "Deja el móvil cargando y conectado a Wi-Fi. Qunbit aprovecha los momentos disponibles; no necesita que dejes esta pantalla abierta."
    : "Esta página puede colaborar mientras siga abierta y el navegador permita ejecutarla. Al cerrarla, deja de trabajar.";
  $("enable").onclick = enable; $("disable").onclick = disable;
  $("refresh-compute").onclick = refreshStats;
  statsTimer = setInterval(refreshStats, 30000); refreshStats();
  try {
    show();
    if (!nativeAndroid) { scheduleWork(); work(); }
  } catch { $("status").textContent = "El almacenamiento privado no está disponible en esta app. Usa una versión actualizada o un navegador."; }
  window.addEventListener("pagehide", () => {stopPool();clearInterval(timer); clearInterval(statsTimer);});
})();
