"""Prospective study of explicitly published, licensed spot-market signals.

The HP operator selects the public GitHub journals to follow. A signal names the
exact venue and bar. Only prices independently observed by Qunbit can mature it.
"""
import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.request import Request, urlopen

from learning.external_challenger import ingest, quarantine

SCHEMA = """
CREATE TABLE IF NOT EXISTS public_signals (
 source TEXT, id TEXT, digest TEXT, original_url TEXT, publication INTEGER,
 captured REAL, market TEXT, side TEXT, start INTEGER, period INTEGER,
 stage TEXT, entry REAL, feature REAL, received REAL, outcome REAL, reason TEXT,
 PRIMARY KEY(source,id));
CREATE INDEX IF NOT EXISTS public_signals_due ON public_signals(market,stage,start);
CREATE TABLE IF NOT EXISTS public_journal_status (
 source TEXT PRIMARY KEY, fetched REAL, status TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS public_signal_revisions (
 source TEXT,id TEXT,digest TEXT,observed REAL, PRIMARY KEY(source,id,digest));
"""
SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,80}/[A-Za-z0-9][A-Za-z0-9_.-]{0,80}")
MARKET = re.compile(r"[a-z0-9]{2,20}:[A-Z0-9/._-]{3,48}")
IDS = re.compile(r"[a-zA-Z0-9._-]{1,128}")


def open_journal(path):
    db = sqlite3.connect(path,timeout=10)
    db.row_factory = sqlite3.Row
    from learning.schema_migrations import migrate
    migrate(db, "public-signals", (SCHEMA, """CREATE TABLE IF NOT EXISTS public_journal_status (
 source TEXT PRIMARY KEY, fetched REAL, status TEXT, detail TEXT);"""))
    return db


def accept(path, source, post, captured):
    if not SOURCE.fullmatch(source) or not isinstance(post,dict):
        raise ValueError("Fuente o publicación no válida")
    sid,market,side = (post[k] for k in ("id","symbol","side"))
    start,period,published = (post[k] for k in ("start","period_seconds","published"))
    if (not IDS.fullmatch(sid) or not MARKET.fullmatch(market) or side not in ("buy","sell")
            or any(type(n) is not int for n in (start,period,published))
            or period not in (60,300,900,3600,86400) or start%period or not 0<published<=captured):
        raise ValueError("Señal inválida")
    digest = hashlib.sha256(json.dumps(post,sort_keys=True,allow_nan=False).encode()).hexdigest()
    url = f"https://github.com/{source}/blob/HEAD/qunbit-signals.json"
    with closing(open_journal(path)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("SELECT digest FROM public_signals WHERE source=? AND id=?",(source,sid)).fetchone()
        if row:
            if row[0]==digest:
                return "duplicate"
            db.execute("INSERT OR IGNORE INTO public_signal_revisions VALUES(?,?,?,?)",(source,sid,digest,captured))
            db.execute("UPDATE public_signals SET stage='quarantined',reason='edited' WHERE source=? AND id=?",(source,sid))
            quarantine(Path(path).with_name("forward-model-comparison.sqlite3"),source,"edited published signal")
            return "quarantined"
        stage = "pending" if captured < start <= captured+7*86400 else "ineligible"
        db.execute("""INSERT INTO public_signals(source,id,digest,original_url,publication,captured,market,side,start,period,stage)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(source,sid,digest,url,published,captured,market,side,start,period,stage))
        return stage


def fetch_signals(source):
    if not SOURCE.fullmatch(source):
        raise ValueError("Repositorio no válido")
    req=Request(f"https://raw.githubusercontent.com/{source}/HEAD/qunbit-signals.json",
                headers={"User-Agent":"QunbitPaperResearch/1"})
    with urlopen(req,timeout=10) as response:
        raw = response.read(500001)
    if len(raw)>500000:
        raise ValueError("Diario demasiado grande")
    page=json.loads(raw)
    if page.get("license")!="CC0-1.0" or page.get("schema")!="qunbit-public-signals-v1":
        raise ValueError("Permiso o esquema sin confirmar")
    if not isinstance(page.get("signals"),list) or len(page["signals"])>1000:
        raise ValueError("Lista de señales inválida")
    return page["signals"],page.get("complete_history") is True


def observe(path, event, now):
    if not Path(path).exists():
        return
    points=event["points"]
    if len(points)<2:
        return
    (prior,previous),(bar,price)=points[-2:]
    if not all(math.isfinite(x) and x>0 for x in (previous,price,prior,bar,now)):
        return
    period=bar-prior
    if not 0<=now-bar<=min(30,period/4):
        return
    with closing(open_journal(path)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE public_signals SET stage='inconclusive',reason='missing dated observation'
            WHERE market=? AND ((stage='pending' AND start<?) OR (stage='observed' AND start+period<?))""",
            (event["symbol"],bar,bar))
        db.execute("""UPDATE public_signals SET stage='observed',entry=?,feature=?,received=?
            WHERE market=? AND stage='pending' AND start=? AND period=? AND captured<start""",
            (price,price/previous-1,now,event["symbol"],bar,period))
        rows=db.execute("""SELECT * FROM public_signals WHERE market=? AND stage='observed'
            AND start+period=? AND period=?""",(event["symbol"],bar,period)).fetchall()
        for row in rows:
            outcome=price/row["entry"]-1
            sample=dict(source=row["source"],sample_id=row["id"],symbol=row["market"],
                        period_seconds=period,group_id=f"{row['market']}/{row['start']}/{period}",
                        available_at=row["start"],matured_at=bar,features={"prior_return":row["feature"]},label=outcome)
            result=ingest(Path(path).with_name("forward-model-comparison.sqlite3"),sample,now=now)
            db.execute("UPDATE public_signals SET stage=?,outcome=?,reason=? WHERE source=? AND id=?",
                       (result["status"],outcome,result.get("reason"),row["source"],row["id"]))

# Only subscribed instruments enqueue work. The market thread never reads SQLite.
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import time

_pool = ThreadPoolExecutor(max_workers=1,thread_name_prefix="public-signal-labels")
_lock = Lock()
_markets = {}
_scheduled = set()


def reload_subscriptions(path):
    with closing(open_journal(path)) as db:
        markets = {r[0] for r in db.execute("SELECT DISTINCT market FROM public_signals WHERE stage IN ('pending','observed')")}
    with _lock:
        _markets[Path(path)] = markets


def schedule(path,event):
    path=Path(path)
    key=(path,event["symbol"],event["points"][-1][0])
    with _lock:
        if event["symbol"] not in _markets.get(path,()) or key in _scheduled or len(_scheduled)>=64:
            return
        _scheduled.add(key)
    def process():
        try:
            observe(path,event,time())
            reload_subscriptions(path)
        finally:
            with _lock:
                _scheduled.discard(key)
    _pool.submit(process)


def poll_journals(path):
    import logging
    configuration=Path(path).with_name("public-signal-sources.json")
    reload_subscriptions(path)
    if not configuration.exists():
        return
    sources=json.loads(configuration.read_text("utf-8-sig"))
    if not isinstance(sources,list) or len(sources)>16:
        raise ValueError("Configuración de diarios no válida")
    for source in sources:
        try:
            posts, complete = fetch_signals(source)
            seen = set()
            for post in posts:
                accept(path,source,post,time())
                seen.add(post["id"])
            with closing(open_journal(path)) as db,db:
                if complete:
                    prior = db.execute("SELECT id FROM public_signals WHERE source=? AND stage!='withdrawn'",(source,))
                    gone = [row[0] for row in prior if row[0] not in seen]
                    if gone:
                        quarantine(Path(path).with_name("forward-model-comparison.sqlite3"),source,"publication withdrawn")
                        db.executemany("UPDATE public_signals SET stage='withdrawn',reason='withdrawn' WHERE source=? AND id=?",
                                       ((source,sid) for sid in gone))
                db.execute("INSERT OR REPLACE INTO public_journal_status VALUES(?,?,?,?)",(source,time(),"observed",str(len(posts))))
        except (ValueError,TypeError,KeyError,OSError) as exc:
            with closing(open_journal(path)) as db,db:
                db.execute("INSERT OR REPLACE INTO public_journal_status VALUES(?,?,?,?)",
                           (str(source)[:163],time(),"blocked",type(exc).__name__))
            logging.getLogger(__name__).warning("Diario no disponible: %s (%s)",str(source)[:163],type(exc).__name__)
    reload_subscriptions(path)
