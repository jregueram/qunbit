/* Only the native iOS worker adapts the existing shared contribution page.
 * All layout, CSS, header, navigation and data are supplied by the same
 * HTTPS portal as Android. No account or investment controls are replaced.
 */
"use strict";
(() => {
  const valid = () => location.protocol === "https:" &&
    location.hostname === "qunbit-relay.onrender.com" &&
    (location.port === "" || location.port === "443") &&
    location.pathname === "/aportacion.html" && !location.search && !location.hash;
  if (!valid()) return;
  const $ = id => document.getElementById(id);
  const channel = window.webkit?.messageHandlers?.qunbitCompute;
  if (!channel) return;
  const call = (action, data = {}) => channel.postMessage({action, ...data});
  const number = n => Number.isSafeInteger(n) && n >= 0 ? n.toLocaleString("es-ES") : "—";
  const summary = row => number(row.numerical_tasks) + " tareas numéricas · " +
    number(row.returns) + " rendimientos · " + number(row.forecasts) + " pronósticos recibidos.";
  let busy = false, mounted = false, state = null, timer;
  function paint(value, override = "") {
    if (!valid()) return;
    state = value;
    const mode = value.mode;
    $("allow-model").disabled = mode !== "on" || value.modelPreparing === true;
    const modelStatus=$("ios-model-state");
    if(modelStatus) modelStatus.textContent=value.modelReady?"Qwen validado · contexto 2.048 tokens":value.modelPreparing?"Preparando modelo local…":value.model?"Modelo pendiente de validar":"Modelo local desactivado";
    $("enable").hidden = mode !== "off";
    $("disable").hidden = !["on","pending","revoke"].includes(mode);
    $("enable").disabled = busy || value.busy;
    $("disable").disabled = busy || value.busy;
    $("disable").textContent = mode === "revoke" ? "Confirmar la baja" : "Dejar de compartir";
    $("status").textContent = override || value.message ||
      (mode === "on" ? "Aportación activada · trabajando cuando el dispositivo esté disponible." :
       mode === "revoke" ? "Cómputo detenido. Falta confirmar el borrado en el servidor." :
       mode === "pending" ? "Alta pendiente. Puedes cancelar el registro." :
       mode === "unavailable" ? "No se pudo consultar el dispositivo." : "Aportación desactivada.");
    const stats = value.stats;
    $("global-compute").textContent = stats?.global_total ? "Red global · " + summary(stats.global_total) :
      "Contadores temporalmente no disponibles.";
    $("my-compute").textContent = mode === "on" ?
      (stats?.mine ? "Tú · " + summary(stats.mine) : "Tu aportación: esperando una lectura reciente de este dispositivo.") :
      "Activa la aportación si te apetece. No es un requisito para usar Qunbit.";
    $("compute-share").textContent = stats?.mine && stats.global_total?.tasks > 0 && mode === "on" ?
      (100 * stats.mine.tasks / stats.global_total.tasks).toLocaleString("es-ES",{maximumFractionDigits:2}) +
      " % de las tareas públicas recibidas en 24 h. ¡Gracias, cerebro de bolsillo!" : "";
    const run = $("ios-run-task");
    if (run) run.disabled = busy || value.busy || value.working || mode !== "on" || value.hourly === 0;
    const device = $("ios-installation");
    if (device) device.textContent = value.device ? "Instalación: " + value.device : "";
  }
  async function perform(action, data = {}, message = "") {
    if (busy || !valid()) return;
    busy = true;
    if (state) paint(state);
    try {
      const result = await call(action, data);
      busy = false;
      paint(result, message);
    } catch {
      busy = false;
      if (state) paint(state, "No se pudo conectar con el cómputo del dispositivo. Reintenta.");
      else $("status").textContent = "No se pudo conectar con el cómputo del dispositivo. Reintenta.";
    }
  }
  async function mount() {
    if (mounted || !valid()) return;
    // The existing portal deliberately hides its controls for the native iOS
    // worker. Reconnect those very same controls after its own script has run.
    const ids = ["enable","disable","status","limits","hourly","allow-model","save-limits",
                 "compute-thanks","my-compute","global-compute","compute-share","conditions","refresh-compute"];
    if (!ids.every(id => $(id))) return;
    mounted = true;
    $("limits").hidden = false;
    $("compute-thanks").hidden = false;
    $("allow-model").checked = false;
    $("allow-model").disabled = true;
    const modelStatus=document.createElement("p");modelStatus.id="ios-model-state";
    $("limits").append(modelStatus);
    $("model-choice").append(document.createTextNode(" · Qwen2.5, 491 MB por Wi-Fi, opcional."));
    $("conditions").textContent = "Deja el móvil cargando y conectado a Wi-Fi. Qunbit aprovecha los momentos disponibles cuando iOS permite ejecutar tareas.";
    $("enable").onclick = e => { if (e.isTrusted) perform("enable"); };
    $("disable").onclick = e => { if (e.isTrusted) perform("disable"); };
    $("refresh-compute").onclick = e => { if (e.isTrusted) perform("refresh"); };
    $("save-limits").onclick = e => {
      if (!e.isTrusted) return;
      const n = $("hourly").valueAsNumber;
      if (!Number.isInteger(n) || n < 0 || n > 60) { $("status").textContent = "Elige un límite entre 0 y 60."; return; }
      perform("limits", {hourly:n,model:$("allow-model").checked === true});
    };
    const manual = document.createElement("button");
    manual.id = "ios-run-task"; manual.type = "button"; manual.className = "quiet";
    manual.textContent = "Procesar una tarea ahora"; manual.disabled = true;
    manual.onclick = e => { if (e.isTrusted) perform("run"); };
    $("limits").append(manual);
    const device = document.createElement("p"); device.id = "ios-installation"; device.className = "member-muted";
    $("limits").append(device);
    try {
      const value = await call("status");
      $("hourly").value = String(value.hourly);
      $("allow-model").checked = value.model === true;
      paint(value);
      await perform("refresh");
    } catch {
      $("status").textContent = "El cómputo nativo no está disponible. Actualiza la app.";
    }
    if (valid()) timer = setInterval(() => perform("refresh"), 30000);
    window.addEventListener("pagehide", () => clearInterval(timer), {once:true});
  }
  if (document.readyState === "complete") mount();
  else window.addEventListener("load", mount, {once:true});
})();
