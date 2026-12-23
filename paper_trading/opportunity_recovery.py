"""Short-lived resampling tickets for uncommitted automatic paper opportunities."""
import json
import logging
import math
import sqlite3
from contextlib import closing, contextmanager
from itertools import chain



MAX_AGE = 120
MAX_RESAMPLES = 2
INTERVAL = 12
logger = logging.getLogger(__name__)


@contextmanager
def connection(path):
    with closing(sqlite3.connect(path, timeout=.2)) as db, db:
        yield db


def schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS opportunity_rechecks(
        id TEXT PRIMARY KEY, market TEXT NOT NULL, side TEXT NOT NULL,
        created REAL NOT NULL, deadline REAL NOT NULL, attempts INTEGER NOT NULL,
        next_at REAL NOT NULL, revision TEXT NOT NULL, revision_at REAL NOT NULL,
        seq INTEGER NOT NULL, closed INTEGER NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS opportunity_recheck_deadline ON opportunity_rechecks(deadline)")
    db.execute("""CREATE TABLE IF NOT EXISTS opportunity_outcomes(
        request_id TEXT NOT NULL, seq INTEGER NOT NULL, proposal_hash TEXT NOT NULL, at REAL NOT NULL,
        state TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(request_id,seq,proposal_hash))""")


def restore(db, key, market, side, issued, deadline, now, *, revision="", seq=0):
    if (not isinstance(key,str) or not key or not isinstance(market,str) or not market
            or side not in ("buy", "sell") or not all(type(t) in (int,float) and math.isfinite(t)
            for t in (issued, deadline, now))):
        return
    until=min(deadline, issued + MAX_AGE)
    if issued <= now < until:
        seq=seq if type(seq) is int and seq>0 else 0
        db.execute("""INSERT INTO opportunity_rechecks VALUES(?,?,?,?,?,0,?,?,?,?,0)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,revision_at=excluded.revision_at,
                seq=excluded.seq,closed=CASE WHEN excluded.revision=opportunity_rechecks.revision
                                          THEN opportunity_rechecks.closed ELSE 0 END
            WHERE (excluded.revision_at>opportunity_rechecks.revision_at
                OR (excluded.revision_at=opportunity_rechecks.revision_at AND excluded.seq>opportunity_rechecks.seq))
            AND excluded.market=opportunity_rechecks.market AND excluded.side=opportunity_rechecks.side""",
            (key,market,side,issued,until,issued+INTERVAL,revision,issued,seq))


def remember(path, key, market, side, now, deadline, *, revision="", seq=0):
    """Persist only signal identity; a future order needs new depth, FX and a fresh grant."""
    if side not in ("buy", "sell") or not all(math.isfinite(t) for t in (now, deadline)) or deadline <= now:
        return
    try:
        with connection(path) as db:
            db.execute("DELETE FROM opportunity_rechecks WHERE deadline<=?", (now,))
            restore(db,key,market,side,now,deadline,now,revision=revision,seq=seq)
    except sqlite3.Error as exc:
        logger.warning("No se pudo guardar la oportunidad para reexaminar: %s", type(exc).__name__)


def forget(path, key, revision=""):
    try:
        with connection(path) as db:
            # Keep the terminal identity until its original deadline; restart reconciliation
            # may encounter an older write-ahead attempt for the same proposal.
            db.execute("UPDATE opportunity_rechecks SET closed=1 WHERE id=? AND revision=?", (key,revision))
    except sqlite3.Error as exc:
        logger.warning("No se pudo cerrar el reexamen: %s", type(exc).__name__)


def committed_fill(wallet, key, market, side):
    """An order may commit between a strategy journal read and a retry with a new quote."""
    with wallet() as db:
        row=db.execute("""SELECT receipt FROM market_fills WHERE request_id=? AND market_key=?
                          AND side=? AND origin='automatic'""",(key,market,side)).fetchone()
        return json.loads(row[0]) if row else None


def claim(path, wallet, now, already_seen=()):
    """At most two additional markets per pass, with sales first and no claims on filled orders."""
    try:
        with connection(path) as db:
            rows = db.execute("""SELECT id,market,side,deadline,revision FROM opportunity_rechecks
                WHERE created<=? AND next_at<=? AND deadline>? AND attempts<? AND closed=0
                ORDER BY (side='sell') DESC,deadline,id""",
                (now, now, now, MAX_RESAMPLES))
            first=rows.fetchone()
            if first is None:
                return {}
            chosen = {}
            with wallet() as ledger:
                for key, market, side, deadline, revision in chain((first,),rows):
                    if market in chosen or market in already_seen:
                        continue
                    if ledger.execute("SELECT 1 FROM market_fills WHERE request_id=?", (key,)).fetchone():
                        db.execute("DELETE FROM opportunity_rechecks WHERE id=?", (key,))
                        continue
                    n = db.execute("""UPDATE opportunity_rechecks SET attempts=attempts+1,next_at=?
                        WHERE id=? AND revision=? AND closed=0 AND attempts<? AND next_at<=? AND deadline>?""",
                        (now + INTERVAL, key, revision, MAX_RESAMPLES, now, now)).rowcount
                    if n:
                        chosen[market] = (key, side, deadline, revision)
                    if len(chosen) == 2:
                        break
            return chosen
    except sqlite3.Error as exc:
        logger.warning("No se pudieron recuperar las oportunidades: %s", type(exc).__name__)
        return {}

def transient_denial(error):
    """Keep a short recheck for a fresh price or a transient service denial."""
    from paper_trading.market_orders import QuoteChanged
    status=getattr(error,"status",None) or getattr(error,"code",None)
    from paper_trading.weekly_budget import PolicyChanged
    return isinstance(error,(QuoteChanged,PolicyChanged)) or status in (408,425,429,502,503,504)

def track_attempt(db, request_id, market, job, side, at, encoded):
    """An older grant cannot overwrite a newer attempt for the same signal."""
    def source(raw):
        if not raw:
            return 0
        obj=json.loads(raw)
        if not isinstance(obj,dict):
            return 0
        package=obj.get("committee",obj)
        if not isinstance(package,dict):
            return 0
        grant=(package.get("qwen_final") or {}).get("pretrade_consensus") or {}
        seq=grant.get("seq")
        return seq if type(seq) is int and seq>0 else 0
    # Re-read after taking the write lock. The caller commits this short transaction
    # before quote execution and the portfolio has its own UNIQUE(request_id).
    db.execute("BEGIN IMMEDIATE")
    old=db.execute("SELECT at,status,receipt FROM attempts WHERE id=?", (request_id,)).fetchone()
    if old and (old[1]=="executed" or (old[0],source(old[2]))>(at,source(encoded))):
        return False
    db.execute("""INSERT INTO attempts(id,market,job,side,at,status,receipt) VALUES(?,?,?,?,?,'pending',?)
        ON CONFLICT(id) DO UPDATE SET job=excluded.job,at=excluded.at,status='pending',receipt=excluded.receipt""",
        (request_id,market,job,side,at,encoded))
    return True

def can_set_decision(db, key, incoming, incoming_raw):
    """Keep the newest on-demand proposal current even when a slow older review finishes last."""
    def rank(body, raw):
        required=body.get("pretrade_required") or {}
        grant=body.get("pretrade_consensus") or {}
        policy=required.get("compute_policy") or grant.get("policy")
        if policy!="hp-specialists-on-demand-v1" or (required.get("request_id") or grant.get("request_id"))!=key:
            return None
        seq=grant.get("seq")
        if type(seq) is not int:
            row=db.execute("SELECT rowid FROM decision_history WHERE id=? AND at=? AND body=?",
                           (key,body["at"],raw)).fetchone()
            if not row:
                return None
            seq=row[0]
        return body["at"],seq,int(body.get("action")!="pending")
    new=rank(incoming,incoming_raw)
    if new is None:
        return True
    old=db.execute("SELECT body FROM decisions WHERE id=?",(key,)).fetchone()
    if not old:
        return True
    old_rank=rank(json.loads(old[0]),old[0])
    return old_rank is None or new>=old_rank


def current_ticket(preview, now):
    from datetime import datetime
    try:
        ticket=preview["quote_id"]
        deadline=datetime.fromisoformat(preview["expires_at"])
        return (isinstance(ticket,str) and len(ticket)==48 and all(c in "0123456789abcdef" for c in ticket)
                and deadline.tzinfo is not None and now<deadline.timestamp())
    except (KeyError,TypeError,ValueError,OverflowError,OSError):
        return False


def denial_state(error):
    from paper_trading.market_orders import QuoteChanged
    if isinstance(error,QuoteChanged):
        return "requote"
    return "retryable" if transient_denial(error) else "rejected"


def record_outcome(db, key, decision, at, state, reason):
    """Write the first observed outcome of this exact native grant without overriding a later grant."""
    auth=decision.get("pretrade_consensus") or {}
    seq,digest=auth.get("seq"),auth.get("proposal_hash")
    if (auth.get("policy")!="hp-specialists-on-demand-v1" or auth.get("request_id")!=key
            or auth.get("status")!="timely" or decision.get("action")!="pass"
            or type(seq) is not int or seq<=0 or not isinstance(digest,str) or len(digest)!=64
            or any(c not in "0123456789abcdef" for c in digest)
            or type(at) not in (int,float) or not math.isfinite(at)
            or state not in ("rejected","requote","retryable","superseded","expired")):
        return
    if state=="expired":
        end=auth.get("expires")
        issued=decision.get("at")
        if (type(end) not in (int,float) or not math.isfinite(end)
                or type(issued) not in (int,float) or not math.isfinite(issued)
                or not issued < end <= at):
            return
    newer=db.execute("SELECT revision,revision_at,seq FROM opportunity_rechecks WHERE id=?",(key,)).fetchone()
    if newer and newer[0]!=digest and (newer[1],newer[2])>(decision["at"],seq):
        state="superseded"
        reason="Otra revisión más reciente sustituyó esta autorización."
    db.execute("INSERT OR IGNORE INTO opportunity_outcomes VALUES(?,?,?,?,?,?)",
               (key,seq,digest,at,state,str(reason)[:1000]))


def before_attempt_outcome(path, key, decision, at, state, reason):
    with connection(path) as db:
        db.execute("BEGIN IMMEDIATE")
        record_outcome(db,key,decision,at,state,reason)


def completed(path, key):
    """Only the caller that has already observed the matching wallet fill may clear every generation."""
    try:
        with connection(path) as db:
            db.execute("DELETE FROM opportunity_rechecks WHERE id=?",(key,))
    except sqlite3.Error as exc:
        logger.warning("La cartera ya confirmó la orden; limpieza de reexamen pendiente: %s",type(exc).__name__)
