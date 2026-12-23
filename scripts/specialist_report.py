"""Reconcile the private specialist channel, UI and signed-in compute telemetry locally."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agents import review_bus as bus, role_advisory
from agents.catalog import CATALOG
from backend import compute_team as team, qwen_peer
from scripts import specialist_kernel as kernel
from scripts.verify_role_coverage import audit, _specialist_reports


def stamp(t):
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


def row_name(d):
    if d["family"]=="hp": return "ZBook"
    if d["family"]=="cluster": return d["name"]
    return d["name"].split(" · ")[0]


def reconcile(root,owner,at):
    data=team.snapshot(root,owner,qwen_peer.compute_share(root,owner,at),at)
    assert not data["omitted_devices"] and all(data["sources"].values())
    total=data["totals_5m"]["tasks"]
    assert total==sum(data["kinds_5m"].values())
    assert total==sum(d["window_5m"]["tasks"] for d in data["devices"])+data["unattributed_5m"]["tasks"]
    return data


def report(root,base,output,capture):
    now=time.time()
    with closing(team._read(root/"qwen-devices.sqlite3")) as d:
        owners=d.execute("SELECT DISTINCT owner FROM devices").fetchall()
        if len(owners)!=1:raise ValueError("Se requiere una sola cuenta de cómputo para este informe")
        owner=owners[0][0]
        version_only=[row[0] for row in d.execute("""SELECT a.name FROM android_versions a
        WHERE a.owner=? AND NOT EXISTS (SELECT 1 FROM devices b WHERE b.owner=a.owner AND b.device=a.device)""",(owner,))]
    live=reconcile(root,owner,now)
    prior=json.loads(base.read_bytes())
    with closing(team._read(root/bus.DB)) as d:
        d.row_factory=sqlite3.Row
        rows=d.execute("""SELECT cycle,verified,proof,executor,created,packet,result,usage,
          EXISTS(SELECT 1 FROM consumers WHERE job=id AND consumer='role_receipts') submitted
          FROM batches WHERE verified BETWEEN ? AND ? ORDER BY created DESC LIMIT 50""",(now-3600,now)).fetchall()
    batches=[]
    for item in rows:
        p=kernel.unpack(item["packet"])
        _specialist_reports(root,item["proof"],item["cycle"],p["at"])
        out=kernel.unpack(item["result"])
        batches.append(dict(cycle=item["cycle"],executor=item["executor"],verified=stamp(item["verified"]),
            ms=round((item["verified"]-item["created"])*1000,2),reports=len(out),
            eligible=sum(v["status"]=="funcional" for v in out.values()),submitted=bool(item["submitted"]),
            proof=item["proof"],runtime_ms=json.loads(item["usage"])["ms"]))
    if not batches:raise ValueError("Sin lotes recientes")
    newest=batches[0]
    outputs=kernel.unpack(rows[0]["result"])
    assert set(outputs)==set(map(str,range(1,41)))
    with closing(team._read(root/role_advisory.FILE)) as d:
        cycles=d.execute("""SELECT DISTINCT c.cycle FROM cohorts c JOIN role_receipts r USING(cycle)
          WHERE c.captured BETWEEN ? AND ? AND json_extract(r.source_json,'$.review_receipt') IS NOT NULL
          ORDER BY c.seq DESC LIMIT 60""",(now-3600,now)).fetchall()
        latest=d.execute("""SELECT role,state FROM role_receipts r JOIN cohorts c USING(cycle)
             WHERE c.captured BETWEEN ? AND ? AND json_extract(r.source_json,'$.review_receipt') IS NOT NULL
             ORDER BY c.seq""",(now-3600,now)).fetchall()
    checked={}
    wrong=0
    for cycle, in cycles:
        review=audit(root,cycle)
        wrong+=review["incorrect_choices"]
        for row in review["roles"]:
            if row["role"] not in checked:
                checked[row["role"]]=(row["model"],cycle,row["source_status"])
    old=prior["statuses"]
    supported=sum(record[2]=="funcional" for record in checked.values())
    full=sum(record["eligible"]==40 for record in batches)
    lines=["# Qunbit · especialistas y cómputo", "",f"Corte del ZBook {stamp(now)}. Todas las operaciones son simuladas.",""]
    if capture:
        picture=reconcile(root,owner,capture)
        assert picture["totals_5m"]["tasks"]==284
        lines += ["## Recuento de la fotografía del 20 de diciembre a las 15:02:30", "",
            "Los recibos de cinco minutos dan la siguiente distribución. Cada tarea se cuenta una sola vez. Los cuatro hilos de la estación Debian se agrupan bajo el mismo equipo.","",
            "| Equipo | Históricos | Riesgo | Resúmenes | Noticias | Total | Por minuto |",
            "|---|---:|---:|---:|---:|---:|---:|"]
        for d in picture["devices"]:
            if not d["window_5m"]["tasks"] and d["family"]!="hp":continue
            k=d["kinds_5m"]
            rate=f"{d['window_5m']['tasks']/5:.1f}".replace(".",",")
            lines.append(f"| {row_name(d)} | {k['histories']} | {k['risk']} | {k['summaries']} | {k['news']} | {d['window_5m']['tasks']} | {rate} |")
        lines += ["| **Total** | 140 | 137 | 6 | 1 | **284** | **56,8** |","",
          "El panel anterior mostraba 147 tareas y dejaba 145 de ellas sin equipo. Omitía 137 cálculos de riesgo. Las 190 variaciones de precio proceden de los seis resúmenes y ya están incluidas. Los 38 por minuto usan otra unidad.",
          "", "El laboratorio registró el uso de los 282 resultados del EliteBook. En cuatro de ellos el consumidor registró la hora de inicio de la consulta hasta 27 ms antes de completarse el trabajo. Conservamos esos registros. Solo 278 cumplen también el orden temporal estricto. El consumidor actualizado espera a la siguiente consulta si el trabajo ha terminado después del corte.",
          "", "La foto conserva dos contactos. La base actualiza la hora del último contacto y no permite reconstruir toda la lista histórica. Los contactos vivos se miden abajo.",""]
    lines+=["## Actividad actual", "",
       "La ventana de contactos dura 90 segundos e incluye al servidor. La actividad pública abarca cinco minutos. Las reservas son instantáneas. Un equipo puede comunicar su presencia sin completar trabajo y puede terminar tareas antes de desconectarse.","",
       "| Registro | Contacto | Tareas | Reservas | Recibos de nodo | Consumos con fecha coherente |",
       "|---|---|---:|---:|---:|---:|"]
    for d in live["devices"]:
        used=d["consumed_5m"]-d["clock_anomalies_5m"] if "consumed_5m" in d else "—"
        lines.append(f"| {row_name(d)} | {'Sí' if d['recent_contact'] else 'Sin señal reciente'} | {d['window_5m']['tasks']} | {d['active_tasks']} | {d.get('verified_5m','—')} | {used} |")
    lines += ["", f"Total de tareas aceptadas {live['totals_5m']['tasks']}. Sin atribuir {live['unattributed_5m']['tasks']}. Registros {live['registered_devices']}. Contactos recientes {live['recent_devices']}. Con tareas aceptadas {live['public_contributing_devices']}.", "",
       "La tabla recoge los registros de cómputo de Qunbit. Un mismo equipo físico puede tener clientes distintos. Las conexiones de Tailscale y los acuses de instalación no dan de alta automáticamente a un colaborador. Los guiones indican que ese cliente carece del registro de consumo del nodo dedicado.",""]
    if version_only:lines+=["Clientes Android con versión comunicada y sin alta en esta cola de cómputo del propietario · "+", ".join(version_only)+".",""]
    remote=[b for b in batches if b["executor"]=="EliteBook"]
    lines+=["## Verificación de los 40 especialistas", "",
        f"Ciclo inicial {prior['cycle']} con {sum(x=='funcional' for x in old.values())} dictámenes. Último lote comprobado {newest['cycle']} calculado por {newest['executor']} con {newest['eligible']} dictámenes de {newest['reports']}. Verificación {newest['verified']}.",
        "",f"En los {len(batches)} lotes más recientes dentro de una hora se reprodujeron {len(remote)} del EliteBook y {len(batches)-len(remote)} del ZBook. En {full} lotes hubo dictamen para los 40 roles. Las abstenciones del resto quedan registradas. Se incorporaron {sum(b['submitted'] for b in batches)} lotes a la cola de revisión de modelos. El ZBook recalcula los resultados. No se ha medido ahorro neto de CPU.",
        "", f"Se revisaron los recibos de {len(cycles)} ciclos enviados a IA en la última hora. Hay {len(dict(latest))} perfiles enviados y {len(checked)} con al menos una respuesta de modelo verificada. En {supported} perfiles se acreditó una respuesta basada en un dictamen con datos. Selecciones incorrectas registradas, incluidos los reintentos, {wrong}. La columna IA identifica el último recibo correcto de cada perfil, que puede corresponder a otro ciclo o confirmar una abstención.",
        "", "| N.º | Especialista | Antes | Dictamen del último lote | IA comprobada en el ZBook |",
        "|---:|---|---|---|---|"]
    for i,(name,*_) in enumerate(CATALOG,1):
        q=outputs[str(i)]
        summary=q["summary"].replace("|","/").replace("\n"," ")
        if q["status"]!="funcional":summary="Abstención. "+summary
        m=checked.get(i)
        ai=f"{m[0]} · {m[1]}" + (" · abstención" if m[2]!="funcional" else "") if m else dict(latest).get(i,"Sin recibo")
        lines.append(f"| {i} | {name} | {old.get(str(i),'—')} | {summary} | {ai} |")
    lines += ["","Los informes describen evidencia. Un análisis del estado de las QPU no acredita una orden con participación física. Los modelos generativos y los controles de riesgo permanecen en el ZBook. Los estudios nuevos siguen en sombra.",
       "", "La huella del lote incluye el identificador de entrada, el ejecutor, los resultados, el uso de recursos y la hora de verificación. El JSON adjunto permite localizar los recibos en la base privada del ZBook. Se omiten credenciales y entradas privadas.",""]
    (output/"Informe-especialistas.md").write_text("\n".join(lines),encoding="utf-8")
    (output/"Lotes-verificados.json").write_text(json.dumps(batches,indent=2),encoding="utf-8")
    print(stamp(now),newest["cycle"],newest["eligible"],len(remote),len(batches),
          len(dict(latest)),len(checked),wrong,Counter(dict(latest).values()),"sin recibo",sorted(set(range(1,41))-set(checked)))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--root",type=Path,default=ROOT/"data/qunbit-v02")
    parser.add_argument("--before",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--photo",action="store_true")
    a=parser.parse_args()
    report(a.root,a.before,a.output,datetime.fromisoformat("2026-12-20T15:02:30+01:00").timestamp() if a.photo else None)

