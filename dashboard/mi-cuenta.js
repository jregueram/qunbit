"use strict";
(() => {
  const el = id => document.getElementById(id);
  let mode = "login";
  let current = null;
  let generation = 0;
  function view(member) {
    current = member;
    el("workspace").hidden = !member;
    el("leave").hidden = !member;
    el("gate").hidden = Boolean(member);
    el("status").textContent = "";
    PersonalFinance.clear();
    el("content").replaceChildren();
    if (member) route();
  }
  async function request(endpoint, body) {
    const options = {credentials: "same-origin", cache: "no-store"};
    if (body !== undefined) Object.assign(options, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)
    });
    const response = await fetch("/api/community/" + endpoint, options);
    const data = await response.json();
    if (!response.ok) {
      if (response.status === 401 && current) view(null);
      const error = new Error(data.error || "No se pudo completar la solicitud.");
      error.status = response.status;
      throw error;
    }
    return data;
  }
  function setMode(next) {
    mode = next;
    const signup = next === "register";
    el("register").setAttribute("aria-pressed", String(signup));
    el("login").setAttribute("aria-pressed", String(!signup));
    el("password").autocomplete = signup ? "new-password" : "current-password";
    el("password").minLength = signup ? 12 : 1;
    el("heading").textContent = signup ? "Crear cuenta individual" : "Iniciar sesión";
    el("submit").textContent = signup ? "Crear cuenta" : "Entrar";
    el("feedback").textContent = signup ? "Usa al menos 12 caracteres. Tu cartera empieza fuera de la clasificación pública." : "";
  }
  el("register").onclick = () => setMode("register");
  el("login").onclick = () => setMode("login");
  el("credentials").onsubmit = async event => {
    event.preventDefault();
    el("submit").disabled = true;
    ++generation;
    try {
      const data = await request(mode, {email: el("email").value.trim(), password: el("password").value, remember: el("remember").checked});
      el("credentials").reset();
      el("feedback").textContent = "";
      view(data);
    } catch (error) { el("feedback").textContent = error.message; }
    finally { el("submit").disabled = false; }
  };
  el("leave").onclick = async () => {
    ++generation;
    el("leave").disabled = true;
    try { await request("logout", {}); view(null); setMode("login"); }
    catch (error) { el("status").textContent = error.message; }
    finally { el("leave").disabled = false; }
  };
  const money = n => new Intl.NumberFormat("es-CH", {style:"currency", currency:"CHF"}).format(n);
  function wallet() {
    const {node} = UI;
    const host = el("content");
    PersonalFinance.clear();
    const panel = node("div", null, "panel");
    panel.append(node("h2", "Mi cartera simulada"), node("p", "Efectivo disponible · " + money(current.cash_chf)));
    panel.append(node("p", current.asset ? "Posición · " + current.units + " " + current.asset : "Sin posiciones abiertas."));
    const form = node("form");
    const assetField = node("label", "Activo "), percentField = node("label", "Porcentaje objetivo ");
    const asset = node("select"), percent = node("select");
    for (const name of ["BTC","ETH","EUR","USD"]) asset.add(new Option(name, name));
    for (const n of [0,25,50,75,100]) percent.add(new Option(n + " %", String(n)));
    assetField.append(asset); percentField.append(percent);
    const submit = node("button", "Aplicar asignación paper", "primary"), feedback = node("p");
    submit.type = "submit"; feedback.setAttribute("role","status");
    form.append(assetField, percentField, submit); panel.append(form, feedback);
    let pending = null;
    form.onchange = () => { pending = null; };
    form.onsubmit = async event => {
      event.preventDefault(); submit.disabled = true;
      try {
        pending ||= {asset:asset.value, percent:Number(percent.value), request_id:crypto.randomUUID()};
        await request("allocation", pending);
        current = await request("me");
        wallet();
      } catch (error) { feedback.textContent = error.message; }
      finally { submit.disabled = false; }
    };
    panel.append(node("h3","Mis últimas operaciones"));
    if (!current.trades.length) panel.append(node("p","Aún no hay operaciones."));
    for (const t of current.trades) panel.append(node("p", (t.side === "buy" ? "Compra" : "Venta") + " · " + t.quantity + " " + t.asset + " · " + money(t.gross_chf)));
    host.replaceChildren(panel);
  }
  function route() {
    if (!current) return;
    const page = location.hash.slice(1) || "inicio";
    if (page === "cartera") { wallet(); return; }
    const name = Object.hasOwn(PersonalFinance.titles, page) ? page : "inicio";
    PersonalFinance.mount(el("content"), name, (api, body) => {
      if (!/^personal-finance(?:\?month=\d{4}-\d{2})?$/.test(api)) throw Error("Ruta de finanzas inválida.");
      return request(api.replace("personal-finance", "finance"), body);
    });
  }
  async function restore() {
    const ticket = ++generation;
    try {
      const member = await request("me");
      if (ticket === generation) view(member);
    } catch (error) {
      if (ticket === generation) {
        view(null);
        if (error.status !== 401) el("status").textContent = error.message;
      }
    }
  }
  window.addEventListener("hashchange", route);
  window.addEventListener("pageshow", e => { if (e.persisted) restore(); });
  window.addEventListener("pagehide", () => { ++generation; view(null); });
  restore();
})();
