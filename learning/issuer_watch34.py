"""Issuer events plus separate observed-session outcomes. No holdings, orders or broker requests."""
from contextlib import closing
from datetime import datetime,timezone
from hashlib import sha256
import json,logging,math,sqlite3,threading,time
from pathlib import Path
from agents import issuer34 as classifier
from learning.news_marks34 import marks

NAME="issuer-watch34.sqlite3"
LOG=logging.getLogger(__name__)
SCHEMA="""
CREATE TABLE IF NOT EXISTS events(
 id TEXT PRIMARY KEY, symbol TEXT NOT NULL, known REAL NOT NULL, snapshot TEXT NOT NULL, digest TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS recent_issuer ON events(known);
CREATE TABLE IF NOT EXISTS observed(
 event TEXT, session TEXT, bar REAL, known REAL, price REAL, PRIMARY KEY(event,session));
CREATE TABLE IF NOT EXISTS outcomes(
 event TEXT, horizon INTEGER, measured REAL, raw_change REAL, PRIMARY KEY(event,horizon));
"""
def encode(obj):return json.dumps(obj,sort_keys=True,allow_nan=False,separators=(",",":"))
def digest(s):return sha256(s.encode()).hexdigest()
def frozen(db,g,now,series):
    # One enrolment per news family and publication day, not one for every RSS refresh.
    key=digest(encode([classifier.VERSION,g["symbol"],g["event"],g["published_at"][:10]]))
    prior=next((q for q in reversed(series) if q[1]<=q[2]<=now and now-q[1]<7*86400),None)
    body=encode(dict(event=g,known=now,version=classifier.VERSION,reference=prior))
    db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)",(key,g["symbol"],now,body,digest(body)))
    return key

def advance(db,rows,now):
    # Freeze only prior, completed calendar days. No substitution for a missing bar.
    today=datetime.fromtimestamp(now,timezone.utc).date().isoformat()
    counts={}
    for key,sym,known,raw,h in db.execute("SELECT * FROM events WHERE known BETWEEN ? AND ?",(now-150*86400,now)):
        if digest(raw)!=h:raise ValueError("issuer event digest")
        base=json.loads(raw)["reference"]
        for day,bar,received,price in rows.get(sym,()):
            if not (day<today and known<bar<=received<=now and 0<price and math.isfinite(price)):continue
            if base and day<=base[0]:continue
            db.execute("INSERT OR IGNORE INTO observed VALUES(?,?,?,?,?)",(key,day,bar,received,price))
        values=db.execute("SELECT price FROM observed WHERE event=? ORDER BY session LIMIT 60",(key,)).fetchall()
        counts[key]=len(values)
        if base:
            for n in (20,60):
                if len(values)>=n:
                    db.execute("INSERT OR IGNORE INTO outcomes VALUES(?,?,?,?)",(key,n,now,values[n-1][0]/base[3]-1))
    return counts

def assess(g,series,now,opened):
    current=g["until"]>now
    last=series[-1] if series and 0<=now-series[-1][1]<7*86400 else None
    blocked=current and g["event"]==classifier.SUSPENDED
    signals=[x[3] for x in series[-2:]]
    drop=bool(last and len(signals)==2 and series[-1][1]-series[-2][1]<=5*86400
              and signals[1]<=signals[0]*.95)
    if blocked:
        state="Pausa de compras"
        reason="Dos medios informan de suspensión de negociación. Las salidas mantienen sus controles."
    elif not current:
        state="En observación"
        reason="Falta corroboración reciente del mismo tipo de noticia en dos medios distintos."
    elif drop:
        state="Revisar caída"
        reason="Retroceso de al menos el 5 % frente a la sesión observada anterior. Falta validar la recuperación."
    else:
        state="Revisión prioritaria"
        reason="La noticia justifica revisar el activo si pasa los filtros de sesión, precio, coste y riesgo."
    if not blocked:
        if not last:reason+=" Falta una referencia reciente."
        elif last[3]>100:reason+=" Una acción supera los 100 USD de referencia antes de costes."
        if opened is False:reason+=" El mercado está cerrado."
        if g["event"]=="Restricciones a la exportación":reason+=" La restricción puede afectar a ingresos futuros."
    return dict(g,kind="Acción USD",state=state,reason=reason,without="Rotación habitual",
                with_news="Pausar entrada" if blocked else "Priorizar revisión si es elegible" if current else "Solo seguimiento",
                horizon="20 y 60 sesiones observadas",market_open=opened,
                # Do not publish restricted venue prices, account balances or broker metadata.
                review_price=None,price_at=None,private_reference=bool(last),
                affordable=False if last and last[3]>100 else None)

def update(db,root,records,now,opened,reader=marks):
    stories,_=classifier.stories(records,now)
    groups=classifier.groups(stories,now)
    active={g["symbol"] for g in groups}
    active.update(x[0] for x in db.execute("SELECT DISTINCT symbol FROM events WHERE known>=?",(now-150*86400,)))
    rows=reader(root,now,active)
    with db:
        ids=[frozen(db,g,now,rows.get(g["symbol"],[])) for g in groups]
        counts=advance(db,rows,now)
    items=[dict(assess(g,rows.get(g["symbol"],[]),now,opened),observations=counts.get(key,0))
           for key,g in zip(ids,groups)]
    # An expired headline retains a passive follow-up. It can never restore eligibility.
    visible={g["symbol"] for g in groups}
    for key,symbol,raw,h in db.execute("SELECT id,symbol,snapshot,digest FROM events WHERE known BETWEEN ? AND ? ORDER BY known DESC,id",(now-150*86400,now)):
        if symbol in visible or digest(raw)!=h or counts.get(key,0)>=60:continue
        g=dict(json.loads(raw)["event"],until=0)
        entry=assess(g,rows.get(symbol,[]),now,opened)
        entry.update(state="Seguimiento histórico",with_news="Sin prioridad vigente",observations=counts.get(key,0),
            reason="La noticia ha caducado. Continúa la medición de las sesiones posteriores.")
        items.append(entry)
        visible.add(symbol)
    return dict(version=classifier.VERSION,checked=now,execution_authority=False,items=items)

class Worker(threading.Thread):
    def __init__(self,root,registry):
        super().__init__(daemon=True,name="issuer-observer34")
        self.root=Path(root)
        self.registry=registry
        self.stop=threading.Event()
    def run(self):
        from backend.alpaca_paper99 import status
        while not self.stop.is_set():
            try:
                cache=getattr(self.registry,"source_cache",None)
                if cache:
                    now=time.time()
                    opened=status(self.root,now).get("market_open")
                    with closing(sqlite3.connect(self.root/NAME,timeout=.4)) as db:
                        db.executescript(SCHEMA)
                        self.registry.issuer34=update(db,self.root,cache.records,now,opened)
            except Exception as exc:LOG.warning("issuer monitor deferred %s",type(exc).__name__)
            self.stop.wait(30)
    def close(self):
        self.stop.set()
        self.join(2)
