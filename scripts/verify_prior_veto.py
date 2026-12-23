"""Read-only verification of the historical STONK veto. No submission, no recovery of missing quotes."""
from pathlib import Path
import datetime as dt
import hashlib,json,math,sqlite3
from contextlib import closing
from backend.station import read
from engines.quantum.decision_quality import evaluate_readout
from engines.quantum.physical import Physical,digest
from engines.quantum.tournament import probabilities


def require(ok):
    if not ok:raise ValueError("Historical evidence mismatch")

def timestamp(value):
    return dt.datetime.fromisoformat(value).timestamp()
def local(value):
    return dt.datetime.fromtimestamp(value).astimezone().isoformat(timespec='milliseconds')
def sha(data):
    return hashlib.sha256(data).hexdigest()

def check_remote(item,row):
    counts=json.loads(row['counts'])
    ordered=[counts[m] for m in sorted(json.loads(row['specs']))]
    raw=json.dumps(ordered,sort_keys=True,separators=(',',':')).encode()
    require(item['verified'] is True and item['instance_confirmed'] is True and
            item['job_sha256']==sha(row['job_id'].encode()) and item['backend']==row['backend'] and
            item['readout_sha256']==sha(raw) and item['readout_matches'] is True and
            item['provider_finished']==row['provider_finished'] and item['shots']==len(ordered)*512)

def verify(root,remote):
    folder=root.parent/'private-release-evidence-2026-12-03'/'docs'
    archive=folder/'QPU_V11_DECISION.json'
    rec=json.loads(archive.read_text(encoding='utf-8-sig'))
    by_job={x['job_sha256']:x for x in remote['receipts']}
    market=rec['market_key']
    require(rec['provider']=='IBM Quantum Open Plan' and market=='gate:STONK_USDT' and rec['side']=='buy'
            and rec['shots']==512 and rec['outcome']=='qpu_objetivo_cero' and rec['same_input'] is True
            and int(rec['quantity_before_qpu'])>0 and rec['quantity_after_qpu'] is None and rec['linked_buy_fills']==0)
    saved=timestamp(rec['decision_observed_utc'])
    with closing(read(root,'qpu-evidence.sqlite3')) as q, closing(read(root,'universe-strategy.sqlite3')) as scanner, \
            closing(read(root.parent/'paper-campaigns'/'20261204T062213Z','paper_v2.sqlite3')) as w:
        q.row_factory=sqlite3.Row
        earliest,latest,n=w.execute("SELECT min(at),max(at),count(*) FROM market_fills").fetchone()
        summary=[]
        for job_id,key,first,last,raw in scanner.execute("""SELECT job,market,first_at,last_at,payload FROM physical_decisions
                WHERE outcome='qpu_objetivo_cero' AND side='buy' AND first_at>=? AND first_at<? ORDER BY first_at""",
                (timestamp('2026-12-03T00:00:00+00:00'),timestamp('2026-12-04T00:00:00+00:00'))):
            d=json.loads(raw)
            job=q.execute("SELECT * FROM jobs WHERE job_id=? AND status='completed'",(job_id,)).fetchone()
            check_remote(by_job[sha(job_id.encode())],job)
            specs=json.loads(job['specs'])
            spec=specs[key]
            hist=json.loads(job['counts'])[key]
            require(job['input_hash']==digest(specs) and sum(hist.values())==512)
            ideal=probabilities(spec['energies'],3,spec['gamma'],spec['beta'])
            require(max(abs(a-b) for a,b in zip(ideal,spec['probabilities'],strict=True))<1.e-10)
            quality=evaluate_readout(spec['energies'],ideal,hist,512,batch_assets=len(specs),
                    targets=spec['targets_pct'],model_version=spec['model_version'])
            outcome=Physical._view(job)['market_outcomes'][key]
            require(quality['accepted'] and quality['target_pct']==outcome['target_pct']==d['target_pct']==0)
            require(job['created']<=timestamp(job['provider_finished'])<=job['completed']<=first<=last<outcome['expires'])
            require(d['job_id']==job_id and d['market_key']==key and d['backend']==job['backend']
                    and d['side']=='buy' and d['same_input'] is True and d['accepted'] is True and d['order_id'] is None
                    and d['outcome']=='qpu_objetivo_cero' and d['quantity_after_qpu'] is None
                    and int(d['quantity_before_qpu'])>0 and abs(timestamp(d['expires_at'])-outcome['expires'])<.00001
                    and abs(timestamp(d['known_at'])-job['completed'])<.00001)
            require(earliest<job['completed']<outcome['expires']<latest)
            count=w.execute("SELECT count(*) FROM market_fills WHERE market_key=? AND side='buy' AND at>=? AND at<?",
                            (key,job['completed'],outcome['expires'])).fetchone()[0]
            require(count==0)
            summary.append(dict(mercado=key,procesador=job['backend'],trabajo_sha256=sha(job_id.encode()),
                primer_veto=local(first),ultima_revision=local(last),caduca=local(outcome['expires']),
                cantidad_previa_en_ultima_revision=d['quantity_before_qpu'],objetivo_porcentaje=0,compras_ejecutadas_en_ventana=count,
                mismo_input_registrado=d['same_input'],huella_en_decision_antigua=d.get('input_hash'),
                huella_entrada_circuito=spec['hash'],control_calidad=quality['reason']))
            if job_id!=rec['job_id'] or market!=key:continue
            require(first<=saved<=last and rec['backend']==job['backend'] and rec['histogram']==hist
                and rec['original_batch_markets']==len(specs))
            for field,value in [('submitted_utc',job['created']),('received_utc',job['completed']),
                               ('first_veto_utc',first),('expires_utc',outcome['expires']),
                               ('provider_finished_utc',timestamp(job['provider_finished']))]:
                require(abs(timestamp(rec[field])-value)<.00001)
            for k,v in rec['quality'].items():
                if type(v) is float:require(math.isclose(v,quality[k],abs_tol=1e-10))
                else:require(quality[k]==v)
            main=dict(mercado=market,observacion=local(saved),antes=rec['quantity_before_qpu'],resultado=rec['outcome'],
                      despues_en_recibo=rec['quantity_after_qpu'],orden_emitida=False,ejecuciones=count,
                      primer_veto=local(first),recibido=local(job['completed']),expira=local(outcome['expires']),
                      procesador=job['backend'],trabajo_sha256=sha(job_id.encode()),lecturas=hist,
                      recibo_original_sha256=sha(archive.read_bytes()),lote_sha256=job['input_hash'],
                      circuito=spec,calidad_recalculada=quality,proveedor=by_job[sha(job_id.encode())])
    return dict(campana='Histórica V1.1 del 3 de diciembre de 2026. No es la etapa USD actual del ZBook.',
        cotejo_remoto_utc=remote['utc'],caso=main,observaciones_del_diario=summary,
        ejecuciones_archivadas=n,alcance='Veto de propuesta registrado y lectura física verificada. La cantidad posterior nula significa que se descartó la compra. No es una ejecución de cero unidades.',
        limites='Falta la huella de las velas en la fila antigua del escáner. La marca same_input consta en el diario. No se reconstruyen de manera independiente la admisión final, el cruce sin QPU ni el beneficio.')
