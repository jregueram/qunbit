"use strict";
(() => {
  const el = id => document.getElementById(id);
  let mode = "login";
  const initialRegistration = location.hash === "#crear-cuenta";
  let current = null;
  let generation = 0;
  let chartGeneration = 0, chartTimer = null, chartAbort = null, chartHost = null;
  function stopPaperChart(){
    ++chartGeneration;
    clearTimeout(chartTimer);chartTimer=null;
    chartAbort?.abort();chartAbort=null;
    chartHost?.querySelectorAll("figure").forEach(fig=>fig.release?.());
    chartHost=null;
  }
  function mountPaperChart(host,member){
    const ticket=chartGeneration;
    chartHost=host;
    const valid=()=>ticket===chartGeneration && current===member && !onboardingStage &&
      location.hash==="#cartera" && host.isConnected;
    const status=UI.node("p","Consultando patrimonio paper…","member-chart-status");
    status.setAttribute("role","status");
    host.append(status);
    let signature="";
    function closeWallet(){
      ++generation;
      view(null);
      el("status").textContent="La sesión o la campaña ya no coincide. Vuelve a iniciar sesión.";
    }
    async function sameWallet(state,options){
      const expected=member.native_portfolio?.epoch_sha256;
      if(member.native_portfolio||state.native_portfolio)
        return !!expected && expected===state.native_portfolio?.epoch_sha256;
      // Legacy CHF accounts lack an epoch in the chart. Recheck identity after receiving it.
      const reply=await fetch("/api/community/me",options);
      if(reply.status===401||reply.status===403)return false;
      if(!reply.ok)throw Error("No se pudo comprobar la cuenta.");
      const latest=await reply.json();
      return !latest.native_portfolio && !!member.nickname && member.nickname===latest.nickname &&
        !!member.joined_at && member.joined_at===latest.joined_at;
    }
    async function refresh(){
      if(!valid())return;
      if(document.hidden){chartTimer=setTimeout(refresh,15000);return;}
      chartAbort=new AbortController();
      try{
        const options={credentials:"same-origin",cache:"no-store",signal:chartAbort.signal};
        const response=await fetch("/api/community/paper-chart",options);
        if(!valid())return;
        if(response.status===401||response.status===403)return closeWallet();
        const data=await response.json();
        if(!valid())return;
        if(!response.ok)throw Error(data.error||"Patrimonio no disponible.");
        const {state,stats}=data;
        if(!state||!Array.isArray(stats?.equity))throw Error("Lectura incompleta.");
        // A different tab may have switched the session since this wallet was mounted.
        const same=await sameWallet(state,options);
        if(!valid())return;
        if(!same)return closeWallet();
        const key=JSON.stringify([state.native_portfolio,state.equity_chf,state.cash_chf,state.capital_chf,
          state.currency_reference,stats.epoch_sha256,stats.campaign_history,stats.equity]);
        if(key!==signature){
          host.querySelectorAll("figure").forEach(fig=>fig.release?.());
          host.replaceChildren(UI.capitalSheet(state,stats),status);
          signature=key;
        }
        status.textContent=state.valuation_fresh?
          "Valoración observada · "+UI.timestamp(state.asof)+(state.quote_at?" · Último libro público (precio de venta)":""):
          "Valoración actual no disponible. El gráfico conserva las lecturas anteriores.";
      }catch(error){
        if(valid()&&error.name!=="AbortError")status.textContent="No se pudo actualizar el patrimonio. "+error.message;
      }finally{
        if(valid()){
          chartAbort=null;
          chartTimer=setTimeout(refresh,15000);
        }
      }
    }
    refresh();
  }
  let deferCapital = false, onboardingStage = "", capitalBusy = false;
  function capitalCents(value) {
    const match = /^(\d{1,7})(?:[.,](\d{1,2}))?$/.exec(String(value).trim());
    if (!match) return null;
    const cents = Number(match[1])*100 + Number((match[2]||"").padEnd(2,"0"));
    return Number.isSafeInteger(cents) && cents >= 100 && cents <= 100000000 ? cents : null;
  }
  const link = /^#(verificar|recuperar)=([A-Za-z0-9_-]{43})$/.exec(location.hash);
  let resetToken = link?.[1] === "recuperar" ? link[2] : null;
  if (link) history.replaceState(null, "", location.pathname);
  function view(member) {
    stopPaperChart();
    current = member;
    UI.setDisplayReference(member);
    if (!member) {
      deferCapital = false; onboardingStage = "";
      for (const id of ["paper-cash","paper-initial","paper-caption"]) el(id).textContent="";
    }
    if (member?.capital_prompt_pending === true && !deferCapital && !onboardingStage) onboardingStage = "capital";
    el("capital-gate").hidden = !member || onboardingStage !== "capital";
    el("compute-gate").hidden = !member || onboardingStage !== "compute";
    el("workspace").hidden = !member || Boolean(onboardingStage);
    el("settings-entry").hidden = !member || Boolean(onboardingStage);
    el("leave").hidden = !member;
    el("gate").hidden = Boolean(member);
    el("status").textContent = "";
    PersonalFinance.clear();
    el("content").replaceChildren();
    el("member-email-status").textContent = "";
    el("verify-email").hidden = true;
    if (member && !onboardingStage) { route(); refreshEmail(); }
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
  async function refreshEmail() {
    const member = current, ticket = generation;
    try {
      const data = await request("email/status");
      if (ticket !== generation || current !== member || !current) return;
      el("member-email-status").textContent = data.verified ? "Correo verificado." :
        data.email_delivery_available ? "Correo pendiente de verificar." :
        "Correo sin verificar. El servicio de correo aún no está configurado.";
      el("verify-email").hidden = data.verified || !data.email_delivery_available;
    } catch (error) {
      if (ticket === generation && current === member && current)
        el("member-email-status").textContent = "Estado del correo no disponible.";
    }
  }
  el("verify-email").onclick = async () => {
    el("verify-email").disabled = true;
    try {
      await request("email/request", {});
      el("member-email-status").textContent = "Revisa tu correo. El enlace caduca en 15 minutos.";
    } catch (error) { el("member-email-status").textContent = error.message; }
    finally { el("verify-email").disabled = false; }
  };
  el("recover-password").onclick = async () => {
    const email = el("email").value.trim();
    if (!email || !el("email").checkValidity()) { el("feedback").textContent = "Introduce tu correo."; return; }
    el("recover-password").disabled = true;
    try { const data=await request("password/request",{email}); el("feedback").textContent=data.message; }
    catch (error) { el("feedback").textContent=error.message; }
    finally { el("recover-password").disabled=false; }
  };
  el("reset-form").onsubmit = async event => {
    event.preventDefault();
    if (!resetToken) return;
    el("reset-submit").disabled=true;
    try {
      await request("password/reset",{token:resetToken,password:el("new-password").value});
      resetToken=null;
      el("reset-form").reset();
      el("reset-gate").hidden=true;
      view(null); setMode("login");
      el("feedback").textContent="Contraseña actualizada. Inicia sesión de nuevo.";
    } catch(error) {el("reset-feedback").textContent=error.message;}
    finally {el("reset-submit").disabled=false;}
  };
  for (const n of [100,500,1000,5000]) {
    el("capital-"+n).onclick = () => { el("capital-value").value=String(n); };
  }
  el("capital-form").onsubmit = async event => {
    event.preventDefault();
    if (!current || onboardingStage!=="capital" || capitalBusy) return;
    const cents=capitalCents(el("capital-value").value);
    if (cents===null) { el("capital-feedback").textContent="Introduce un importe de 1 a 1.000.000 USD, con hasta dos decimales."; return; }
    capitalBusy=true; el("capital-submit").disabled=true; el("capital-later").disabled=true;
    const ticket=generation;
    try {
      const updated=await request("capital",{capital_usd_cents:cents});
      if (ticket!==generation || !current) return;
      if (updated.capital_setup_required!==false || updated.reference!=="USD" || Number(updated.capital_usd)!==cents/100)
        throw new Error("No se ha podido confirmar el capital inicial.");
      el("capital-feedback").textContent="";
      onboardingStage="compute"; view(updated);
    } catch(error) {
      if (ticket===generation && current) {
        el("capital-feedback").textContent=error.message;
        if (error.status===409) {
          try { const latest=await request("me"); if(ticket===generation && current){onboardingStage="";view(latest);} } catch {}
        }
      }
    } finally {capitalBusy=false;el("capital-submit").disabled=false;el("capital-later").disabled=false;}
  };
  el("capital-later").onclick=async()=>{
    if(!current || capitalBusy)return;
    capitalBusy=true;el("capital-later").disabled=true;el("capital-submit").disabled=true;
    const ticket=generation;
    try {
      const updated=await request("capital",{defer:true});
      if(ticket!==generation || !current)return;
      deferCapital=true;onboardingStage="compute";view(updated);
    } catch(error) {
      if(ticket===generation && current)el("capital-feedback").textContent=error.message;
    } finally {capitalBusy=false;el("capital-later").disabled=false;el("capital-submit").disabled=false;}
  };
  el("compute-later").onclick=()=>{
    if(!current)return;
    onboardingStage="";history.replaceState(null,"","#inicio");view(current);
  };
  el("paper-open").onclick=()=>{
    if(!current)return;
    if(current.capital_setup_required===true){deferCapital=false;onboardingStage="capital";view(current);}
    else {location.hash="#cartera";route();}
  };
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
      if (location.hash === "#crear-cuenta") history.replaceState(null, "", "#inicio");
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
  function wallet() {
    stopPaperChart();
    const {node} = UI;
    const host = el("content");
    PersonalFinance.clear();
    const panel = node("div", null, "member-card member-wallet");
    const native=current.reference==="USD";
    const p=current.display_portfolio;
    const shown=v=>v==null?"No disponible":UI.format(v,UI.dollars);
    panel.append(node("h2", "Mi cartera simulada"), node("p", (native?"Apertura etapa USD":"Capital inicial equivalente")+" · " + shown(native?current.capital_usd:p?.capital_usd_mark)),
      node("p", (native?"Efectivo disponible":"Efectivo equivalente USD")+" · " + shown(native?current.cash_usd:p?.cash_usd_mark)));
    if(!native)panel.append(node("p","Valoración indicativa. La migración del libro está pendiente.","member-muted"));
    panel.append(node("p","Solo paper. Esta cartera no usa ni modifica dinero real.","member-muted"));
    if(current.capital_setup_required===true){
      const setup=node("button","Elegir capital inicial","primary");
      setup.onclick=()=>{deferCapital=false;onboardingStage="capital";view(current);};
      panel.append(setup);host.replaceChildren(panel);return;
    }
    panel.append(node("p", current.asset ? "Posición · " + current.units + " " + current.asset : "Sin posiciones abiertas."));
    const form = node("form");
    const assetField = node("label", "Activo "), percentField = node("label", "Porcentaje objetivo ");
    const asset = node("select"), percent = node("select");
    for (const name of (native?["BTC","ETH","EUR","USD","USDT"]:["BTC","ETH","EUR","USD"])) asset.add(new Option(name, name));
    for (const n of [0,25,50,75,100]) percent.add(new Option(n + " %", String(n)));
    assetField.append(asset); percentField.append(percent);
    const submit = node("button", "Aplicar asignación paper", "primary"), feedback = node("p");
    submit.type = "submit"; feedback.setAttribute("role","status");
    form.append(assetField, percentField, submit); panel.append(form, feedback);
    let pending = null;
    form.onchange = () => { pending = null; };
    form.onsubmit = async event => {
      event.preventDefault(); submit.disabled = true;
      const ticket=generation,member=current;
      try {
        pending ||= {asset:asset.value, percent:Number(percent.value), request_id:crypto.randomUUID()};
        await request("allocation", pending);
        const updated=await request("me");
        if(ticket!==generation || current!==member)return;
        current = updated;
        UI.setDisplayReference(updated);
        if(location.hash==="#cartera")wallet();
      } catch (error) { feedback.textContent = error.message; }
      finally { submit.disabled = false; }
    };
    panel.append(node("h3","Mis últimas operaciones"));
    if (!current.trades.length) panel.append(node("p","Aún no hay operaciones."));
    for (const t of current.trades) panel.append(node("p", (t.side === "buy" ? "Compra" : "Venta") + " · " + t.quantity + " " + t.asset + " · " + (native?shown(t.gross_usd):"Importe en archivo histórico")));
    const chart=node("div",null,"member-capital");
    host.replaceChildren(chart,panel);
    mountPaperChart(chart,current);
  }
  function route() {
    if (!current || onboardingStage) return;
    const page = location.hash.slice(1) || "inicio";
    el("member-title").textContent=({inicio:"Inicio",finanzas:"Finanzas",cartera:"Inversión",asesor:"Asesor IA",mas:"Ajustes"})[page]||"Mi cuenta";
    el("member-home").hidden=page!=="inicio";
    el("member-security").hidden=page!=="mas";
    for(const n of ["inicio","finanzas","cartera","asesor"]){
      if(page===n)el("tab-"+n).setAttribute("aria-current","page");
      else el("tab-"+n).removeAttribute("aria-current");
    }
    const p=current.display_portfolio;
    const native=current.reference==="USD";
    el("paper-cash").textContent=current.capital_setup_required===true?"Por configurar":UI.format(native?current.cash_usd:p?.cash_usd_mark,UI.dollars);
    el("paper-caption").textContent=current.capital_setup_required===true?"Elige tu capital inicial":native?"Efectivo paper disponible":"Efectivo equivalente USD";
    el("paper-initial").textContent=current.capital_setup_required===true?"No implica un ingreso real.":"Capital inicial · "+UI.format(native?current.capital_usd:p?.capital_usd_mark,UI.dollars);
    el("paper-open").textContent=current.capital_setup_required===true?"Configurar inversión":"Ver mi cartera";
    if (page === "cartera") { wallet(); return; }
    stopPaperChart();
    const name = Object.hasOwn(PersonalFinance.titles, page) ? page : "inicio";
    PersonalFinance.mount(el("content"), name, (api, body) => {
      if (!/^personal-finance(?:\?month=\d{4}-\d{2})?$/.test(api)) throw Error("Ruta de finanzas inválida.");
      return request(api.replace("personal-finance", "finance"), body);
    });
  }
  async function restore() {
    if (resetToken) {
      view(null); el("gate").hidden=true; el("reset-gate").hidden=false; return;
    }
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
  if (initialRegistration) setMode("register");
  if (link?.[1] === "verificar") {
    request("email/verify",{token:link[2]}).then(async () => {
      await restore(); el("status").textContent="Correo verificado. Puedes acceder a tu cuenta.";
    }).catch(async error => { await restore(); el("status").textContent=error.message; });
  } else restore();
})();
