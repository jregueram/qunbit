"""Short-lived advisory observations only. Never reuse a grant or its prices."""
import json
import sqlite3
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from contextlib import closing


# Advisory only. A pull from a consenting history-capable mobile can leave
# one position in the public numerical queue. The server-side hash is already
# scoped to the owner, and disappears on a grant, revocation, timeout or restart.
_WAITING = OrderedDict()
_LOCK = Lock()
PULL_TTL = 14  # APK 143 sleeps 10 s after an empty response.
MAX_PREFERRED = 3


def mobile_turn(directory,worker,now,*,mobile=False,remove=False):
    root=Path(directory).resolve()
    key=(root,worker)
    with _LOCK:
        for k,at in list(_WAITING.items()):
            if not 0<=now-at<PULL_TTL:
                del _WAITING[k]
        if remove:
            _WAITING.pop(key,None)
            return 0
        if mobile:
            _WAITING[key]=now  # refreshing a pull preserves FIFO order
            while len(_WAITING)>64:
                _WAITING.popitem(last=False)
        ahead=0
        for location,peer in _WAITING:
            if location!=root:
                continue
            if peer==worker:
                break
            ahead+=1
        return min(ahead,MAX_PREFERRED)


def numerical_window(profile,worker,android,modern,ahead,handoff,lease):
    """Skip only the first few fresh rows, never priority inference, lab or grid jobs."""
    from backend.cooperative_compute import KIND, history
    def admit(kind,created,expires,now):
        nonlocal ahead
        age=now-created
        if kind==KIND and android and age>=handoff:
            return False
        if kind not in (KIND,history.KIND):
            return prefer(kind,created,expires,profile,now)
        if kind==history.KIND and not (modern or age>=8 or (speed(profile,now) or 0)>=35
                or (worker.startswith("volunteer-dedicated-") and profile.get("dedicated_fast"))):
            return False
        grace=11 if kind==history.KIND else handoff-lease
        if ahead and age<grace and expires-now>lease:
            ahead-=1
            return False
        return True
    return admit


def speed(profile,now):
    t=(profile or {}).get("telemetry") or {}
    n=t.get("sample_input_tokens",0)
    ms=t.get("sample_elapsed_ms",0)
    stamp=t.get("sample_at")
    if not n or not ms or stamp is None or not 0<=now-stamp<=1800:
        return None
    return n*1000/ms


def prefer(kind,created,expires,profile,now):
    from backend.pool_resources import DIRECTION
    rate=speed(profile,now)
    if kind!=DIRECTION or rate is None:
        return True
    # Candle time can predate enqueue. Keep at least 90s for fallback when possible.
    return rate>=35 or now>=min(created+45, expires-90)


def identity(d):
    f=d.get("evidence",{}).get("native_forecast") or {}
    grant=d.get("native_authorization") or {}
    if d.get("side")!="buy" or grant.get("account_scope")!="owner":
        return None
    key=(grant.get("intent",{}).get("epoch_sha256"),d.get("market"),
         f.get("model_input_digest"),(f.get("entry_reference") or {}).get("closed_at") or f.get("bar_sha256"))
    return key if all(key) else None


def earlier(directory,decision,owner,devices,seq,now):
    if not devices or not owner or not identity(decision):
        return "native",[]
    try:
        with closing(sqlite3.connect((directory/"qwen-devices.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            ready={k for k,t in db.execute("SELECT device,last_seen FROM devices WHERE owner=?",(owner,))
                   if k in devices and 0<=now-t<=90}
        with closing(sqlite3.connect((directory/"qwen-final.sqlite3").resolve().as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            old=db.execute("""SELECT rowid,body FROM decision_history WHERE rowid<? AND at BETWEEN ? AND ?
                ORDER BY rowid DESC LIMIT 64""",(seq,now-90,now)).fetchall()
            for rid,raw in old:
                prior=json.loads(raw)
                req=prior.get("pretrade_required") or {}
                if req.get("owner")!=owner or identity(prior)!=identity(decision):
                    continue
                votes=[dict(device=k,received=t,opinion=o,source_seq=rid)
                       for k,t,o in db.execute("""SELECT device,received,opinion FROM peer_leases
                         WHERE seq=? AND owner=? AND received<expires AND received<=?
                         AND opinion IN ('PASS','WAIT')""",(rid,owner,now))
                       if k in devices and k in req["devices"] and prior["at"]<=t and now-t<=30]
                if votes:
                    return ("veto" if any(v["opinion"]=="WAIT" for v in votes) else "reviewed"),votes
                if now-prior["at"]>=22:
                    return "timeout",[]
            return ("defer" if ready else "offline"),[]
    except (sqlite3.Error,OSError,ValueError,TypeError):
        return "unavailable",[]
