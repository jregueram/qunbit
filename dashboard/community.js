"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const memberMenu = document.querySelector(".member-menu");
  const dollars = new Intl.NumberFormat("es-ES", {style:"currency", currency:"USD",currencyDisplay:"code"});
  const francs={format(value){
    const rate=member?.display_reference?.legacy_unit_to_usd;
    return value!=null && Number.isFinite(Number(value)) && Number.isFinite(rate) && rate>0
      ? dollars.format(Number(value)*rate) : "No disponible";
  }};
  const display=(item,field)=>{
    if(item?.reference==="USD")return item[field+"_usd"]==null?"No disponible":dollars.format(Number(item[field+"_usd"]));
    return francs.format(item?.[field+"_chf"]);
  };
  const percent = new Intl.NumberFormat("es-ES", {minimumFractionDigits:2, maximumFractionDigits:2, signDisplay:"exceptZero"});
  const date = new Intl.DateTimeFormat("es-ES", {dateStyle:"short", timeStyle:"short"});
  const message = (id, value) => { $(id).textContent = value; };
  const when = iso => date.format(new Date(iso));
  const id = () => crypto.randomUUID();
  let member, ranking, feed, nickname = "", registering = false, generation = 0;
  let prepared, postKey, allocationKey, fileGeneration = 0;

  function node(tag, value, className) {
    const element = document.createElement(tag);
    if (value !== undefined) element.textContent = value;
    if (className) element.className = className;
    return element;
  }
  async function api(route, body) {
    let response;
    try {
      response = await fetch("/api/community/" + route, {
        method: body === undefined ? "GET" : "POST", cache:"no-store", credentials:"same-origin",
        headers: body === undefined ? {} : {"Content-Type":"application/json"},
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(20000)
      });
    } catch { throw Error("No se pudo conectar. Comprueba tu conexión y vuelve a intentar."); }
    let result;
    try { result = await response.json(); } catch { throw Error("El servidor todavía no está disponible."); }
    if (!response.ok) {
      const error = Error(result.error || "La solicitud no se ha completado.");
      error.status = response.status;
      if (error.status === 401 && member && !["login","register"].includes(route)) showGate();
      throw error;
    }
    return result;
  }
  async function action(button, feedback, operation) {
    if (button.disabled) return;
    button.disabled = true;
    message(feedback,"");
    try { await operation(); } catch (error) {
      message(member || feedback === "access-feedback" ? feedback : "access-feedback", error.message);
    } finally { button.disabled = false; }
  }
  function mode(create) {
    registering = create;
    $("mode-login").setAttribute("aria-pressed", String(!create));
    $("mode-register").setAttribute("aria-pressed", String(create));
    $("nickname-field").hidden = !create;
    $("member-nick").required = create;
    $("member-pass").minLength = create ? 12 : 1;
    $("member-pass").autocomplete = create ? "new-password" : "current-password";
    message("access-heading",create ? "Crea tu perfil de inversor" : "Accede a tu perfil");
    message("enter",create ? "Crear mi perfil" : "Entrar en la comunidad");
    message("access-feedback","");
  }
  function resetComposer() {
    fileGeneration++;
    prepared = null; postKey = null;
    $("composer").reset();
    $("photo-preview").removeAttribute("src");
    $("photo-preview").hidden = true;
    $("composer").hidden = true;
    $("new-post").setAttribute("aria-expanded","false");
    message("post-feedback","");
  }
  function showGate() {
    generation++;
    member = ranking = feed = null; nickname = ""; allocationKey = null;
    for (const field of ["posts","board","leaders","fills"]) $(field).replaceChildren();
    $("member-form").reset(); $("allocation-form").reset(); $("filter-form").reset(); resetComposer();
    $("gate").hidden = false; $("space").hidden = memberMenu.hidden = true;
    mode(false);
  }
  function authenticate(profile) {
    member = profile;
    $("member-pass").value = "";
    $("gate").hidden = true; $("space").hidden = memberMenu.hidden = false;
    message("menu-member","@" + member.nickname);
    message("global-feedback","");
    tab(location.hash === "#liga");
  }
  function tab(league) {
    $("show-feed").setAttribute("aria-pressed",String(!league));
    $("show-league").setAttribute("aria-pressed",String(league));
    $("feed-page").hidden = league; $("league-page").hidden = !league;
  }
  function navigate(league) {
    location.hash = league ? "liga" : "publicaciones";
    tab(league);
  }
  function author(alias) {
    const name = node("button","@" + alias,"author");
    name.type = "button";
    name.title = "Ver publicaciones de @" + alias;
    name.addEventListener("click",() => filter(alias));
    return name;
  }
  function filter(value) {
    const clean = value.trim().replace(/^@/,"").toLowerCase();
    if (clean && !/^[a-z0-9][a-z0-9_]{2,31}$/.test(clean)) {
      message("global-feedback","Introduce un alias de 3 a 32 caracteres."); return;
    }
    nickname = clean;
    $("filter-nick").value = clean ? "@" + clean : "";
    $("clear-filter").hidden = !clean;
    navigate(false);
    refresh();
  }
  function returnCell(value) {
    return node("span",value == null ? "—" : percent.format(value) + " %",value > 0 ? "positive" : value < 0 ? "negative" : "");
  }
  function drawFeed() {
    const box = $("posts"); box.replaceChildren();
    if (!feed.items.length) {
      box.append(node("p",nickname ? "Todavía no hay publicaciones de @" + nickname + "." : "Todavía no hay publicaciones. Puedes compartir la primera foto.","empty")); return;
    }
    for (const item of feed.items) {
      const article = node("article",undefined,"post");
      const head = node("header",undefined,"post-head");
      const avatar = node("span",item.nickname.slice(0,1),"avatar");
      avatar.setAttribute("aria-hidden","true");
      const at = node("time",when(item.at)); at.dateTime = item.at;
      head.append(avatar,author(item.nickname),at);
      const photo = node("img",undefined,"post-photo");
      photo.src = item.image_url; photo.loading = "lazy"; photo.alt = "Imagen de la publicación de @" + item.nickname;
      const like = node("button",undefined,"like"); like.type = "button";
      function reflect() {
        like.textContent = (item.liked ? "♥ " : "♡ ") + "Me gusta · " + item.likes;
        like.setAttribute("aria-pressed",String(item.liked));
      }
      reflect();
      like.addEventListener("click",() => action(like,"global-feedback",async () => {
        const result = await api("like",{post_id:item.id,liked:!item.liked});
        item.liked = result.liked; item.likes = result.likes; reflect();
      }));
      article.append(head,photo,node("p",item.text,"post-copy"),like); box.append(article);
    }
  }
  function drawLeague() {
    message("participants",ranking.participants + (ranking.participants === 1 ? " participante" : " participantes"));
    message("rules",ranking.rules);
    const price = ranking.source && ranking.asof ? ranking.source + " · " + when(ranking.asof) : "Esperando el primer libro público";
    message("price-source",price + (ranking.status === "stale" ? " · Última valoración disponible, cotización caducada" : ""));
    const board = $("board"), leaders = $("leaders");
    board.replaceChildren(); leaders.replaceChildren();
    ranking.items.forEach((investor,index) => {
      const row = node("tr");
      row.dataset.self = String(investor.nickname === member.nickname);
      const name = node("td"), result = node("td");
      name.append(author(investor.nickname)); result.append(returnCell(investor.return_pct));
      row.append(node("td",index + 1),name,node("td",display(investor,"equity")),result);
      board.append(row);
      if (index < 3) {
        const entry = node("li"); entry.append(node("span",index + 1),author(investor.nickname),returnCell(investor.return_pct)); leaders.append(entry);
      }
    });
    const own = ranking.items.find(item => item.nickname === member.nickname);
    message("summary-equity",own ? display(own,"equity") : display(member,"cash") + " en efectivo");
    message("summary-profit",own?.return_pct != null ? percent.format(own.return_pct) + " % desde el alta" : "Capital histórico · equivalente USD");
    message("own-cash",display(member,"cash") + " en efectivo");
    message("own-holdings",member.asset ? member.units + " " + member.asset + " en cartera" : "Cartera íntegramente en efectivo");
    const fills = $("fills"); fills.replaceChildren();
    if (!member.trades.length) fills.append(node("p","Todavía no has realizado operaciones en la liga.","empty"));
    else {
      const list = node("ul");
      for (const trade of member.trades) {
        const item = node("li", (trade.side === "buy" ? "Compra" : "Venta") + " · " + trade.quantity + " " + trade.asset + " · " + (member.reference==="USD" ? dollars.format(Number(trade.gross_usd)) : francs.format(trade.gross_chf)));
        item.append(node("small",when(trade.at) + " · Comisión " + (member.reference==="USD" ? dollars.format(Number(trade.fee_usd)) : francs.format(trade.fee_chf)+" (equiv.)")));
        list.append(item);
      }
      fills.append(list);
    }
  }
  async function refresh() {
    if (!member) return;
    const revision = ++generation;
    try {
      const records = await Promise.all([api("me"),api("ranking"),api("feed" + (nickname ? "?nickname=" + nickname : ""))]);
      if (revision !== generation) return;
      [member,ranking,feed] = records;
      message("global-feedback",""); drawFeed(); drawLeague();
    } catch (error) {
      if (revision === generation || !member) message(member ? "global-feedback" : "access-feedback",error.message);
    }
  }
  async function preparePhoto(file) {
    if (file.size > 24 * 1024 * 1024) throw Error("Elige una imagen de hasta 24 MiB.");
    if (file.type && !["image/jpeg","image/png","image/webp"].includes(file.type)) throw Error("Elige una foto JPEG, PNG o WebP.");
    const source = await new Promise((resolve,reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(Error("No se pudo leer el archivo seleccionado."));
      reader.readAsDataURL(file);
    });
    const image = new Image(); image.src = source;
    try { await image.decode(); } catch { throw Error("No se pudo abrir la imagen."); }
    const canvas = document.createElement("canvas");
    for (const edge of [1080,768,480]) {
      const scale = Math.min(1,edge/Math.max(image.naturalWidth,image.naturalHeight));
      canvas.width = Math.max(1,Math.round(image.naturalWidth*scale));
      canvas.height = Math.max(1,Math.round(image.naturalHeight*scale));
      const context = canvas.getContext("2d",{alpha:false});
      context.fillStyle = "#fff"; context.fillRect(0,0,canvas.width,canvas.height);
      context.drawImage(image,0,0,canvas.width,canvas.height);
      const encoded = canvas.toDataURL("image/jpeg",.78);
      if (encoded.length <= Math.floor(256 * 1024 / 3) * 4) return encoded;
    }
    throw Error("La foto es demasiado grande para publicarla.");
  }
  $("mode-login").onclick = () => mode(false);
  $("mode-register").onclick = () => mode(true);
  $("member-form").onsubmit = event => {
    event.preventDefault();
    action($("enter"),"access-feedback",async () => {
      const body = {email:$("member-email").value.trim(),password:$("member-pass").value,remember:$("member-remember").checked};
      if (registering) {
        body.nickname = $("member-nick").value.trim().toLowerCase();
        if (!/^@?[a-z0-9][a-z0-9_]{2,31}$/.test(body.nickname)) throw Error("Elige un alias válido de 3 a 32 caracteres.");
      }
      authenticate(await api(registering ? "register" : "login",body));
      await refresh();
    });
  };
  $("leave").onclick = () => action($("leave"),"global-feedback",async () => { await api("logout",{}); showGate(); });
  $("show-feed").onclick = () => navigate(false);
  $("show-league").onclick = $("open-league").onclick = () => navigate(true);
  addEventListener("hashchange",() => { if (member) tab(location.hash === "#liga"); });
  $("refresh").onclick = () => action($("refresh"),"global-feedback",refresh);
  $("filter-form").onsubmit = event => { event.preventDefault(); filter($("filter-nick").value); };
  $("clear-filter").onclick = () => filter("");
  $("new-post").onclick = () => {
    if (!$("composer").hidden) { resetComposer(); return; }
    $("composer").hidden = false; $("new-post").setAttribute("aria-expanded","true"); $("story").focus();
  };
  $("cancel-post").onclick = resetComposer;
  $("story").oninput = () => { postKey = null; };
  $("upload").onchange = async () => {
    const revision = ++fileGeneration;
    const [file] = $("upload").files;
    postKey = null; prepared = null;
    $("photo-preview").hidden = true; message("post-feedback","");
    if (!file) return;
    message("post-feedback","Preparando la fotografía…");
    try {
      const result = await preparePhoto(file);
      if (revision !== fileGeneration) return;
      prepared = result;
      $("photo-preview").src = result; $("photo-preview").hidden = false; message("post-feedback","");
    } catch (error) { if (revision === fileGeneration) message("post-feedback",error.message); }
  };
  $("composer").onsubmit = event => {
    event.preventDefault(); action($("publish"),"post-feedback",async () => {
      if (!prepared) throw Error("Espera a que aparezca la vista previa de la fotografía.");
      postKey ||= id();
      await api("post",{text:$("story").value.trim(),image_base64:prepared.split(",")[1],request_id:postKey});
      resetComposer(); nickname = ""; $("filter-nick").value = ""; $("clear-filter").hidden = true;
      await refresh();
    });
  };
  $("allocation-form").oninput = () => { allocationKey = null; };
  $("allocation-form").onsubmit = event => {
    event.preventDefault(); action($("allocate"),"allocation-feedback",async () => {
      allocationKey ||= id();
      await api("allocation",{asset:$("asset").value,percent:Number($("allocation-percent").value),request_id:allocationKey});
      allocationKey = null; message("allocation-feedback","Asignación registrada en tu cartera de liga.");
      await refresh();
    });
  };
  mode(false);
  api("me").then(profile => { authenticate(profile); return refresh(); }).catch(error => {
    if (error.status !== 401) message("access-feedback",error.message);
  });
})();
