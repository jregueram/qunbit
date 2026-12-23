"""Descriptive study only. Earliest eligible market/bar, no new quotes or fills."""
from contextlib import closing
from collections import defaultdict,Counter
from statistics import fmean,median
import json,sqlite3,pathlib,time,tempfile
from learning.intraday_report import result
from strategies.intraday import VERSION
from backend.station import snapshot

def combinations(t):
    flags=set(t['signals'])
    hurdle=t['hurdle_bps']
    move=t['move_bps']
    liquid=t['spread_bps']<=10
    return {
        'todas':True,
        'impulso y presión':{'momentum','pressure'}<=flags,
        'ruptura con spread bajo':liquid and 'breakout' in flags,
        'reversión y demanda':t['imbalance']>=.3 and 'reversion' in flags,
        'retroceso con spread bajo':liquid and 'pullback' in flags,
        'dos señales':len(flags)>=2,
        'impulso sobre costes':'momentum' in flags and move>hurdle,
        'demanda y movimiento sobre costes':liquid and 'pressure' in flags and move>hurdle,
        'reversión tras caída superior a costes':move<-hurdle and 'reversion' in flags}

def study(root):
    now=time.time()
    start=snapshot(root)['paper']['epoch_start']
    groups=defaultdict(list)
    seen=set()
    stats=Counter()
    # Copy in small page batches before the sort. Never retain a read lock for analysis.
    with tempfile.TemporaryDirectory() as tmp,closing(sqlite3.connect(pathlib.Path(tmp)/'snapshot.sqlite3')) as db:
        with closing(sqlite3.connect((root/'discard-followup.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as src:
            src.backup(db,pages=128,sleep=.1)
        # Row IDs follow ingestion, use event time to define the first eligible quote.
        for at,m,e,state,measured,o in db.execute("""SELECT decided,market,entry,state,measured,outcome
             FROM probes WHERE decided<=? ORDER BY decided,cycle,market""",(now-330,)):
            stats['examined']+=1
            if not m.startswith(('kraken:','mexc:','gate:')):continue
            entry=json.loads(e)
            t=entry.get('intraday') or {}
            if (t.get('version')!=VERSION or t.get('skip') or t.get('bar')!=int(at//300)*300
                or t['known']>at or entry['at']!=at or entry['currency'] not in ('USD','USDT')):continue
            key=(m,t['bar'])
            if key in seen:continue
            seen.add(key)
            if at<start<=at+330:continue
            part='previo' if at<start else 'campaña'
            signals=combinations(t)
            out=json.loads(o or '{}')
            _,bps=result(entry,at,state,measured,out.get('received'),out.get('quantity'),out.get('net_profit'),now)
            for name,hit in signals.items():
                if hit:groups[part,name].append(None if bps is None else float(bps))
    rows=[]
    for (part,name),v in sorted(groups.items()):
        a=[x for x in v if x is not None]
        total=len(a)
        rows.append(dict(tramo=part,regla=name,senales=len(v),medidas=total,sin_salida=len(v)-total,
                         ganadoras=sum(x>0 for x in a),media_pb=round(fmean(a),3) if a else None,
                         mediana_pb=round(median(a),3) if a else None,
                         media_sin_mejor_pb=round((sum(a)-max(a))/(total-1),3) if total>1 else None))
    return dict(corte=now,separacion=start,examinadas=stats['examined'],resumen=rows)
if __name__=='__main__':
    root=pathlib.Path('data/qunbit-v02')
    r=study(root)
    (root/'strategy-study/dual/probes.json').write_text(json.dumps(r,indent=2),encoding='utf8')
    print(r['examinadas'])
    for d in r['resumen']:print(d['tramo'],d['regla'],d['medidas'],d['ganadoras'],d['media_pb'])
