"use strict";
window.PersonalFinance = (() => {
  const { node } = UI;
  const titles = {
    inicio: "Inicio",
    finanzas: "Finanzas",
    asesor: "Asesor IA",
    mas: "Más",
  };
  const groups = {
    budget: "Presupuestos",
    bill: "Facturas",
    subscription: "Suscripciones",
    goal: "Objetivos",
    trip: "Viajes",
    debt: "Deudas",
    income: "Ingresos previstos",
    automation: "Automatizaciones",
  };
  const movements = {
    income: "Ingreso",
    expense: "Gasto",
    transfer: "Transferencia",
  };
  const kinds = {
    bank: "Cuenta bancaria",
    savings: "Ahorro",
    cash: "Efectivo",
    investment: "Inversión",
    wallet: "Cartera digital",
    card: "Tarjeta",
    crypto: "Criptomonedas",
    property: "Inmueble",
    asset: "Otro activo",
    liability: "Pasivo",
    debt: "Deuda",
  };
  const localDate = (d = new Date()) =>
    [
      d.getFullYear(),
      String(d.getMonth() + 1).padStart(2, "0"),
      String(d.getDate()).padStart(2, "0"),
    ].join("-");
  let period = "month";
  let entryKind = "expense";
  let month = localDate().slice(0, 7),
    generation = 0,
    selected = "month",
    pane = null;
  function link(label, href) {
    const a = node("a", label);
    a.href = href;
    return a;
  }
  function button(label, fn, cls = "secondary") {
    const b = node("button", label, cls);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function card(label, cls = "") {
    const e = node("section", null, "fi-card " + cls);
    e.append(node("h2", label));
    return e;
  }
  function row(parent, title, detail) {
    const r = node("div", null, "fi-row");
    r.append(node("span", title), node("strong", detail));
    parent.append(r);
  }
  function field(form, key, title, type = "text", options = null, value = "") {
    const label = node("label", title),
      input = node(options ? "select" : "input");
    input.name = key;
    input.setAttribute("aria-label", title);
    if (options)
      for (const [id, text] of Object.entries(options)) {
        const o = node("option", text);
        o.value = id;
        input.append(o);
      }
    else input.type = type;
    input.value = value || (options ? Object.keys(options)[0] : "");
    label.append(input);
    form.append(label);
    return input;
  }
  function money(value, currency, currencyDisplay="symbol") {
    if (value === undefined || value === null || value === "")
      return "Sin valoración";
    try {
      return new Intl.NumberFormat("es-ES", {
        style: "currency",
        currencyDisplay,
        currency,
      }).format(String(value));
    } catch {
      return String(value) + " " + currency;
    }
  }
  function formBox(title, action, api, refresh, build) {
    const panel = card(title),
      form = node("form", null, "fi-form"),
      status = node("p");
    status.setAttribute("role", "status");
    build(form);
    const submit = node("button", "Guardar");
    submit.type = "submit";
    form.append(submit, status);
    panel.append(form);
    let intent = null,
      lastBody = "";
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const body = Object.fromEntries(new FormData(form));
      for (const key of Object.keys(body))
        if (body[key] === "") delete body[key];
      if (action === "movement" && body.splits) {
        try {
          body.splits = String(body.splits)
            .split("\n")
            .filter((x) => x.trim())
            .map((line) => {
              const i = line.lastIndexOf("|");
              if (i < 1) throw Error();
              return {
                category: line.slice(0, i).trim(),
                amount: line
                  .slice(i + 1)
                  .trim()
                  .replace(",", "."),
              };
            });
        } catch {
          status.textContent =
            "Escribe una línea por categoría, con el formato Alimentos | 12,50.";
          return;
        }
      }
      const serial = JSON.stringify(body);
      if (!intent || serial !== lastBody) intent = crypto.randomUUID();
      lastBody = serial;
      submit.disabled = true;
      try {
        await api("personal-finance", { ...body, action, id: intent });
        await refresh();
      } catch (e) {
        status.textContent = e.message;
      } finally {
        submit.disabled = false;
      }
    };
    return panel;
  }
  function transactionFeed(data) {
    const panel=card("Movimientos del mes","fi-transaction-feed");
    const accounts=new Map(data.accounts.map(a=>[a.id,a.name]));
    const controls=node("div",null,"fi-feed-tools");
    const search=field(controls,"find_movement","Buscar movimiento","search");
    search.placeholder="Concepto, categoría o importe";
    const type=field(controls,"filter_kind","Tipo","text",{"":"Todos",...movements});
    const account=field(controls,"filter_account","Cuenta del movimiento","text",{"":"Todas",...Object.fromEntries(accounts)});
    const results=node("div"),counter=node("small",null,"muted");
    counter.setAttribute("role","status");
    panel.append(controls,counter,results);
    const normalize=text=>String(text??"").normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLocaleLowerCase("es");
    const monthly=(data.movements||[]).filter(m=>m.date.startsWith(month)).sort((a,b)=>b.date.localeCompare(a.date));
    let limit=25;
    function draw() {
      const term=normalize(search.value.trim());
      const matches=monthly.filter(m=>{
        if(type.value && type.value!==m.kind)return false;
        if(account.value && account.value!==m.account && account.value!==m.destination)return false;
        const names=[m.description,m.category,m.amount,money(m.amount,m.currency),m.currency,
          accounts.get(m.account),accounts.get(m.destination),...(m.splits||[]).map(part=>part.category)];
        return names.some(value=>normalize(value).includes(term));
      });
      counter.textContent=matches.length+" de "+monthly.length+" movimientos";
      results.replaceChildren();
      let previous="";
      for(const m of matches.slice(0,limit)){
        if(m.date!==previous){
          previous=m.date;
          const day=new Intl.DateTimeFormat("es",{weekday:"long",day:"numeric",month:"long"}).format(new Date(m.date+"T12:00:00"));
          results.append(node("h3",day,"fi-feed-day"));
        }
        const item=node("details",null,"fi-move "+m.kind),head=node("summary"),icon=node("span",
          {income:"↙",expense:"↗",transfer:"⇄"}[m.kind],"fi-move-icon");
        icon.setAttribute("aria-hidden","true");
        const caption=node("span");caption.append(node("strong",(m.sign===-1?"Anulación · ":"")+(m.description||movements[m.kind])),
          node("small",[movements[m.kind],accounts.get(m.account)].filter(Boolean).join(" · ")));
        head.append(icon,caption,node("b",money(m.amount,m.currency)));item.append(head);
        if(m.destination)row(item,"Destino",accounts.get(m.destination)||"Cuenta de destino");
        if(m.category)row(item,"Categoría",m.category);
        for(const part of m.splits||[])row(item,part.category,money(part.amount,m.currency));
        row(item,"Comisión",money(m.fee,m.currency));
        results.append(item);
      }
      if(!matches.length)results.append(node("p",monthly.length?"Ningún movimiento coincide con la búsqueda.":"Todavía no hay movimientos este mes.","muted"));
      if(matches.length>limit)results.append(button("Ver más movimientos",()=>{limit+=25;draw();}));
    }
    for(const control of [search,type,account])control.addEventListener("input",()=>{limit=25;draw();});
    draw();
    return panel;
  }
  function list(title, items, describe, none) {
    const panel = card(title);
    if (!items.length) panel.append(node("p", none, "muted"));
    for (const item of items) row(panel, ...describe(item));
    return panel;
  }
  function selector(label, entries, value, change) {
    const bar = node("div", null, "fi-controls");
    bar.setAttribute("aria-label", label);
    for (const [id, text] of Object.entries(entries)) {
      const b = button(text, () => change(id), "fi-tab");
      b.setAttribute("aria-pressed", String(id === value));
      bar.append(b);
    }
    return bar;
  }
  function presentation(data) {
    return data.profile?.currency || "CHF";
  }
  function personalBase(data, currency) {
    const b=card("Patrimonio personal","fi-personal-wealth");
    const values=data.wealth_display || {};
    const chf=values.CHF || (data.valuation?.currency==="CHF"?data.valuation:null);
    b.append(node("strong",chf?money(chf.covered_total,"CHF","code"):"Sin valoración en CHF",chf?"fi-value":"fi-value fi-valuation-pending"));
    if(chf && !chf.complete)b.append(node("small","Subtotal en CHF. Falta valorar "+chf.missing.join(", ")+"."));
    const equivalents=node("div",null,"fi-equivalents");
    for(const code of ["EUR","USD"]){
      const value=values[code];
      equivalents.append(node("span",value?.complete?money(value.covered_total,code,"code"):code+" · sin valoración completa"));
    }
    b.append(equivalents);
    if(data.rates?.date){
      const source=node("small","Cambio de referencia del BCE · "+data.rates.date);
      b.append(source);
    }else if(data.accounts.length){
      b.append(node("small","Sin cambio de referencia para la fecha seleccionada."));
    }
    const detail=node("details");
    detail.append(node("summary","Ver cuentas personales"));
    for(const account of data.accounts)row(detail,account.name,money(account.balance,account.currency));
    if(!data.accounts.length)detail.append(node("p","Aún no has registrado cuentas personales."));
    if(!["CHF","EUR","USD"].includes(currency) && data.valuation?.complete)
      row(detail,"Valor en tu divisa principal",money(data.valuation.covered_total,currency));
    b.append(detail);
    return b;
  }
  function home(view, data, api, refresh, widgets) {
    const currency = presentation(data),
      grid = node("div", null, "fi-layout fi-home-grid");
    const choices = node("details", null, "fi-options");
    choices.append(node("summary", "Personalizar inicio"));
    let hide = [];
    try {
      const values = JSON.parse(
        localStorage.getItem("qunbit.home.hidden") || "[]",
      );
      if (Array.isArray(values)) hide = values;
    } catch {}
    const balance = personalBase(data, currency);
    balance.classList.add("fi-hero");
    const advisor = card("Asesor IA", "fi-advisor");
    advisor.append(
      node(
        "p",
        "Consulta cuánto puedes gastar este mes y qué pagos tienes por delante.",
      ),
      link("Abrir asesor personal →", "#asesor"),
    );
    const flow = card("Flujo del mes", "fi-month-flow-card");
    for (const [code, f] of Object.entries(data.flows || {})) {
      const maximum = Math.max(Number(f.income), Number(f.expense));
      for (const [label, amount, kind] of [["Ingresos", f.income, "income"], ["Gastos", f.expense, "expense"]]) {
        row(flow, label + " · " + code, money(amount, code));
        if (Number.isFinite(maximum) && maximum > 0 && amount != null && Number.isFinite(Number(amount)) && Number(amount) >= 0) {
          const meter = node("progress", null, "fi-flow-meter " + kind);
          meter.setAttribute("aria-hidden", "true");
          meter.max = maximum;
          meter.value = Number(amount);
          flow.append(meter);
        }
      }
    }
    if (!Object.keys(data.flows || {}).length)
      flow.append(
        node("p", "Todavía no hay movimientos registrados este mes.", "muted"),
      );
    const activity = list(
      "Movimientos recientes",
      (data.movements || []).slice(0, 5),
      (m) => [m.description || movements[m.kind], money(m.amount, m.currency)],
      "Los movimientos aparecerán cuando los registres.",
    );
    grid.append(
      balance,
      flow,
      widgets?.qwen ? widgets.qwen() : advisor,
      ...(widgets?.compute ? [widgets.compute()] : []),
      activity,
      forecastCard(data),
      healthCard(data),
    );
    grid.append(activityChart(data, refresh));
    if (widgets?.analysis) grid.append(widgets.analysis());
    for (const a of data.alerts || [])
      grid.append(node("p", a.message, "fi-alert"));
    for (const panel of grid.children) {
      const title = panel.querySelector("h2")?.textContent;
      if (!title) continue;
      const label = node("label"),
        toggle = node("input");
      toggle.type = "checkbox";
      toggle.checked = !hide.includes(title);
      panel.hidden = !toggle.checked;
      label.append(toggle, document.createTextNode(title));
      choices.append(label);
      toggle.onchange = () => {
        panel.hidden = !toggle.checked;
        hide = hide.filter((k) => k !== title);
        if (panel.hidden) hide.push(title);
        try {
          localStorage.setItem("qunbit.home.hidden", JSON.stringify(hide));
        } catch {}
      };
    }
    view.append(grid, choices, link("Gestionar mis finanzas →", "#finanzas"));
  }
  async function postFinanceClosings(xml, currencies) {
    if (/<!DOCTYPE|<!ENTITY/i.test(xml))
      throw Error("El extracto contiene declaraciones XML no admitidas.");
    const doc = new DOMParser().parseFromString(xml, "application/xml");
    const root = doc.documentElement, ns = root.namespaceURI;
    if (root.localName !== "Document" || !/^urn:iso:std:iso:20022:tech:xsd:camt\.053\.001\.\d{2}$/.test(ns))
      throw Error("Selecciona un extracto XML camt.053 de PostFinance.");
    const children = (el, name) => Array.from(el?.children || []).filter(n => n.namespaceURI === ns && n.localName === name);
    const one = (el, name) => {
      const match = children(el, name);
      if (match.length > 1) throw Error("El extracto contiene un campo ambiguo.");
      return match[0];
    };
    const value = (el, ...path) => path.reduce(one, el)?.textContent.trim() || "";
    const balances = [];
    for (const stmt of children(one(root, "BkToCstmrStmt"), "Stmt")) {
      const account = one(stmt, "Acct");
      const iban = value(account, "Id", "IBAN").replace(/\s/g, "").toUpperCase();
      if (!/^CH\d{2}09000[A-Z0-9]{12}$/.test(iban))
        throw Error("El IBAN del extracto debe ser suizo y pertenecer a PostFinance (09000).");
      let remainder = 0;
      for (const c of iban.slice(4) + iban.slice(0, 4)) {
        const numeric = /[A-Z]/.test(c) ? String(c.charCodeAt(0) - 55) : c;
        for (const d of numeric) remainder = (remainder * 10 + Number(d)) % 97;
      }
      if (remainder !== 1) throw Error("Los dígitos de control del IBAN no son válidos.");
      const bank = one(one(account, "Svcr"), "FinInstnId");
      const bic = value(bank, "BICFI") || value(bank, "BIC");
      const iid = value(bank, "ClrSysMmbId", "MmbId");
      if ((bic && !/^POFICHBE(?:[A-Z0-9]{3})?$/.test(bic)) || (iid && iid !== "09000" && iid !== "9000"))
        throw Error("La entidad declarada en el extracto no coincide con PostFinance.");
      if (!globalThis.crypto?.subtle) throw Error("Abre Qunbit mediante HTTPS para importar el extracto de forma privada.");
      const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("Qunbit/PostFinance/v1/" + iban));
      const hash = Array.from(new Uint8Array(digest), b => b.toString(16).padStart(2, "0")).join("");
      const accountCurrency = value(account, "Ccy");
      for (const balance of children(stmt, "Bal")) {
        if (value(balance, "Tp", "CdOrPrtry", "Cd") !== "CLBD") continue;
        const amountNode = one(balance, "Amt");
        const amount = amountNode?.textContent.trim() || "";
        const currency = amountNode?.getAttribute("Ccy");
        if (!Object.hasOwn(currencies, currency) || (accountCurrency && accountCurrency !== currency))
          throw Error("La divisa del cierre falta, no está admitida o difiere de la cuenta.");
        const sign = value(balance, "CdtDbtInd");
        if (!["CRDT", "DBIT"].includes(sign) || !/^\d{1,16}(?:\.\d{1,12})?$/.test(amount))
          throw Error("El importe o el signo del saldo de cierre no es válido.");
        const dated = value(balance, "Dt", "Dt") || value(balance, "Dt", "DtTm").split("T")[0];
        const stamp = Date.parse(dated + "T12:00:00Z");
        if (!/^\d{4}-\d{2}-\d{2}$/.test(dated) || !Number.isFinite(stamp) || new Date(stamp).toISOString().slice(0,10) !== dated || dated > localDate())
          throw Error("La fecha de cierre falta, es incorrecta o es futura.");
        balances.push({action:"statement_balance", bank_iid:"09000", account_hash:hash, last_four:iban.slice(-4),
          currency, date:dated, amount:(sign === "DBIT" ? "-" : "") + amount});
      }
    }
    if (!balances.length) throw Error("El extracto carece de saldo contable de cierre (CLBD).");
    return balances;
  }

  function postFinancePanel(data, api, refresh) {
    const panel = card("Extracto de PostFinance");
    const form = node("form", null, "fi-form");
    panel.append(node("p", "Importa el saldo de cierre desde e-finance. El extracto y el IBAN completo se leen en este dispositivo."), form);
    const file = field(form, "camt", "Extracto camt.053", "file");
    file.accept = ".xml,application/xml,text/xml";
    const selection = field(form, "closing", "Saldo que se importará", "text", {});
    const account = field(form, "account", "Cuenta en Qunbit", "text", {});
    const status = node("p");
    status.setAttribute("role","status");
    const send = node("button","Importar saldo de cierre");
    send.type = "submit";
    send.disabled = true;
    form.append(send,status);
    let closings = [], ticket = 0;
    function options() {
      const closing = closings[Number(selection.value)];
      account.replaceChildren();
      if (!closing) return;
      const available = data.accounts.filter(a => !a.read_only && ["bank","savings"].includes(a.kind) && a.currency === closing.currency);
      if (available.length) account.add(new Option("Selecciona la cuenta correspondiente", ""));
      for (const a of available) account.add(new Option(a.name, a.id));
      account.add(new Option("Cuenta identificada por el extracto", "_statement"));
      account.required = true;
      status.textContent = "Si ya registraste esta cuenta manualmente, selecciónala para mantener un único saldo.";
    }
    selection.onchange = options;
    file.onchange = async () => {
      const current = ++ticket;
      closings = [];
      send.disabled = true;
      selection.replaceChildren();
      account.replaceChildren();
      try {
        const source = file.files[0];
        if (!source) return;
        if (source.size > 12*1024*1024) throw Error("Selecciona un XML de hasta 12 MB.");
        const result = await postFinanceClosings(await source.text(), data.currencies);
        if (current !== ticket) return;
        closings = result;
        closings.forEach((v,i) => selection.add(new Option("••"+v.last_four+" · "+v.date+" · "+money(v.amount,v.currency),String(i))));
        options();
        send.disabled = false;
      } catch (e) { if (current === ticket) status.textContent = e.message; }
    };
    form.onsubmit = async ev => {
      ev.preventDefault();
      const closing = closings[Number(selection.value)];
      if (!closing || !account.value || send.disabled) return;
      send.disabled = true;
      try {
        const body = {...closing};
        if (account.value !== "_statement") body.account = account.value;
        await api("personal-finance",body);
        if (closing.date.slice(0,7) > month) month = closing.date.slice(0,7);
        await refresh();
      } catch (e) { status.textContent = e.message; send.disabled = false; }
    };
    return panel;
  }
  function bankPanel(data, api, refresh) {
    const c = card("Conexiones bancarias"),
      note = node("p");
    note.setAttribute("role", "status");
    const b = data.bank_connections;
    c.append(
      node("h3", "imagin"),
      node(
        "p",
        b.linked
          ? "Consulta autorizada hasta " + b.valid_until
          : b.configured
            ? "Aplicación configurada en el HP. Autoriza el acceso de solo lectura en tu banco."
            : "Pendiente de registrar la aplicación personal de Enable Banking y vincular tus propias cuentas.",
      ),
    );
    if (b.linked)
      for (const account of data.accounts.filter(
        (a) => a.source === "imagin_ais",
      ))
        row(
          c,
          account.name + " · valorado " + account.date,
          money(account.balance, account.currency),
        );
    if (b.configured) {
      const run = async (action, btn) => {
        btn.disabled = true;
        try {
          const result = await api("personal-finance", { action });
          if (action === "bank_start") {
            const url = new URL(result.url);
            if (url.origin !== "https://auth.enablebanking.com")
              throw Error("Dirección de autorización inesperada.");
            location.assign(url.href);
          } else await refresh();
        } catch (e) {
          note.textContent = e.message;
        } finally {
          btn.disabled = false;
        }
      };
      if (b.linked) {
        for (const [a, title] of [
          ["bank_sync", "Consultar saldos"],
          ["bank_disconnect", "Revocar acceso"],
        ]) {
          const btn = button(title, () => run(a, btn));
          c.append(btn);
        }
      } else if (navigator.userAgent.includes("QunbitFinance/1"))
        c.append(link("Autorizar desde el navegador", "/banca/enlazar"));
      else {
        const btn = button("Autorizar consulta de saldos", () =>
          run("bank_start", btn),
        );
        c.append(btn);
      }
    }
    c.append(
      note,
      node("h3", "PostFinance · bLink"),
      node(
        "p",
        "La consulta bancaria directa requiere un proveedor bLink admitido. Qunbit carece de ese acceso.",
      ),
    );
    return c;
  }
  function categoryBreakdown(data) {
    const section = card("Gastos por categoría", "fi-category-breakdown");
    const groups = data.category_spending || {};
    const currencies = Object.keys(groups).sort();
    if (!currencies.length) {
      section.append(node("p", "Todavía no hay gastos ni comisiones registrados en este mes."));
      return section;
    }
    const selector = node("select");
    selector.setAttribute("aria-label", "Divisa del desglose");
    for (const code of currencies) selector.add(new Option(code,code));
    if (currencies.includes(presentation(data))) selector.value=presentation(data);
    if (currencies.length>1) section.append(selector);
    const list = node("div");
    section.append(list);
    const records = new Map((data.movements||[]).map(m=>[[m.id,m.date,m.sign??1].join("|"),m]));
    const accounts = new Map((data.accounts||[]).map(a=>[a.id,a.name]));
    function render() {
      list.replaceChildren();
      const code=selector.value, categories=groups[code];
      const peak=Math.max(1,...categories.map(item=>Math.abs(Number(item.net))));
      row(list,"Gasto neto del mes · "+code,money(data.flows[code].expense,code));
      for (const item of categories) {
        const details=node("details"), head=node("summary"), line=node("span");
        line.append(node("span",item.category),node("strong",money(item.net,code)));
        const bar=node("meter");
        bar.min=0;bar.max=peak;bar.value=Math.abs(Number(item.net));
        bar.setAttribute("aria-hidden","true");
        head.append(line,bar);details.append(head);
        for (const entry of item.entries) {
          const movement=records.get([entry.id,entry.date,entry.sign].join("|"));
          if (!movement) continue;
          const name=movement.description||movements[movement.kind]||movement.kind;
          const label=entry.date+" · "+(entry.sign<0?"Anulación · ":"")+
            (entry.part==="fee"?"Comisión · ":"")+name+" · "+(accounts.get(movement.account)||"Cuenta");
          row(details,label,money(entry.amount,code));
        }
        list.append(details);
      }
    }
    selector.addEventListener("change",render);render();
    return section;
  }
  function finance(view, data, api, refresh) {
    const base = presentation(data),
      currencies = Object.fromEntries(
        Object.keys(data.currencies || {}).map((c) => [c, c]),
      );
    const accounts = Object.fromEntries(
      data.accounts
        .filter((a) => !a.read_only)
        .map((a) => [a.id, a.name + " · " + a.currency]),
    );
    const changeArea=id=>{selected=id;refresh(false);};
    const primary={month:"Este mes",ledger:"Movimientos",bill:"Facturas",accounts:"Cuentas"};
    const bar=selector("Áreas financieras",primary,selected,changeArea);
    bar.classList.add("fi-finance-nav");
    const more=field(bar,"area","Planificación","text",
      {"":"Elegir sección",...Object.fromEntries(Object.entries(groups).filter(([id])=>id!=="bill"))});
    more.value=Object.hasOwn(primary,selected)?"":selected;
    more.onchange=()=>{if(more.value)changeArea(more.value);};
    view.append(bar);
    const grid = node("div", null, "fi-layout");
    view.append(grid);
    const date = () => localDate(),
      regular = (f, k, t, v = "") => field(f, k, t, "text", null, v),
      currency = (f) =>
        field(f, "currency", "Divisa", "text", currencies, base);
    const flowChart = () => {
      const chart=card("Ingresos y gastos por semana","fi-flow-chart");
      const lastDay=new Date(Number(month.slice(0,4)),Number(month.slice(5)),0).getDate();
      for(const [code,weeks] of Object.entries(data.weekly_flows||{})){
        row(chart,"Balance del mes",money(data.net_flow[code],code,"code"));
        const peak=Math.max(1,...Object.values(weeks).flatMap(w=>Object.values(w).map(n=>Math.abs(Number(n)))));
        for(const [w,totals] of Object.entries(weeks)){
          const start=1+7*Number(w);
          const range=node("section");range.append(node("strong","Días "+start+"–"+Math.min(start+6,lastDay)));
          for(const [key,label] of [["income","Ingresos"],["expense","Gastos"]]){
            const line=node("div",null,"fi-flow-line "+key),bar=node("span");
            bar.style.width=(100*Math.abs(Number(totals[key]))/peak)+"%";
            line.append(node("small",label),bar,node("small",money(totals[key],code)));range.append(line);
          }
          chart.append(range);
        }
      }
      if(!Object.keys(data.weekly_flows||{}).length)chart.append(node("p","Registra tu primer ingreso o gasto para ver la evolución del mes."));
      return chart;
    };
    if(selected==="month"){
      const heading=new Intl.DateTimeFormat("es-ES",{month:"long",year:"numeric"}).format(new Date(month+"-15T12:00:00"));
      const summary=card("Resumen de "+heading,"fi-month-summary");
      const flows=Object.entries(data.flows||{});
      if(!flows.length)summary.append(node("p","Aún no has registrado ingresos ni gastos este mes."));
      for(const [code,flow] of flows){
        const group=node("section",null,"fi-month-flow");
        group.setAttribute("aria-label",code);
        const balance=node("div",null,"fi-month-net");
        balance.append(node("span","Balance del mes · "+code),node("strong",money(data.net_flow?.[code],code)));
        group.append(balance);
        for(const [label,value] of [["Ingresos",flow.income],["Gastos",flow.expense]]){
          const metric=node("div");
          metric.append(node("span",label+" · "+code),node("strong",money(value,code)));
          group.append(metric);
        }
        summary.append(group);
      }
      const recent=[...(data.movements||[])].reverse().sort((a,b)=>b.date.localeCompare(a.date)).slice(0,6);
      const activity=list("Movimientos recientes",recent,m=>[
        (m.sign===-1?"Anulación · ":"")+(m.description||movements[m.kind]||m.kind),
        m.date+" · "+(movements[m.kind]||m.kind)+" · "+money(m.amount,m.currency)
      ],"Todavía no hay movimientos en el mes seleccionado.");
      activity.append(button("Ver todos los movimientos",()=>changeArea("ledger")));
      const upcoming=[...(data.obligations||[])].filter(r=>r.state==="pendiente"||r.state==="vencida")
        .sort((a,b)=>a.due.localeCompare(b.due));
      const agenda=card("Vencimientos del mes","fi-month-agenda");
      if(!upcoming.length)agenda.append(node("p","No tienes pagos registrados pendientes para este mes."));
      for(const r of upcoming.slice(0,8))row(agenda,r.name+" · "+r.due,
        (r.state==="vencida"?"Vencido · ":"")+money(r.remaining,r.currency));
      if(upcoming.length>8){
        const all=node("details");all.append(node("summary","Ver "+(upcoming.length-8)+" vencimientos más"));
        for(const r of upcoming.slice(8))row(all,r.name+" · "+r.due,money(r.remaining,r.currency));
        agenda.append(all);
      }
      agenda.append(button("Gestionar facturas",()=>changeArea("bill")));
      const quick=card("Añadir movimiento","fi-quick-entry");
      for(const [key,label] of [["expense","− Gasto o compra"],["income","+ Ingreso"],["transfer","⇄ Transferencia"]]){
        quick.append(button(label,()=>{entryKind=key;changeArea("ledger");},"fi-tab"));
      }
      grid.append(summary,quick,flowChart(),categoryBreakdown(data),activity,agenda);
      return;
    }
    if (selected === "accounts") {
      if (data.bank_connections) grid.append(bankPanel(data, api, refresh));
      grid.append(
        list(
          "Mis cuentas",
          data.accounts,
          (a) => [a.name + (a.statement_date ? " · Extracto PostFinance del " + a.statement_date : ""), money(a.balance, a.currency)],
          "Crea una cuenta para empezar a registrar tu dinero.",
        ),
        postFinancePanel(data, api, refresh),
        formBox("Añadir cuenta manual", "account", api, refresh, (f) => {
          regular(f, "name", "Nombre de la cuenta").required = true;
          field(f, "kind", "Tipo de cuenta", "text", kinds);
          currency(f);
          regular(f, "opening", "Saldo inicial", "0").required = true;
          field(f, "date", "Fecha inicial", "date", null, date()).required =
            true;
        }),
      );
      return;
    }
    if (selected === "ledger") {
      grid.append(corrections(data, api, refresh));
      grid.append(
        formBox(
          "Recordar una categoría",
          "category_rule",
          api,
          refresh,
          (f) => {
            field(f, "merchant", "Concepto exacto del movimiento").required =
              true;
            field(f, "category", "Asignar categoría").required = true;
          },
        ),
      );
      const feed=transactionFeed(data);
      grid.prepend(feed);
      if (!data.accounts.some(a => !a.read_only)) {
        grid.append(link("Crear una cuenta", "#finanzas"));
        grid.lastChild.onclick = () => {
          selected = "accounts";
          period = "month";
          refresh(false);
        };
        return;
      }
      grid.append(
        formBox("Registrar movimiento", "movement", api, refresh, (f) => {
          const type = field(f, "kind", "Movimiento", "text", movements, entryKind);
          type.parentElement.hidden=true;
          const choices=selector("Tipo de movimiento", {expense:"− Gasto o compra",income:"+ Ingreso",transfer:"⇄ Transferencia"},entryKind,(key)=>{
            entryKind=type.value=key;
            [...choices.children].forEach((b,i)=>b.setAttribute("aria-pressed",String(["expense","income","transfer"][i]===key)));
            type.dispatchEvent(new Event("change"));
          });
          f.prepend(choices);
          const amount=regular(f,"amount","Importe");
          amount.required=true;
          amount.inputMode="decimal";
          field(f, "account", "Cuenta", "text", accounts);
          const dest = field(
              f,
              "destination",
              "Cuenta de destino",
              "text",
              accounts,
            ),
            received = regular(f, "received", "Importe recibido en destino");
          type.onchange = () => {
            for (const inp of [dest, received]) {
              inp.disabled = type.value !== "transfer";
              inp.parentElement.hidden = inp.disabled;
            }
          };
          type.onchange();

          regular(f, "fee", "Comisión", "0");
          field(f, "date", "Fecha", "date", null, date()).required = true;
          regular(f, "description", "Concepto");
          regular(f, "category", "Categoría");
          const splitLabel = node(
            "label",
            "Repartir el gasto por categorías (opcional)",
          );
          const split = node("textarea");
          split.name = "splits";
          split.placeholder = "Alimentos | 12,50";
          splitLabel.append(split);
          f.append(splitLabel);
          const showSplit = () => {
            split.disabled = type.value !== "expense";
            splitLabel.hidden = split.disabled;
          };
          type.addEventListener("change", showSplit);
          showSplit();
          const plans = Object.fromEntries(
            (data.plans || []).map((p) => [p.id, p.name + " · " + p.currency]),
          );
          if (Object.keys(plans).length) {
            const selectedPlan = field(
              f,
              "plan_id",
              "Vincular a una factura, viaje u otro plan",
              "text",
              { "": "Sin vincular", ...plans },
            );
            const due = field(f, "due_date", "Vencimiento vinculado", "date");
            selectedPlan.onchange = () => {
              due.disabled = !selectedPlan.value;
              due.parentElement.hidden = due.disabled;
            };
            selectedPlan.onchange();
          }
          const options=node("details");
          options.append(node("summary","Comisión, categorías y vínculos"));
          for(const name of ["fee","category","splits","plan_id","due_date"]){
            const input=f.elements.namedItem(name);
            if(input)options.append(input.parentElement);
          }
          f.append(options);
        }),
      );
      grid.prepend(grid.lastElementChild);
      grid.insertBefore(flowChart(),feed.nextSibling);
      return;
    }
    grid.append(
      list(
        groups[selected],
        (data.plans || []).filter((p) => p.kind === selected),
        (p) => [p.name, (p.date || "") + " · " + money(p.amount, p.currency)],
        "Aún no hay registros en esta sección.",
      ),
      formBox(selected==="bill"?"Datos de la factura":"Añadir registro", "plan", api, refresh, (f) => {
        const kind = field(f, "kind", "Tipo", "text", {
          [selected]: groups[selected],
        });
        kind.parentElement.hidden = true;
        regular(f, "name", selected==="bill"?"Proveedor o concepto":"Nombre").required = true;
        regular(f, "amount", "Importe").required = true;
        currency(f);
        field(f, "date", selected==="bill"?"Fecha de vencimiento":"Fecha", "date", null, date()).required = true;
        regular(f, "category", "Categoría");
        field(f, "frequency", "Frecuencia", "text", {
          once: "Una vez",
          weekly: "Semanal",
          biweekly: "Quincenal",
          monthly: "Mensual",
          quarterly: "Trimestral",
          yearly: "Anual",
        });
        planFields(f, selected);
        if (selected === "automation")
          field(
            f,
            "destination",
            "Cuenta de destino simulada",
            "text",
            accounts,
          );
        if (selected === "subscription")
          field(f, "trial_end", "Fin del periodo de prueba", "date");
        if (selected === "debt")
          field(
            f,
            "extra_payment",
            "Amortización adicional simulada",
            "text",
            null,
            "0",
          );
        if (data.accounts.length)
          field(f, "account", "Cuenta asociada", "text", {
            "": "Sin asignar",
            ...accounts,
          });
      }),
    );
    if(selected==="bill"){
      const entry=grid.lastElementChild, disclosure=node("details",null,"fi-bill-entry");
      disclosure.append(node("summary","Registrar factura"),entry);
      grid.append(disclosure);
    }
    const analysisKey = {
      budget: "budgets",
      goal: "goals",
      trip: "trips",
      bill: "obligations",
      subscription: "obligations",
      debt: "debts",
      automation: "automations",
      income: "monthly_plan",
    }[selected];
    const records = (data[analysisKey] || []).filter(
      (r) => r.kind === selected,
    );
    const labels = {
      limit: "Presupuesto",
      spent: "Gastado",
      remaining: "Pendiente",
      target: "Objetivo",
      saved: "Acumulado",
      required_monthly: "Aportación mensual necesaria",
      budget_remaining: "Presupuesto restante",
      principal: "Capital pendiente",
      interest: "Intereses previstos",
      interest_saved: "Ahorro de intereses simulado",
      payment: "Cuota",
      amount: "Importe",
      annual_cost: "Coste anual",
    };
    if (records.length) {
      const detail = card("Análisis del mes");
      for (const r of records) {
        const d = node("details");
        d.append(node("summary", r.name + (r.due ? " · " + r.due : "")));
        if (r.state) row(d, "Estado", r.state);
        if (r.reason) d.append(node("p", r.reason));
        for (const [k, label] of Object.entries(labels)) {
          if (r[k] != null) row(d, label, money(r[k], r.currency));
        }
        detail.append(d);
      }
      grid.append(detail);
    }
    const habits = (data.habits || []).filter(
      (h) => h.kind === (selected === "income" ? "income" : "expense"),
    );
    if (["income", "subscription"].includes(selected) && habits.length)
      grid.append(
        list(
          "Patrones observados",
          habits,
          (h) => [
            h.description,
            h.months + " meses · " + money(h.last_amount, h.currency),
          ],
          "",
        ),
      );
  }
  function advisor(view, data, api) {
    const c = card("Tu asesor financiero", "fi-advisor"),
      f = node("form", null, "fi-form"),
      q = field(f, "question", "¿Qué quieres saber?");
    q.required = true;
    q.maxLength = 1000;
    const submit = node("button", "Consultar");
    const reply = node("div");
    reply.setAttribute("aria-live", "polite");
    f.append(submit);
    c.append(f, reply);
    f.onsubmit = async (e) => {
      e.preventDefault();
      submit.disabled = true;
      try {
        const result = await api("personal-finance", {
          action: "advise",
          question: q.value,
          month,
        });
        reply.replaceChildren(node("p", result.answer));
        for (const fact of result.facts || [])
          reply.append(
            node("p", typeof fact === "string" ? fact : JSON.stringify(fact)),
          );
      } catch (e) {
        reply.textContent = e.message;
      } finally {
        submit.disabled = false;
      }
    };
    view.append(c);
    scenario(view, data, api);
  }
  function alertPreferences(data, api) {
    const panel = card("Avisos en Inicio");
    panel.append(
      node("p", "Elige qué avisos quieres ver al abrir tus finanzas.", "muted"),
    );
    const form = node("form", null, "fi-options");
    const labels = {
      budget: "Presupuesto superado",
      due: "Pagos vencidos",
      liquidity: "Saldo previsto insuficiente",
      upcoming: "Pagos de los próximos siete días",
      renewal: "Renovaciones de los próximos siete días",
    };
    for (const [kind, title] of Object.entries(labels)) {
      const label = node("label"),
        input = node("input");
      input.type = "checkbox";
      input.name = kind;
      input.checked = data.alert_preferences[kind];
      label.append(input, document.createTextNode(title));
      form.append(label);
    }
    const save = node("button", "Guardar avisos");
    save.type = "submit";
    const status = node("p");
    status.setAttribute("role", "status");
    form.append(save, status);
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      save.disabled = true;
      const preferences = Object.fromEntries(
        Object.keys(labels).map((k) => [k, form.elements[k].checked]),
      );
      try {
        await api("personal-finance", {
          action: "alert_preferences",
          preferences,
        });
        status.textContent = "Avisos guardados.";
      } catch (e) {
        status.textContent = e.message;
      } finally {
        save.disabled = false;
      }
    };
    panel.append(form);
    return panel;
  }
  function more(view, data, api, refresh) {
    const grid = node("div", null, "fi-layout");
    grid.append(
      formBox("Perfil financiero", "profile", api, refresh, (f) => {
        field(
          f,
          "country",
          "País de residencia",
          "text",
          null,
          data.profile?.country || "",
        );
        field(
          f,
          "currency",
          "Divisa principal",
          "text",
          Object.fromEntries(
            Object.keys(data.currencies || {}).map((c) => [c, c]),
          ),
          presentation(data),
        );
      }),
    );
    const inputs = grid.querySelector(".fi-form");
    for (const [key, label] of Object.entries({
      income_stability: "Estabilidad de ingresos",
      risk_tolerance: "Tolerancia al riesgo",
      loss_capacity: "Capacidad de asumir pérdidas",
      horizon: "Horizonte financiero",
      preferences: "Preferencias",
    })) {
      const inp = field(
        inputs,
        key,
        label,
        "text",
        null,
        data.profile?.[key] || "",
      );
      inputs.insertBefore(inp.parentElement, inputs.querySelector("button"));
    }
    if (!data.individual_workspace) {
    const lab = card("Inversión y Quantum Lab");
    for (const [to, label] of Object.entries({
      agentes: "Agentes y procesadores",
      aprendizaje: "Autoaprendizaje y auditoría",
      actividad: "Operaciones paper",
      resultados: "Resultados acumulados",
      noticias: "Noticias económicas",
    }))
      lab.append(link(label, "#" + to));
    lab.append(link("Comunidad de inversores", "/community.html"));
    grid.append(lab);
    }
    if (data.alert_preferences) grid.append(alertPreferences(data, api));
    view.append(grid);
    dataControls(view, data, api, refresh);
  }
  function forecastCard(data) {
    const box = card("Previsión de cierre");
    for (const entry of data.forecast || []) {
      row(
        box,
        "Disponible tras obligaciones",
        money(entry.available_after_obligations, entry.currency),
      );
      row(box, "Reservado", money(entry.reserved, entry.currency));
      row(box, "Estimación al cierre", money(entry.forecast, entry.currency));
    }
    if (!data.forecast?.length)
      box.append(
        node(
          "p",
          "Registra cuentas y obligaciones para calcular la previsión.",
          "muted",
        ),
      );
    return box;
  }
  function healthCard(data) {
    const box = card("Salud financiera");
    for (const item of data.health || []) {
      const details = node("details");
      details.append(node("summary", "Indicadores en " + item.currency));
      for (const factor of item.factors || []) {
        row(details, factor.name, String(factor.value ?? "Pendiente"));
        details.append(node("p", factor.explanation, "muted"));
      }
      box.append(details);
    }
    if (!data.health?.length)
      box.append(
        node("p", "Aún no hay datos para calcular los indicadores.", "muted"),
      );
    return box;
  }
  function scenario(view, data, api) {
    const c = card("Simula un cambio"),
      f = node("form", null, "fi-form");
    field(
      f,
      "currency",
      "Divisa",
      "text",
      Object.fromEntries(Object.keys(data.currencies || {}).map((c) => [c, c])),
      presentation(data),
    );
    for (const [key, title, initial] of [
      ["income_change_pct", "Variación de ingresos (%)", "0"],
      ["expense_change_pct", "Variación de gastos (%)", "0"],
      ["one_off_expense", "Gasto puntual", "0"],
      ["months", "Meses", "1"],
    ])
      field(f, key, title, "text", null, initial);
    const submit = node("button", "Calcular escenarios");
    submit.type = "submit";
    const out = node("div");
    out.setAttribute("aria-live", "polite");
    f.append(submit);
    c.append(f, out);
    view.append(c);
    f.onsubmit = async (ev) => {
      ev.preventDefault();
      submit.disabled = true;
      try {
        const values = Object.fromEntries(new FormData(f)),
          res = await api("personal-finance", {
            ...values,
            action: "scenario",
            month,
          });
        out.replaceChildren();
        for (const s of res.scenarios || []) {
          row(out, s.name, money(s.closing_balance, values.currency));
          if (s.assumptions)
            out.append(
              node(
                "p",
                Array.isArray(s.assumptions)
                  ? s.assumptions.join(" · ")
                  : String(s.assumptions),
                "muted",
              ),
            );
        }
      } catch (e) {
        out.textContent = e.message;
      } finally {
        submit.disabled = false;
      }
    };
  }
  function planFields(form, kind) {
    const specs = {
      goal: [
        ["saved", "Ahorro acumulado"],
        ["contribution", "Aportación mensual prevista"],
      ],
      trip: [
        ["saved", "Ahorro acumulado"],
        ["contribution", "Aportación mensual prevista"],
      ],
      debt: [
        ["apr", "Interés anual (%)"],
        ["payment", "Cuota"],
      ],
      automation: [["minimum_balance", "Saldo mínimo"]],
    };
    for (const [key, title] of specs[kind] || [])
      field(form, key, title, "text", null, "0");
    if (["trip", "automation", "subscription", "income"].includes(kind))
      field(form, "end_date", "Fecha final opcional", "date");
  }

  let pendingExport = null;
  function takeExport() {
    const data = pendingExport;
    pendingExport = null;
    return data;
  }
  function download(name, data, type, status) {
    if (navigator.userAgent.includes("QunbitFinance/1")) {
      pendingExport = data;
      const ext = type.startsWith("text/csv") ? "csv" : "json";
      status.replaceChildren(
        link(
          "Elegir dónde guardar el " + ext.toUpperCase(),
          "/guardar-finanzas?formato=" + ext,
        ),
      );
      return;
    }
    const url = URL.createObjectURL(new Blob([data], { type })),
      a = link(name, url);
    a.download = name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }
  function csvText(items) {
    const keys = [
      "id",
      "date",
      "kind",
      "account",
      "destination",
      "amount",
      "currency",
      "received",
      "fee",
      "description",
      "category",
      "sign",
    ];
    function cell(x) {
      let s = String(x ?? "");
      if (
        /^[=+@\t\r]/.test(s) ||
        (/^[-]/.test(s) && !/^[-]\d+(\.\d+)?$/.test(s))
      )
        s = "'" + s;
      return '"' + s.replaceAll('"', '""') + '"';
    }
    return [keys, ...items.map((i) => keys.map((k) => i[k]))]
      .map((line) => line.map(cell).join(","))
      .join("\r\n");
  }
  function dataControls(view, data, api, refresh) {
    const grid = node("div", null, "fi-layout");
    const exports = card("Informes y copias"),
      status = node("p");
    status.setAttribute("role", "status");
    exports.append(
      button("Descargar movimientos del mes en CSV", () =>
        download(
          "qunbit-" + month + ".csv",
          csvText(data.movements || []),
          "text/csv;charset=utf-8",
          status,
        ),
      ),
      button("Descargar mis finanzas en JSON", async () => {
        try {
          const result = await api("personal-finance", { action: "export" });
          download(
            "qunbit-personal.json",
            JSON.stringify(result, null, 2),
            "application/json",
            status,
          );
        } catch (e) {
          status.textContent = e.message;
        }
      }),
      button("Imprimir informe del mes o guardar PDF", () => {
        const p = card("Informe financiero · " + month, "fi-print");
        p.append(
          forecastCard(data),
          healthCard(data),
          list(
            "Movimientos",
            data.movements || [],
            (m) => [
              m.date + " · " + (m.description || m.kind),
              money(m.amount, m.currency),
            ],
            "Sin movimientos.",
          ),
        );
        document.querySelectorAll(".fi-print").forEach((old) => old.remove());
        document.body.append(p);
        const remove = () => p.remove();
        window.addEventListener("afterprint", remove, { once: true });
        if (navigator.userAgent.includes("QunbitFinance/1"))
          status.replaceChildren(
            link("Abrir impresión de Android", "/imprimir-finanzas"),
          );
        else window.print();
      }),
      status,
    );
    grid.append(exports);
    if (data.accounts.some(a => !a.read_only)) {
      const importer = card("Importar movimientos"),
        f = node("form", null, "fi-form");
      field(
        f,
        "account",
        "Cuenta del extracto",
        "text",
        Object.fromEntries(
          data.accounts
            .filter((a) => !a.read_only)
            .map((a) => [a.id, a.name + " · " + a.currency]),
        ),
      );
      field(f, "format", "Formato", "text", {
        csv: "CSV",
        json: "JSON",
        ofx: "OFX",
        qif: "QIF",
      });
      const file = field(f, "file", "Archivo del extracto", "file");
      file.accept = ".csv,.json,.ofx,.qif";
      file.required = true;
      const submit = node("button", "Importar");
      submit.type = "submit";
      const out = node("p");
      out.setAttribute("role", "status");
      f.append(submit, out);
      f.onsubmit = async (ev) => {
        ev.preventDefault();
        submit.disabled = true;
        try {
          const source = file.files[0];
          if (source.size > 2 * 1024 * 1024)
            throw Error(
              "El archivo supera 2 MB. Divide el extracto antes de importarlo.",
            );
          const content = await source.text(),
            format = f.elements.format.value,
            account = f.elements.account.value;
          const values = { action: "import", format, account, content };
          if (new TextEncoder().encode(JSON.stringify(values)).length > 8192)
            throw Error(
              "El canal admite 8 KB por envío. Divide el extracto en archivos más pequeños conservando la cabecera de cada archivo CSV.",
            );
          const result = await api("personal-finance", values);
          out.textContent = "Importación completada.";
          file.value = "";
        } catch (e) {
          out.textContent = e.message;
        } finally {
          submit.disabled = false;
        }
      };
      importer.append(f);
      grid.append(importer);
    }
    const privacy = card("Privacidad"),
      d = node("details");
    d.append(node("summary", "Eliminar mis finanzas personales"));
    const form = node("form", null, "fi-form"),
      confirm = field(
        form,
        "confirmation",
        "Escribe ELIMINAR MIS FINANZAS PERSONALES para confirmar",
      );
    confirm.required = true;
    const del = node("button", "Eliminar mis datos personales");
    del.type = "submit";
    const feed = node("p");
    feed.setAttribute("role", "status");
    form.append(del, feed);
    d.append(form);
    privacy.append(d);
    form.onsubmit = async (e) => {
      e.preventDefault();
      del.disabled = true;
      try {
        await api("personal-finance", {
          action: "delete_personal",
          confirmation: confirm.value,
        });
        await refresh();
      } catch (e) {
        feed.textContent = e.message;
      } finally {
        del.disabled = false;
      }
    };
    grid.append(privacy);
    view.append(grid);
  }

  function activityChart(data, refresh) {
    const box = card("Ingresos y gastos"),
      periodLabels = {
        day: "Hoy",
        week: "Semana",
        month: "Mes",
        quarter: "Trimestre",
        year: "Año",
        all: "Histórico",
      };
    box.append(
      selector("Periodo de los movimientos", periodLabels, period, (key) => {
        period = key;
        refresh(false);
      }),
    );
    const currency = presentation(data),
      places = data.currencies[currency],
      factor = 10n ** BigInt(places);
    function units(value) {
      const [whole, fraction = ""] = String(value ?? "0").split(".");
      return (
        BigInt(whole) * factor + BigInt(fraction.padEnd(places, "0") || "0")
      );
    }
    function decimal(value) {
      const negative = value < 0n,
        abs = negative ? -value : value;
      return (
        (negative ? "-" : "") +
        String(abs / factor) +
        (places ? "." + String(abs % factor).padStart(places, "0") : "")
      );
    }
    const end = new Date(
      Number(month.slice(0, 4)),
      Number(month.slice(5, 7)),
      0,
    );
    if (localDate(end) > localDate()) end.setTime(new Date().getTime());
    const start = new Date(end);
    if (period === "week") start.setDate(start.getDate() - 6);
    if (period === "month") start.setDate(1);
    if (period === "quarter") {
      start.setDate(1);
      start.setMonth(Math.floor(start.getMonth() / 3) * 3);
    }
    if (period === "year") start.setMonth(0, 1);
    let incoming = 0n,
      expense = 0n;
    for (const entry of data.history || []) {
      if (
        entry.currency !== currency ||
        entry.date > localDate(end) ||
        (period !== "all" && entry.date < localDate(start))
      )
        continue;
      const sign = BigInt(entry.sign ?? 1),
        amount = units(entry.amount) * sign;
      if (entry.kind === "income") incoming += amount;
      else if (entry.kind === "expense") expense += amount;
      expense += units(entry.fee) * sign;
    }
    const max = [incoming, expense, 1n].reduce((a, b) => (a > b ? a : b));
    for (const [label, total] of [
      ["Ingresos", incoming],
      ["Gastos", expense],
    ]) {
      row(box, label, money(decimal(total), currency));
      const bar = node("meter");
      bar.min = 0;
      bar.max = 100;
      bar.value = Number(((total > 0n ? total : 0n) * 10000n) / max) / 100;
      bar.setAttribute("aria-label", label + " en " + currency);
      bar.setAttribute("aria-valuetext", money(decimal(total), currency));
      box.append(bar);
    }
    return box;
  }

  function corrections(data, api, refresh) {
    const box = card("Conciliación y correcciones");
    const options = Object.fromEntries(
      (data.movements || [])
        .filter((m) => m.sign !== -1)
        .map((m) => [
          m.id,
          m.date +
            " · " +
            (m.description || movements[m.kind]) +
            " · " +
            money(m.amount, m.currency),
        ]),
    );
    if (!Object.keys(options).length) {
      box.append(node("p", "Aún no hay movimientos para conciliar.", "muted"));
      return box;
    }
    const f = node("form", null, "fi-form");
    const target = field(
      f,
      "movement",
      "Movimiento registrado",
      "text",
      options,
    );
    const action = field(f, "action", "Acción", "text", {
      reconcile: "Conciliar",
      reverse: "Anular con un asiento de corrección",
    });
    const dates = field(
        f,
        "date",
        "Fecha de corrección",
        "date",
        null,
        localDate(),
      ),
      reason = field(f, "reason", "Motivo de corrección");
    action.onchange = () => {
      for (const inp of [dates, reason]) {
        inp.parentElement.hidden = action.value !== "reverse";
        inp.required = action.value === "reverse";
      }
    };
    action.onchange();
    const submit = node("button", "Aplicar al movimiento");
    submit.type = "submit";
    const status = node("p");
    status.setAttribute("role", "status");
    f.append(submit, status);
    box.append(f);
    f.onsubmit = async (e) => {
      e.preventDefault();
      submit.disabled = true;
      try {
        await api("personal-finance", {
          action: action.value,
          id: target.value,
          movement: target.value,
          date: dates.value,
          reason: reason.value,
          status: "reconciled",
        });
        await refresh();
      } catch (e) {
        status.textContent = e.message;
      } finally {
        submit.disabled = false;
      }
    };
    return box;
  }

  function clear() {
    ++generation;
    pendingExport = null;
    document.querySelectorAll(".fi-print").forEach((x) => x.remove());
    pane = null;
    month = localDate().slice(0, 7);
    selected = "month";
    period = "month";
  }
  function mount(el, route, api, widgets) {
    if (!titles[route]) return false;
    if (pane?.isConnected && pane.dataset.route === route) return true;
    const view = node("div", null, "fi-view");
    view.dataset.route = route;
    pane = view;
    el.replaceChildren(view);
    let data = null;
    const refresh = async (load = true) => {
      const ticket = ++generation;
      if (load) {
        if (!data) view.textContent = "Consultando tus finanzas…";
        try {
          const result = await api("personal-finance?month=" + month);
          if (ticket !== generation || !view.isConnected) return;
          const history = result.movements || [];
          data = {
            ...result,
            history,
            movements: history.filter((m) => m.date.startsWith(month)),
          };
        } catch (e) {
          if (ticket === generation && view.isConnected) {
            view.replaceChildren(
              node("p", e.message),
              button("Reintentar", () => refresh()),
            );
          }
          return;
        }
      }
      if (!data || !view.isConnected) return;
      view.replaceChildren();
      const bar = node("div", null, "fi-period");
      const input = field(bar, "month", "Mes", "month", null, month);
      input.onchange = () => {
        if (/^\d{4}-\d{2}$/.test(input.value)) {
          month = input.value;
          refresh();
        }
      };
      view.append(bar);
      ({ inicio: home, finanzas: finance, asesor: advisor, mas: more })[route](
        view,
        data,
        api,
        refresh,
        widgets,
      );
    };
    refresh();
    return true;
  }
  return { mount, clear, titles, takeExport };
})();
