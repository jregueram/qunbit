"""Local status page regenerated from the ledger, comparison observer and research outputs."""
from datetime import datetime
from html import escape
import json,time
from backend.station import snapshot

REASONS={'distribution_mismatch':'Distribución fuera de tolerancia','mode_unresolved':'Sin separación estadística',
         'not_classical_optimum':'No coincide con el mínimo de coste','accepted':'Supera calidad',
         'no_energy_gain':'Mejora no acreditada','invalid_readout':'Medición inválida'}

def text(x):
    return escape(str(x))

def pct(x):
    return ('%+.2f' % x).replace('.',',')+' %'

def num(x):
    return ('%.2f' % float(x)).replace('.',',')

def table(head,rows):
    return '<div class="scroll"><table><thead><tr>'+''.join('<th>'+text(h)+'</th>' for h in head)+'</tr></thead><tbody>'+''.join(
        '<tr>'+''.join('<td>'+text(cell)+'</td>' for cell in row)+'</tr>' for row in rows)+'</tbody></table></div>'

def comparison(item):
    if not item:
        return '<h2>Sin cambio de decisión acreditado en esta etapa</h2><p>La comparación se publicará al verificar el control sin lectura, el resultado físico, la decisión, la caducidad del ticket y la ausencia de ejecución. El límite cuántico solo puede aplazar una compra.</p>'
    c=item['comparison']
    v=item['verification']
    t=datetime.fromtimestamp(c['at']).astimezone().isoformat(timespec='seconds')
    return f"""<h2>Compra aplazada · {text(c['market'])}</h2><p>{text(t)}</p>"""+table(
        ['Sin lectura física','Con lectura física'],[
            ['Admitir la propuesta de compra','Esperar'],
            [str(c['proposed_qty'])+' unidades','0 unidades autorizadas'],
            ['Objetivo '+pct(c['target_pct']),'Techo '+pct(c['ceiling_pct'])],
            [str(v['gross'])+' '+v['currency']+' brutos','Sin ejecución']])+f"""
           <p>La admisión sin QPU no garantiza que se hubiera ejecutado la orden. Los demás controles y el libro se mantienen fijos en la comparación.</p>
           <p>Huella de la decisión <code>{text(item['decision_sha256'])}</code></p>"""

CAUSES={
    "allocation_unchanged":"La previsión y los costes mantienen la asignación actual",
    "native_stale":"Libro caducado",
    "native_catalog_identity":"Identidad o vigencia del instrumento sin confirmar",
    "native_forecast_wait":"Previsión pendiente",
    "entry_price_deterioration":"Precio deteriorado respecto al cierre",
    "entry_forecast_below_net_cost":"La previsión no cubre los costes y el margen exigido",
    "entry_thin_bid":"El mejor comprador no cubre el lote disponible para vender",
    "entry_stressed_cost":"La previsión no cubre el doble de los costes de ida y vuelta",
    "entry_noise_stop":"La volatilidad previa alcanza el margen hasta el límite de pérdida",
    "entry_guard_unverified":"Faltan datos verificables de costes, volatilidad o profundidad",
    "entry_direction_not_confirmed":"Dirección sin confirmar",
    "entry_exit_depth":"Falta liquidez para salir",
    "entry_initial_liquidation_loss":"La liquidación inmediata rebasaría el límite de pérdida",
    "entry_model_size_below_minimum":"Importe propuesto inferior al mínimo",
    "history_unavailable":"Falta historial",
    "native_rehearsal_fill":"Ejecución simulada",
}

def activity(s):
    a=s.get("actividad")
    if not a:return ""
    last=a.get("ultima_ejecucion")
    end=a.get("ultimo_ciclo")
    elapsed=(datetime.fromisoformat(s["observado"])-datetime.fromisoformat(end)).total_seconds() if end else None
    state=("Motor en pausa" if a["pausa"] else
           "Sin ciclo reciente" if elapsed is None or not 0<=elapsed<=120 else "Motor en marcha")
    message=f'{state} · {a["posiciones"]} posiciones abiertas.'
    if not a["posiciones"]:message+=" No hay inventario para vender."
    detail=""
    if last:
        side="Compra" if last["lado"]=="buy" else "Venta"
        at=datetime.fromisoformat(last["fecha"]).strftime("%d/%m a las %H:%M:%S")
        detail=(f'<p>Última ejecución simulada · {side} de {text(last["cantidad"])} en {text(last["mercado"])}'
                f' el {at}. Importe bruto {text(last["bruto"])} {text(last["moneda"])},'
                f' comisión {text(last["comision"])} {text(last["moneda"])}.</p>')
    rows=[[CAUSES.get(k,k),v] for k,v in a["motivos"].items()]
    causes=table(["Resultado de la evaluación","Casos"],rows) if rows else "<p>Sin evaluaciones recientes.</p>"
    return (f'<section><h2>Actividad de la cartera</h2><p>{text(message)}</p>'+detail+
        f'<p>Principales resultados de los últimos {a["ciclos"]} ciclos. Un mercado puede evaluarse varias veces.</p>'
        +causes+"</section>")

def render(root,s):
    data=snapshot(root)
    paper=data['paper']
    now=datetime.fromisoformat(s['observado'])
    readings=[]
    for r in sorted(s['lecturas'],key=lambda a:a['recibido'],reverse=True):
        at=datetime.fromisoformat(r['recibido']).strftime('%d/%m %H:%M:%S')
        reasons=r.get('motivos') or {r.get('mercado','—'):r.get('calidad','—')}
        for m,reason in reasons.items():
            readings.append([at,r['hardware'],m,'Sí' if r['en_plazo'] else 'No',REASONS.get(reason,reason)])
    trades=[[datetime.fromisoformat(x['fecha']).strftime('%d/%m %H:%M:%S'),x['mercado'],
             'Comprar' if x['lado']=='buy' else 'Vender',x['cantidad'],
             {'pass':'Admitir','wait':'Esperar'}.get(x['decision'],x['decision']),x['referencias']] for x in reversed(s['decisiones'][-12:])]
    f=s.get('filtros') or {}
    stages={'active':'Activo temporalmente','collecting':'Recogiendo observaciones','suspended':'Suspendido','unavailable':'Sin datos'}
    name=f.get('name') or 'Ninguno'
    closed=f.get('closed',0)
    statements=[]
    for path in ('study.json','study2.json'):
        report=json.loads((root/'strategy-study'/'dual'/path).read_text())
        pick=report['selected']
        for stage,label in [('Bitstamp','Bitstamp · 2023–24'),('Coinbase','Coinbase · 2023–24'),('recent','Kraken · 2025–26')]:
            base=report[stage]['base']
            stress=report[stage]['stress']
            statements.append([pick,label,pct(base[pick]['net']),pct(stress[pick]['net']),pct(base[pick]['dd']),pct(base['Mantener']['net'])])
    comparison_html=comparison(s['primera_intervencion'])
    return f"""<!doctype html><html lang="es"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60"><title>Qunbit | Decisiones y estrategias</title>
<style>
*{{box-sizing:border-box}}body{{background:#0a1421;color:#eef6ff;margin:0;font:16px/1.5 'Segoe UI',sans-serif}}main{{max-width:1110px;margin:auto;padding:32px 4% 80px}}
header,.row{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px}}
b,.accent{{color:#56dfc0}}h1{{letter-spacing:-1px;font-size:clamp(30px,4vw,44px);line-height:1.1;margin:24px 0 12px}}h2{{font-size:22px;line-height:1.25;margin:0 0 10px}}p,small,td{{color:#bed0e2}}small,header{{font-size:14px}}p{{max-width:85ch}}section,.tile{{border:1px solid #263b51;border-radius:15px;background:#101f30;padding:22px;margin:14px 0}}
.tile{{flex:1 1 155px;margin:4px 0}}strong{{display:block;font-size:26px;color:#fff}}.focus{{border-left:4px solid #56dfc0}}
.scroll{{overflow-x:auto}}table{{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}}
td,th{{text-align:left;padding:11px 12px 11px 0;border-bottom:1px solid #28384c;white-space:nowrap}}th{{color:#92a9c1;font-weight:500}}td:first-child{{color:#fff}}code{{overflow-wrap:anywhere}}
.progress{{height:6px;background:#27394d;margin-top:9px;border-radius:20px;overflow:hidden}}.progress div{{height:100%;background:#56dfc0}}
@media(max-width:600px){{section,.tile{{padding:14px}}}}
</style>
<main><header><b>QUNBIT　/　ZBOOK</b><span>Cartera simulada · ciclo {text(s['ciclo'])}</span></header>
<h1>Decisiones y estrategias</h1>
<p>Última comprobación del motor · {now.strftime('%d/%m/%Y a las %H:%M:%S %z')}. Esta página local se recarga cada minuto. Si la fecha deja de avanzar, la información puede estar desactualizada.</p>
<div class="row"><div class="tile"><small>Patrimonio estimado</small><strong>{num(paper['equity_usd'])} USD</strong></div>
<div class="tile"><small>Ejecuciones</small><strong>{paper['ledger']['fills']}</strong></div>
<div class="tile"><small>Trabajos con lectura</small><strong>{len(s['lecturas'])}</strong></div>
<div class="tile"><small>Primer cambio por QPU en esta etapa</small><strong class="accent">{'Verificado' if s['primera_intervencion'] else 'Pendiente'}</strong></div></div>
{activity(s)}
<section class="focus">{comparison_html}
<p><small>Archivo independiente del 03/12/2026 · IBM Kingston vetó una propuesta de compra de 458 STONK. El veto no demuestra que la orden hubiera llegado a cruzarse. <a style="color:#80ead1" href="Evidencia-veto-STONK.json">Consultar recibo y límites</a>.</small></p></section>
<section><h2>Decisiones del motor</h2>{table(['Hora local','Mercado','Acción','Unidades propuestas','Dictamen','Referencias QPU'],trades)}
<p>Las referencias cuentan lecturas, incluso si coinciden con el motor. El justificante exige una diferencia efectiva.</p></section>
<section><h2>Resultados físicos recientes</h2>{table(['Recepción','Procesador','Mercado','En plazo','Control'],readings[:16])}</section>
<section><h2>Filtros de entrada en cinco minutos</h2>
<p>{text(stages.get(f.get('state'),'Pendiente de lectura'))}. Filtro activo · {text(name)}. Posiciones cerradas con señales registradas · {closed}.</p>
<div class="row">""" + ''.join(f'<div class="tile">{label}<strong>{f.get(k,0)} / 20 días</strong><div class="progress"><div style="width:{min(f.get(k,0),20)*5}%"></div></div></div>' for k,label in [('training_days','Selección'),('validation_days','Prueba posterior')])+f"""</div>
<p>Solo cuentan días completos con cierres evaluables. El filtro puede aplazar nuevas entradas durante siete días si supera los controles. No modifica las ventas de protección.</p></section>
<section><h2>Pruebas históricas diarias</h2>{table(['Estrategia','Periodo y plaza','Neto','Estrés','Caída máx.','Mantener'],statements)}
<p>Los modelos históricos no superaron el criterio completo. El coste simulado por lado es del 0,9 %, y del 1,4 % en estrés. El periodo reciente ya era conocido y sirve de diagnóstico. Las dos plazas comparten las fechas de prueba.</p></section>
<small>Cifras de simulación. Las pruebas no garantizan rendimientos futuros.</small></main></html>"""

def publish(out,root,s):
    path=out/'Seguimiento-Qunbit.html'
    tmp=path.with_suffix('.tmp')
    tmp.write_text(render(root,s),encoding='utf8')
    tmp.replace(path)