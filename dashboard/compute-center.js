"use strict";
const $=id=>document.getElementById(id);
async function api(action,body){
  const r=await fetch("/api/cluster/"+action,{method:body?"POST":"GET",credentials:"same-origin",cache:"no-store",
    headers:body?{"Content-Type":"application/json"}:{},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(10000)});
  const x=await r.json();
  if(!r.ok)throw Error(x.error||"Acceso no disponible");
  return x;
}
const fmt=(x,n=2)=>Number.isFinite(x)?x.toLocaleString("es-ES",{maximumFractionDigits:n}):"—";
function renderLab(d) {
  const section=$("learning");
  const expanded=!!section.querySelector("details[open]");
  section.replaceChildren();
  if(!d.at){line(section,"Recopilando métricas del ZBook…");return;}
  function card(title){
    const box=document.createElement("article"),h=document.createElement("h3");
    box.className="member-card";h.textContent=title;box.append(h);section.append(box);
    return value=>line(box,value);
  }
  const s=d.system||{},r=d.router||{},p=s.paper||{},f=d.features||{},study=d.study||{};
  const cpu=card("ZBook · recursos locales");
  cpu(fmt(s.threads)+" hilos · CPU "+fmt(s.cpu_pct)+" % · "+fmt(s.free_mib)+" de "+fmt(s.ram_mib)+" MiB libres");
  cpu((s.gpu||"GPU sin lectura")+" · "+fmt(s.gpu_pct)+" % · "+fmt(s.temperature)+" °C");
  cpu("VRAM "+fmt(s.used_mib)+" / "+fmt(s.vram_mib)+" MiB · NPU "+fmt(s.npu_load)+" %");
  cpu("Potencia GPU "+fmt(s.gpu_w??r.hardware?.gpu?.watts)+" W · energía "+fmt(s.energy_kwh)+" kWh");
  cpu("El guion indica medición no disponible.");
  const roles=card("Especialistas y modelos");
  roles(fmt(s.active_roles)+" roles · "+fmt(s.completed_24h)+" respuestas completadas en 24 h");
  roles("Mediana "+fmt(r.latency_median_s)+" s · P95 "+fmt(r.latency_p95_s)+" s · "+fmt(r.tokens_s)+" tokens/s");
  roles("En memoria · "+([...new Set([...(s.ollama||[]),...(Array.isArray(r.loaded)?r.loaded:[])].map(x=>typeof x==="string"?x:x.model).filter(Boolean))].join(", ")||"sin muestra reciente"));
  for(const m of (r.models||[]).slice(0,8))roles(m.model+" · "+m.backend+" · "+fmt(m.tokens_s)+" tokens/s · "+fmt(m.n)+" muestras");
  roles(fmt(r.routed)+" lotes enrutados · "+fmt(r.alternate)+" alternativos · "+fmt(r.cache_hits)+" aciertos de caché · "+fmt(r.late)+" fuera de plazo");
  const detail=document.createElement("details"),title=document.createElement("summary");
  title.textContent="Comprobaciones e influencia por especialista";
  detail.append(title);detail.open=expanded;
  line(detail,"El primer cociente mide respuestas verificadas. La comparación económica retira un único ajuste del comité y mantiene los vetos.");
  for(const [id,role] of Object.entries(r.roles||{})){
    const stats=Object.entries(role.shadow_15m||{}).map(([ccy,c])=>ccy+" · "+fmt(c.changed)+" cambios en "+fmt(c.eligible)+" pares · media por cambio "+fmt(c.mean_contribution,5));
    line(detail,"Rol "+id+" · "+fmt(role.correct)+"/"+fmt(role.total)+" · "+(stats.join(" / ")||"sin resultados maduros"));
  }
  section.lastElementChild.append(detail);
  const pred=card("Predicción · últimas 12.000 filas");
  for(const h of (s.recent||[]))pred(h.minutes+" min · "+fmt(h.priced)+" / "+fmt(h.n)+" maduras · MAE "+fmt(h.mae_pp,4)+" pp");
  pred("Estudio BTC/USD · "+fmt(study.samples)+" reservas · "+fmt(study.priced)+" valoradas");
  pred("Reservas omitidas "+fmt(study.missed_slots)+" · siguiente "+(study.next_slot?new Date(study.next_slot*1000).toLocaleTimeString():"—"));
  for(const [model,v] of Object.entries(study.metrics||{}))if(Number.isFinite(v?.brier))pred(model+" · Brier "+fmt(v.brier,5));
  const pairs=card("Contrafactuales · 15 minutos");
  for(const [ccy,a] of Object.entries(d.pairs?.lanes||{})){
    pairs(ccy+" · "+fmt(a.priced)+" de "+fmt(a.matured)+" valorados · "+fmt(a.coverage_pct)+" % · "+fmt(a.pending)+" pendientes");
    pairs(fmt(a.complete_six)+" casos con seis alternativas y lectura física válida");
    const names={classic:"Clásico",committee:"Comité",classic_ml:"Clásico + aprendizaje",classic_qpu:"Clásico + QPU",hybrid:"Híbrido",cash:"Efectivo"};
    for(const [k,v] of Object.entries(a.models||{}))if(v.pairs)pairs((names[k]||k)+" · neto "+fmt(v.pnl,4)+" · diferencia con el clásico "+fmt(v.delta_classic,4)+" "+ccy+" · "+v.pairs+" pares");
  }
  pairs("Tickets independientes en sombra. No se suman al saldo.");
  if(d.feed23?.version){
    const w=d.feed23;
    pairs("Libros públicos de investigación desde el arranque · "+fmt(w.returned)+" recibidos en "+fmt(w.batches)+" tandas · "+fmt(w.opened)+" conexiones abiertas · "+fmt(w.reused)+" reutilizaciones");
    pairs(fmt(w.deferred)+" peticiones aplazadas · "+fmt(w.errors)+" errores de transporte. Cada estrategia comprueba además la hora y la liquidez.");
  }
  const trials=d.pairs?.challenges;
  if(trials){
    const show=card("Señales de entrada en sombra · 15 min");
    show("Hasta "+fmt(trials.limit)+" casos maduros recientes en 24 h. Lotes independientes de hasta 10 unidades, con comisiones y deslizamiento, sin cambio de divisa ni coste de cómputo.");
    const names={momentum:"Impulso",liquid:"Impulso con liquidez y sin saltos",trend:"Filtro y tendencia 6/24",breakout:"Filtro y ruptura de 20 velas",pullback:"Retroceso con liquidez y sin saltos",cash:"Efectivo"};
    if(!Object.keys(trials.lanes).length)show("A la espera de desenlaces del nuevo estudio.");
    for(const [ccy,lane] of Object.entries(trials.lanes)){
      show(ccy+" · "+fmt(lane.priced)+" de "+fmt(lane.mature)+" casos valorados");
      for(const [k,m] of Object.entries(lane.models))show((names[k]||k)+" · "+fmt(m.net,4)+" "+ccy+" · "+fmt(m.wins)+" de "+fmt(m.trades)+" con beneficio");
    }
    if(trials.invalid)show("Registros no verificables excluidos · "+fmt(trials.invalid));
  }
  const study19=d.experiment19;
  if(study19?.at){
    const paper=card("Laboratorio USD · carteras independientes");
    paper("Última muestra "+new Date(study19.at*1000).toLocaleString("es-ES")+" · "+fmt(study19.windows)+" intervalos · "+fmt(study19.signals)+" series válidas · "+fmt(study19.observed)+" libros posteriores");
    const labels={trend:"A · Tendencia",fast:"B · Estocástico rápido",slow:"B · Estocástico lento",stochrsi:"B · StochRSI",range:"C · Rango",breakout:"D · Ruptura",rotation:"E · Rotación",regime:"F · Régimen",passive:"BTC pasivo",cash:"Efectivo",momentum:"Impulso"};
    for(const [key,row] of Object.entries(study19.development||{})){
      const arm=key.split("/")[1];
      paper((labels[arm]||arm)+" · "+(row.nav===null?"sin precio":fmt(Number(row.nav))+" USD")+" · "+fmt(row.closed)+" cierres"+(row.paused?" · entradas pausadas":""));
    }
    paper("Desarrollo en sombra. Sin órdenes en la cartera. Primera evaluación fuera de muestra el "+new Date(study19.next_review*1000).toLocaleDateString("es-ES")+".");
  }
  if(d.mobile21?.version){
    const m=d.mobile21,show=card("Históricos utilizados · últimos 5 min");
    show(fmt(m.consumed_5m)+" de Android · "+fmt(m.local?.consumed_5m)+" del ZBook");
    for(const row of m.devices||[])show(row.name+" · "+fmt(row.consumed_5m)+" utilizados · "+fmt(row.derived_5m)+" estudios de régimen enviados a la cola");
    show("En 24 h · "+fmt(m.consumed_24h)+" históricos de Android verificados y utilizados. Los estudios en cola aún requieren validación.");
  }
  if(d.osc24?.version||d.tape24?.at){
    const o=d.osc24,t=d.tape24,show=card("Medias, osciladores y flujo público");
    if(o?.bar){
      show("KAMA · MFI con Williams %R · CCI · "+fmt(o.ticks)+" ventanas de 5 minutos");
      show("Última barra "+new Date(o.bar*1000).toLocaleString("es-ES")+" · "+fmt(o.valid)+" señales evaluadas · "+fmt(o.buys)+" de compra · "+fmt(o.exits)+" de salida");
    }else show("Esperando cuatro series de velas cerradas para los osciladores.");
    if(t?.at){
      show("Especialista BTC/USD · Kraken · "+new Date(t.at*1000).toLocaleTimeString("es-ES")+" · "+fmt(t.trades)+" ejecuciones públicas en la última muestra");
      show(fmt(t.n)+" pronósticos evaluados · "+fmt(t.counts?.waiting||0)+" pendientes · "+fmt((t.counts?.missing||0)+(t.counts?.unavailable||0))+" sin evidencia");
      if(t.n)show("Error de Brier "+fmt(t.brier,5)+" · frecuencia histórica "+fmt(t.baseline_brier,5)+" · menor es mejor");
    }
    show("Investigación sin órdenes. Las observaciones se solapan y no se suman como beneficios.");
  }
  if(d.flow24?.at){
    const u=d.flow24,show=card("Señales intradía · simulación en USDT");
    const names={momentum:"Impulso",stair:"Escalera",shock:"Rebote tras choque",cash:"Efectivo"};
    show(fmt(u.ticks)+" lecturas · última "+new Date(u.at*1000).toLocaleString("es-ES")+" · "+fmt(Number(u.initial))+" USDT iniciales por cartera");
    for(const [key,row] of Object.entries(u.wallets||{})){
      const [mode,arm]=key.split("/");
      const marked=row.nav===null?"sin precio":fmt(Number(row.nav))+" USDT";
      show((names[arm]||arm)+(mode==="stress"?" · costes dobles":"")+" · "+marked+" · "+fmt(row.closed)+" cierres · neto realizado "+fmt(Number(row.realized))+" USDT"+(row.held?" · abierta":"")+(row.paused?" · entradas pausadas":""));
    }
    show("Se comparan escenarios separados. Sin cambio a USD ni efecto sobre la cartera principal.");
    const s=d.share24;
    if(s?.bundles!=null)show(fmt(s.bundles)+" tandas compartidas · "+fmt(s.matched)+" valoraciones adicionales a 15 min · cambio USDT/USD válido en "+fmt(s.fx_returned)+" de "+fmt(s.fx_calls)+" solicitudes por conexión compartida");
    if(s?.fx_updates!=null)show("USDT/USD por conexión compartida · "+fmt(s.fx_updates)+" recuperadas con actualizaciones verificadas · "+fmt(s.fx_clock)+" con espera de reloj · "+fmt(s.fx_absent)+" sin precio válido · "+fmt(s.fx_deferred)+" aplazadas · "+fmt(s.fx_errors)+" con error");
  }
  if(d.selection21?.at){
    const u=d.selection21,show=card("Selección de activos · simulación en USD");
    const names={classic:"Impulso",continuation:"Continuación",rebound:"Recuperación",cash:"Efectivo"};
    show(fmt(u.windows)+" lecturas · última "+new Date(u.at*1000).toLocaleString("es-ES")+" · capital inicial por regla 92,23 USD");
    for(const [key,row] of Object.entries(u.wallets||{})){
      const [scenario,arm]=key.split("/");
      show((names[arm]||arm)+(scenario==="stress"?" · costes dobles":"")+" · "+(row.nav===null?"sin precio de salida":fmt(Number(row.nav))+" USD")+" · "+fmt(row.closed)+" cierres"+(row.held?" · posición abierta":"")+(row.paused?" · entradas pausadas":""));
    }
    show("Las carteras se valoran por separado con precios posteriores. Sin efecto en el saldo paper.");
  }
  if(d.limit22?.at){
    const t=d.limit22,show=card("Entrada limitada e inmediata · ensayo USD");
    show("Última lectura "+new Date(t.at*1000).toLocaleString("es-ES")+" · simulaciones de 100 USD por regla. Sin órdenes en el motor.");
    const arms={trend:"Tendencia",fast:"Estocástico rápido",slow:"Estocástico lento",stochrsi:"StochRSI",range:"Rango",breakout:"Ruptura",rotation:"Rotación",regime:"Régimen",momentum:"Impulso",passive:"BTC protegido",cash:"Efectivo"};
    for(const mode of ["normal","stress"]){
      show((mode==="normal"?"Costes ordinarios":"Costes dobles")+" · limitada / inmediata · patrimonio y cierres");
      const value=row=>!row?"—":row.unknown?"indeterminada":row.pending?"reservada":row.nav===null?"sin precio":fmt(Number(row.nav))+" USD ("+fmt(row.closed)+")"+(row.held?" abierta":"")+(row.paused?" pausada":"");
      for(const [key,label] of Object.entries(arms))show(label+" · "+value(t.wallets?.[mode+"/maker/"+key])+" / "+value(t.wallets?.[mode+"/taker/"+key]));
    }
    show("El volumen público bajo el límite es una aproximación. La prioridad en la cola no se conoce.");
  }
  const econ=card("Cartera paper · campaña actual");
  if(p.guard19){
    const g=p.guard19;
    econ("Desde el inicio del estudio · "+new Date(g.since*1000).toLocaleString("es-ES")+" · saldo de partida "+fmt(Number(g.initial_cash))+" USD");
    econ(fmt(g.closed)+" cierres automáticos · "+fmt(g.wins)+" positivos · neto realizado "+fmt(g.net_usd,4)+" USD");
    econ(g.recovered?"Saldo de campaña recuperado con tres o más cierres positivos. Rentabilidad futura sin acreditar.":"Pendiente de superar "+fmt(Number(g.campaign_start))+" USD en efectivo sin posiciones, con neto nuevo positivo y tres cierres ganadores.");
  }
  econ(fmt(p.closed)+" cierres · "+fmt(p.wins)+" positivos · neto "+fmt(p.net_usd)+" USD");
  econ("Efectivo "+fmt(Number(p.cash_usd))+" USD · "+fmt(p.positions)+" posiciones");
  econ("Caída entre cierres "+fmt(p.drawdown_closed_usd)+" USD · factor de beneficio "+fmt(p.profit_factor));
  econ("Sharpe "+fmt(p.sharpe_per_episode)+" · Sortino "+fmt(p.sortino_per_episode)+" por operación, sin anualizar");
  econ("Coste eléctrico sin cuantificar. El neto incluye costes de negociación y cambio.");
  const lab=card("Investigación distribuida");
  lab("Últimos "+d.window+" resultados procesados · "+new Date(d.at*1000).toLocaleTimeString());
  const names={grid_stress:"Estrés histórico",paired:"Comparación pareada",regime:"Régimen y validación temporal",analogue_features:"Patrones históricos",news_concentration:"Concentración de noticias",return_distribution:"Distribución de retornos"};
  for(const [key,x] of Object.entries(f))lab((names[key]||key)+" · "+fmt(x.remote)+" remotos de "+fmt(x.samples));
  if(f.regime?.test)lab("Reducción del error frente a cero en validación histórica · "+fmt(f.regime.gain_ae_bp/f.regime.test,3)+" pb por muestra");
}
let busy=false;
function line(box,value){const p=document.createElement("p");p.textContent=value;box.append(p);}
async function refresh(){
  if(busy)return;busy=true;
  try{
    const s=await api("status");
    $("state").textContent="Motor conectado · ZBook autónomo · "+new Date(s.server_time*1000).toLocaleTimeString();
    $("summary").textContent=(s.queue.queued||0)+" trabajos pendientes · "+(s.queue.running||0)+" reservados · "+s.local_verified_24h+" resultados locales en 24 h";
    $("nodes").replaceChildren();
    renderLab(s.intelligence||{});
    for(const d of s.nodes){
      const card=document.createElement("article");card.className="member-card";
      const h=document.createElement("h3");h.textContent=d.label;card.append(h);
      line(card,(d.online?"Conexión confirmada":"Sin conexión reciente")+" · "+d.profile+" · "+d.state);
      const c=d.capacity||{};
      line(card,(c.threads??"—")+" hilos · "+(c.free_mib??"—")+" MiB libres · "+(c.cpu_pct??"—")+" % CPU · "+(c.temp_c==null?"sensor no disponible":c.temp_c+" °C"));
      if(c.rtt_ms!=null)line(card,"Ida y vuelta al motor: "+c.rtt_ms+" ms · último lote: "+(c.last_batch_jobs??"—")+" trabajos / "+(c.last_batch_ms??"—")+" ms");
      line(card,"Slots asignados: "+(d.online?d.slots:0)+" · resultados verificados 24h: "+d.verified_24h);
      line(card,fmt(d.accepted)+" aceptados · "+fmt(d.rejected)+" rechazos únicos · "+fmt(d.consumed)+" usados en estudios");
      line(card,fmt(d.accepted_1h)+" aceptados en la última hora · "+fmt(d.cpu_seconds,3)+" s de CPU medidos en "+fmt(d.measured)+" trabajos");
      line(card,(c.plugged===true?"Corriente":c.plugged===false?"Batería "+fmt(c.battery_pct)+" %":"Alimentación desconocida")+" · "+(c.interactive?"prioridad al usuario":"capacidad adaptativa")+" · "+(c.os||"cliente anterior"));
      line(card,fmt(c.physical)+" núcleos · "+fmt(c.ram_mib)+" MiB instalados · protocolo "+(c.protocol||1));
      line(card,"Último contacto: "+new Date(d.seen*1000).toLocaleString());
      if(d.state!=="revoked"){
        for(const [action,name] of [[d.state==="paused"?"resume":"pause",d.state==="paused"?"Reanudar":"Pausar"],["revoke","Revocar"]]){
          const b=document.createElement("button");b.className="quiet";b.textContent=name;
          b.onclick=async()=>{if(action==="revoke"&&!confirm("¿Revocar este nodo?"))return;try{await api("control",{id:d.id,action});await refresh();}catch(e){$("state").textContent=e.message;}};
          card.append(b);
        }
      }
      $("nodes").append(card);
    }
    if(!s.nodes.length)$("nodes").textContent="Todavía no hay nodos dedicados registrados.";
    const q=s.quant_research||{};
    $("quant-summary").textContent=q.protocol?((q.completed||0)+" lotes terminados · "+(q.remote||0)+" remotos · "+(q.candidates||0)+" combinaciones evaluadas · "+(q.qualified||0)+" candidatos con filtro histórico · "+(q.queued||0)+" pendientes"):"Esperando resultados de investigación.";
    $("quant-studies").replaceChildren();
    for(const f of (q.forward||[])){
      const box=document.createElement("p");
      box.textContent="Prospectivo aislado · "+f.symbol+" · "+f.family+" · "+f.minutes+" min · "+f.bars+" barras posteriores · "+f.closed_trades+" cierres · "+Number(f.liquidation_usd).toFixed(2)+" USD simulados · "+f.status;
      $("quant-studies").append(box);
    }
    for(const t of (q.studies||[])){
      const box=document.createElement("p");
      box.textContent=t.symbol+" · "+t.minutes+" min · "+t.family+" · "+t.worker+" · "+(t.qualified?"cualificado históricamente":"no cualificado")+" · estrés fuera de muestra: "+t.test_stress_bp.map(x=>(x/100).toFixed(2)+"%").join(" / ");
      $("quant-studies").append(box);
    }
  }catch(e){$("state").textContent="Sin confirmación del motor: "+e.message;$("nodes").replaceChildren();$("learning").replaceChildren();}
  finally{busy=false;}
}
$("refresh").onclick=refresh;
$("pair").onclick=async()=>{try{const r=await api("pair",{profile:$("profile").value});$("pair-code").textContent=r.code;$("pair-result").textContent="Código válido durante "+r.expires_in+" segundos.";const issued=r.code;setTimeout(()=>{if($("pair-code").textContent===issued){$("pair-code").textContent="";$("pair-result").textContent="Código caducado.";}},r.expires_in*1000);}catch(e){$("pair-result").textContent=e.message;}};
refresh();setInterval(()=>{if(!document.hidden)refresh();},5000);