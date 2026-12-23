"""Durable lifecycle for native paper tickets; no external order transport."""
import json
import math
from paper_trading.native_currency import NativeInputError
from paper_trading.native_cutover_preflight import fingerprint

SCHEMA=(
"""CREATE TABLE IF NOT EXISTS native_manual_authorizations(
 ticket_id TEXT PRIMARY KEY,request_id TEXT NOT NULL UNIQUE,digest TEXT NOT NULL,body TEXT NOT NULL)""",
"""CREATE TABLE IF NOT EXISTS native_order_lifecycle(
 ticket_id TEXT PRIMARY KEY, intent_sha TEXT NOT NULL, issued REAL NOT NULL,
 quote_expires REAL NOT NULL, request_id TEXT UNIQUE, account_scope TEXT,
 signal_at REAL, signal_expires REAL, authorization_status TEXT,
 authorization_observed_at REAL, decision_sha TEXT, grant_sha TEXT,
 grant_expires REAL, source_seq INTEGER, proposal_hash TEXT)""",
"""CREATE INDEX IF NOT EXISTS native_lifecycle_deadlines ON native_order_lifecycle(quote_expires,signal_expires,grant_expires)""",
"""CREATE TABLE IF NOT EXISTS native_order_late_decisions(
 ticket_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, observed_at REAL NOT NULL,
 decision_sha TEXT NOT NULL, grant_sha TEXT, grant_expires REAL)""",
"""CREATE INDEX IF NOT EXISTS native_lifecycle_signal_deadline ON native_order_lifecycle(signal_expires)""",
"""CREATE INDEX IF NOT EXISTS native_lifecycle_grant_deadline ON native_order_lifecycle(grant_expires)""",
"""CREATE TABLE IF NOT EXISTS native_order_terminal(
 ticket_id TEXT PRIMARY KEY, request_id TEXT, status TEXT NOT NULL,
 observed_at REAL NOT NULL, receipt_sha TEXT, details TEXT NOT NULL)""",
)

def require(ok,reason):
    if not ok: raise NativeInputError(reason)

def reconcile_reports(events):
    """Single order, immutable event ID, mode, quantity. Cumulative is a
    watermark, never an increment. Mixed reports require sealed coverage."""
    from decimal import Decimal, InvalidOperation
    seen={}
    for key,mode,raw in events:
        if not isinstance(key,str) or not key or mode not in ("increment","cumulative"):
            return None
        try:
            qty=Decimal(str(raw))
        except InvalidOperation:
            return None
        if not qty.is_finite() or qty<0 or seen.setdefault(key,(mode,qty))!=(mode,qty):
            return None
    if not seen:
        return None
    sums=sum((q for mode,q in seen.values() if mode=="increment"),Decimal(0))
    totals=[q for mode,q in seen.values() if mode=="cumulative"]
    if totals and sums and max(totals)!=sums:
        return None
    return max(totals) if totals else sums


def verified_ack(old,request,ticket,epoch):
    require(old[0]==ticket,"request_conflict")
    raw=json.loads(old[1])
    require(old[0]==ticket and raw.get("ticket_id")==ticket and raw.get("request_id")==request
            and raw.get("epoch_sha256")==epoch and fingerprint(raw)==old[2],"native_ack_mismatch")
    parts=raw.get("depth_levels")
    if parts:
        from decimal import Decimal
        qty=reconcile_reports((str(i),"increment",r["quantity"]) for i,r in enumerate(parts))
        require(qty==Decimal(raw["fill"]["quantity"]),"native_ack_depth_mismatch")
    return raw


def opened(db,ticket,digest,intent):
    db.execute("INSERT INTO native_order_lifecycle(ticket_id,intent_sha,issued,quote_expires) VALUES(?,?,?,?)",
               (ticket,digest,intent["issued"],intent["expires"]))

def bind(db,ticket,request,scope,digest,start,end):
    row=db.execute("SELECT intent_sha,request_id FROM native_order_lifecycle WHERE ticket_id=?",(ticket,)).fetchone()
    require(row is not None and row==(digest,None),"native_lifecycle_binding_conflict")
    require(db.execute("SELECT 1 FROM native_order_lifecycle WHERE request_id=?",(request,)).fetchone() is None,
            "native_lifecycle_request_conflict")
    require(db.execute("SELECT 1 FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone() is None,
            "native_lifecycle_terminal")
    db.execute("UPDATE native_order_lifecycle SET request_id=?,account_scope=?,signal_at=?,signal_expires=?,authorization_status='pending' WHERE ticket_id=?",
               (request,scope,start,end,ticket))

def decision_observed(db,ticket,request,final,grant,now):
    row=db.execute("SELECT request_id,account_scope,intent_sha,authorization_status FROM native_order_lifecycle WHERE ticket_id=?",(ticket,)).fetchone()
    require(row is not None and row[0]==request and row[3]=="pending","native_lifecycle_binding_conflict")
    if grant is not None:
        require(grant["account_scope"]==row[1] and grant["intent_sha256"]==row[2] and
                grant["approved"] is True,"native_lifecycle_grant_mismatch")
    terminal=db.execute("SELECT status,observed_at FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone()
    if terminal:
        require(terminal[0]=="expired_unfilled_observed" and now>=terminal[1],"native_lifecycle_terminal")
        db.execute("INSERT INTO native_order_late_decisions VALUES(?,?,?,?,?,?)",
                   (ticket,request,now,fingerprint(final),fingerprint(grant) if grant else None,
                    grant["expires"] if grant else None))
        return False
    status=("verified_grant" if now<grant["expires"] else "expired_grant_observed") if grant is not None else "no_verified_grant_observed"
    db.execute("""UPDATE native_order_lifecycle SET authorization_status=?,authorization_observed_at=?,
        decision_sha=?,grant_sha=?,grant_expires=?,source_seq=?,proposal_hash=? WHERE ticket_id=?""",
        (status,now,fingerprint(final),fingerprint(grant) if grant else None,
         grant["expires"] if grant else None,grant["source_seq"] if grant else None,
         grant["proposal_hash"] if grant else None,ticket))
    expire_due(db,now)
    return status=="verified_grant" and db.execute("SELECT 1 FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone() is None

def manual_authorization(db,ticket,request,epoch,digest,intent,now):
    require(intent.get("origin")=="manual" and intent["issued"]<=now<intent["expires"],"native_order_origin")
    bind(db,ticket,request,"owner",digest,now,intent["expires"])
    f=intent["fill"]
    grant=dict(kind="native_manual_owner_v1",approved=True,account_scope="owner",request_id=request,
               ticket_id=ticket,epoch_sha256=epoch,intent_sha256=digest,issued=now,expires=intent["expires"],
               currency=f["currency"],venue=f["venue"],market=f["market"],side=f["side"],quantity=f["quantity"],
               max_gross=f["gross"],max_fee=f["fee"])
    gh=fingerprint(grant)
    db.execute("INSERT INTO native_manual_authorizations VALUES(?,?,?,?)",(ticket,request,gh,json.dumps(grant,sort_keys=True)))
    db.execute("UPDATE native_order_lifecycle SET authorization_status='manual_owner',authorization_observed_at=?,grant_sha=?,grant_expires=? WHERE ticket_id=?",
               (now,gh,intent["expires"],ticket))
    return grant

def read_manual(db,ticket,request):
    r=db.execute("SELECT digest,body FROM native_manual_authorizations WHERE ticket_id=? AND request_id=?",(ticket,request)).fetchone()
    if r is None:return None
    g=json.loads(r[1])
    require(fingerprint(g)==r[0] and g.get("kind")=="native_manual_owner_v1" and g.get("approved") is True
            and g.get("account_scope")=="owner" and (g.get("ticket_id"),g.get("request_id"))==(ticket,request),
            "native_manual_receipt_mismatch")
    return g

def assert_ready(db,ticket,request,grant,now,required):
    row=db.execute("""SELECT request_id,authorization_status,grant_sha,signal_expires,grant_expires
                       FROM native_order_lifecycle WHERE ticket_id=?""",(ticket,)).fetchone()
    require(db.execute("SELECT 1 FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone() is None,
            "native_lifecycle_terminal")
    if required or (row is not None and row[0] is not None):
        expected="manual_owner" if grant.get("kind")=="native_manual_owner_v1" else "verified_grant"
        require(row is not None and row[0]==request and row[1]==expected and
                row[2]==fingerprint(grant),"native_lifecycle_grant_mismatch")
        require(now<row[3] and now<row[4],"native_lifecycle_expired")

def expire_due(db,now):
    require(type(now) in (float,int) and math.isfinite(now),"native_lifecycle_clock")
    rows=db.execute("""SELECT l.ticket_id,l.request_id,l.quote_expires,l.signal_expires,l.grant_expires,
                l.authorization_status FROM native_order_lifecycle l
                JOIN native_order_tickets t ON t.id=l.ticket_id
                LEFT JOIN native_order_terminal o ON o.ticket_id=l.ticket_id
                LEFT JOIN native_order_fills f ON f.ticket_id=l.ticket_id
                WHERE t.used=0 AND o.ticket_id IS NULL AND f.ticket_id IS NULL
                AND (l.quote_expires<=? OR l.signal_expires<=? OR l.grant_expires<=?)""",(now,now,now)).fetchall()
    for ticket,request,quote,signal,grant,status in rows:
        due={k:v for k,v in (("quote",quote),("signal",signal),("authorization",grant))
             if v is not None and v<=now}
        db.execute("INSERT INTO native_order_terminal VALUES(?,?,?,?,?,?)",
                   (ticket,request,"expired_unfilled_observed",now,None,
                    json.dumps({"deadlines_elapsed":due,"authorization_status":status,
                                "observation_only":True},sort_keys=True)))
    return len(rows)

def filled(db,ticket,request,receipt):
    row=db.execute("SELECT request_id FROM native_order_lifecycle WHERE ticket_id=?",(ticket,)).fetchone()
    if row is None:return # no retroactive evidence for older rehearsal tickets
    require(row[0] in (None,request),"native_lifecycle_request_conflict")
    if row[0] is None:
        db.execute("UPDATE native_order_lifecycle SET request_id=? WHERE ticket_id=?",(request,ticket))
    require(db.execute("SELECT 1 FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone() is None,
            "native_lifecycle_terminal")
    db.execute("INSERT INTO native_order_terminal VALUES(?,?,?,?,?,?)",
               (ticket,request,"filled",receipt["at"],fingerprint(receipt),"{}"))

def verify(db):
    for ticket,digest,issued,expires,request,scope,signal_at,signal_end,status,grant_sha,grant_end,seq,proposal in db.execute(
        """SELECT ticket_id,intent_sha,issued,quote_expires,request_id,account_scope,signal_at,
                  signal_expires,authorization_status,grant_sha,grant_expires,source_seq,proposal_hash
           FROM native_order_lifecycle"""):
        t=db.execute("SELECT digest,payload,expires,used FROM native_order_tickets WHERE id=?",(ticket,)).fetchone()
        require(t is not None and t[0]==digest and t[2]==expires and
                json.loads(t[1])["issued"]==issued and issued<expires,"native_lifecycle_ticket_mismatch")
        if scope is not None:
            require(request is not None and signal_at is not None and signal_end is not None and
                    issued<=signal_at<signal_end,"native_lifecycle_signal_mismatch")
        if status in ("verified_grant","expired_grant_observed"):
            require(grant_sha and grant_end and type(seq) is int and seq>0 and proposal and
                    scope is not None and grant_end<=min(signal_end,expires),"native_lifecycle_grant_mismatch")
        if status=="manual_owner":
            grant=read_manual(db,ticket,request)
            require(grant is not None and scope=="owner" and grant_sha==fingerprint(grant)
                    and grant_end==expires==grant["expires"] and grant["issued"]==signal_at
                    and grant["intent_sha256"]==digest and seq is None and proposal is None,
                    "native_manual_receipt_mismatch")
        o=db.execute("SELECT request_id,status,observed_at,receipt_sha,details FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone()
        f=db.execute("SELECT request_id,digest,receipt FROM native_order_fills WHERE ticket_id=?",(ticket,)).fetchone()
        if f:
            rec=json.loads(f[2])
            require(o is not None and o[1]=="filled" and o[0]==request==f[0] and
                    o[2]==rec["at"] and o[3]==f[1]==fingerprint(rec) and t[3]==1 and
                    (grant_sha is None or rec["grant_sha256"]==grant_sha),"native_lifecycle_fill_mismatch")
        else:
            require(t[3]==0,"native_lifecycle_orphan_fill")
            if o:
                d=json.loads(o[4])
                due={k:v for k,v in (("quote",expires),("signal",signal_end),("authorization",grant_end))
                     if v is not None and v<=o[2]}
                require(o[0]==request and o[1]=="expired_unfilled_observed" and o[3] is None and
                        due and d=={"deadlines_elapsed":due,"authorization_status":status,"observation_only":True},
                        "native_lifecycle_expiry_mismatch")
    require(db.execute("""SELECT 1 FROM native_manual_authorizations a LEFT JOIN native_order_fills f
                          ON a.ticket_id=f.ticket_id AND a.request_id=f.request_id
                          WHERE f.request_id IS NULL LIMIT 1""").fetchone() is None,"native_manual_orphan")
    for ticket,request,observed,decision_sha,grant_sha,grant_end in db.execute("SELECT * FROM native_order_late_decisions"):
        row=db.execute("SELECT request_id,authorization_status FROM native_order_lifecycle WHERE ticket_id=?",(ticket,)).fetchone()
        terminal=db.execute("SELECT request_id,status,observed_at FROM native_order_terminal WHERE ticket_id=?",(ticket,)).fetchone()
        require(row==(request,"pending") and terminal is not None and terminal[:2]==(request,"expired_unfilled_observed")
                and observed>=terminal[2] and len(decision_sha)==64 and
                ((grant_sha is None and grant_end is None) or (grant_sha is not None and len(grant_sha)==64 and grant_end is not None)),
                "native_lifecycle_late_decision_mismatch")
    require(db.execute("""SELECT 1 FROM native_order_terminal o LEFT JOIN native_order_lifecycle l
                           ON l.ticket_id=o.ticket_id WHERE l.ticket_id IS NULL LIMIT 1""").fetchone() is None,
            "native_lifecycle_orphan_terminal")
