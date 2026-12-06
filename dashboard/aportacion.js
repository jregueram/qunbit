"use strict";
(() => {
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
  function credential() {
    return Array.from(crypto.getRandomValues(new Uint8Array(32)), n => n.toString(16).padStart(2, "0")).join("");
  }
  async function api(name, body) {
    const response = await fetch("/api/contributions/" + name, {
      method: body ? "POST" : "GET", credentials: ["enroll","report"].includes(name) ? "same-origin" : "omit",
      cache: "no-store", headers: body ? {"Content-Type":"application/json"} : {},
      body: body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(14000)
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(Error(data.error || "No se pudo conectar."), {status:response.status});
    return data;
  }
  function show(message) {
    const s = state();
    $("enable").hidden = Boolean(s.credential);
    $("disable").hidden = !s.credential;
    $("disable").textContent = s.mode === "revoke" ? "Reintentar borrado" : "Detener y borrar mi registro";
    $("status").textContent = message || (s.mode === "on" ? "Aportación activada." :
      s.mode === "revoke" ? "Cómputo detenido. Falta confirmar el borrado en el servidor." :
      s.credential ? "Alta pendiente. Puedes cancelar el registro." : "Aportación desactivada.");
  }
  async function work() {
    if (nativeAndroid || busy) return;
    const s = state();
    if (s.mode === "revoke") { await disable(); return; }
    if (s.mode !== "on" || running) return;
    running = true;
    try {
      const {job} = await api("claim", {credential:s.credential});
      if (!job || state().mode !== "on" || state().credential !== s.credential) return;
      const v = job.payload?.returns_bp;
      if (job.kind !== "public_return_summary_v1" || !Array.isArray(v) || !v.length || v.length > 32 ||
          !v.every(n => Number.isInteger(n) && Math.abs(n) <= 10000)) return;
      const result = {count:v.length, minimum_bp:Math.min(...v), maximum_bp:Math.max(...v),
        sum_bp:v.reduce((a,b)=>a+b,0), positive:v.filter(n=>n>0).length};
      await api("complete", {credential:s.credential, id:job.id, token:job.token, result});
      if (state().mode === "on") show("Última tarea verificada por el servidor.");
    } catch (error) {
      if (state().mode === "on") show(error.message);
    } finally { running = false; }
  }
  async function enable() {
    if (busy) return;
    busy = true;
    try {
      const n = navigator.hardwareConcurrency || 0;
      const s = nativeAndroid ? native("prepare") : {credential:credential(), family:"web",
        cores:n === 0 ? "unknown" : n <= 2 ? "1-2" : n <= 4 ? "3-4" : n <= 8 ? "5-8" : "9+"};
      if (!s.credential) throw Error("El dispositivo no ha podido preparar el alta.");
      save({...s, mode:"pending"});
      await api("enroll", {credential:s.credential, consent:true, family:s.family, cores:s.cores});
      if (nativeAndroid && !native("start", s.credential).ok) throw Error("Android no ha podido programar la tarea. Puedes detener el registro.");
      save({...s, mode:"on"}); show();
    } catch(error) { show(error.message); }
    finally { busy = false; }
    if (!nativeAndroid) await work();
  }
  async function disable() {
    if (busy) return;
    busy = true;
    try {
      const s = nativeAndroid ? native("stop") : state();
      if (s.credential) {
        save({...s, mode:"revoke"});
        await api("revoke", {credential:s.credential});
        if (nativeAndroid) native("forget", s.credential);
        else localStorage.removeItem(slot);
      }
      show();
    } catch(error) { show("Cómputo detenido. Borrado pendiente. " + error.message); }
    finally { busy = false; }
  }
  let after = "", priorPages = [];
  async function report() {
    $("rows").replaceChildren();
    try {
      const page = await api("report", after ? {after} : undefined);
      const devices = page.devices;
      $("summary").textContent = page.total_devices + " dispositivos inscritos · " + page.total_verified_tasks_24h +
        " tareas verificadas";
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
        box.append(title, detail); $("rows").append(box);
      }
      function paginate(label, action) {
        const button = document.createElement("button");
        button.type = "button"; button.className = "quiet"; button.textContent = label;
        button.onclick = () => { action(); report(); };
        $("rows").append(button);
      }
      if (priorPages.length) paginate("Anterior", () => { after = priorPages.pop(); });
      if (page.next_after) paginate("Siguiente", () => { priorPages.push(after); after = page.next_after; });
    } catch(error) { $("summary").textContent = error.message; }
  }
  if (location.hash === "#panel") {
    $("volunteer").hidden = true; $("panel").hidden = false;
    $("refresh").onclick = report; report(); return;
  }
  if (nativeIOS) { $("conditions").textContent = "Abre Cómputo en la barra de la app para elegir si quieres aportar."; return; }
  $("conditions").textContent = nativeAndroid
    ? "Android programará tareas breves cuando el sistema conceda tiempo, con el dispositivo cargando, batería suficiente y una red sin coste medido."
    : "Esta página puede colaborar mientras siga abierta y el navegador permita ejecutarla. Al cerrarla, deja de trabajar.";
  $("enable").onclick = enable; $("disable").onclick = disable;
  try {
    show();
    if (!nativeAndroid) { timer = setInterval(work, 30000); work(); }
  } catch { $("status").textContent = "El almacenamiento privado no está disponible en esta app. Usa una versión actualizada o un navegador."; }
  window.addEventListener("pagehide", () => clearInterval(timer));
})();
