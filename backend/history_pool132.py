"""Anonymous public OHLC pattern studies, never consumed by trading or training."""
from collections import deque
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from threading import Lock

from engines.inference import compute_queue as queue

KIND="public_history_5m_v1"
_lock=Lock()
_pending=deque(maxlen=32)

def offer(directory,row,series,now):
    # No broker feeds, wallet state, decisions, volumes or instrument names
    # leave the HP. A full inbox drops old research without delaying orders.
    key=row["market_key"]
    if not isinstance(key,str) or not re.fullmatch(r"(gate|kraken|mexc):[a-zA-Z0-9_.-]{1,48}",key):
        return
    if row["venue"]!=key.partition(":")[0] or len(series)<33:
        return
    root=Path(directory)
    if not root.is_absolute():root=root.resolve()
    with _lock:
        tail=tuple(series[-142:])
        for i in range(len(_pending)-1,-1,-1):
            old_root,old_key,old_tail,old_at=_pending[i]
            if old_root==root and old_key==key and old_tail==tail:
                if now>old_at:
                    _pending[i]=(root,key,tail,now)
                return
        _pending.append((root,key,tail,now))

def payload(key,series,asof):
    if not 33<=len(series)<=142:return
    if not all(len(z)==3 and all(type(x) in (float,int) and math.isfinite(x) for x in z)
               and 0<z[0]<=z[2]<=asof and z[1]>0 and z[0]%300==0 for z in series):
        return
    end=int(series[-1][0])
    if not 0<=asof-end<330:return
    values=[]
    for a,b in zip(series,series[1:]):
        if b[0]-a[0]!=300 or b[1]>2*a[1]:return
        values.append(round((b[1]/a[1]-1)*10000))
    return dict(instrument=key,end=end,returns_bp=values)

def drain(directory,pool,now):
    # The desktop launches the HTTP server with a relative --data default.
    # NativeRehearsalAuthority stores the resolved absolute directory.
    root=Path(directory).resolve()
    with _lock:
        items=[x for x in _pending if x[0]==root]
        for x in items:_pending.remove(x)
    if not items:return
    with closing(queue.connect(directory)) as db,db:
        db.execute("BEGIN IMMEDIATE")
        for _,key,series,asof in items:
            if not 0<=now-asof<60:continue
            p=payload(key,series,asof)
            if not p or now-p["end"]>=330:continue
            job=sha256(f'{KIND}/{key}/{p["end"]}'.encode()).hexdigest()[:32]
            if not db.execute("SELECT 1 FROM jobs WHERE id=?",(job,)).fetchone():
                queue.enqueue(db,pool,KIND,p,ttl=150,job_id=job)

def admissible(p):
    r=p.get("returns_bp")
    return (isinstance(r,list) and 32<=len(r)<=141 and
            all(type(x) is int and abs(x)<=10000 for x in r))

def nearest(r):
    # Offline oracle and sampled audits. Android scans all possible starts.
    tail=len(r)-6
    found=[]
    for _ in range(5):
        allowed=(i for i in range(tail-12) if all(abs(i-j)>=13 for j in found))
        i=min(allowed,key=lambda j:sum((r[j+k]-r[tail+k])**2 for k in range(6)),default=None)
        if i is None:break
        found.append(i)
    return found

def valid(p,result):
    if isinstance(result,dict) and "moments" in result:
        from backend.research_pool import valid as valid_full
        return valid_full(KIND,p,result)
    if not admissible(p) or not isinstance(result,dict) or set(result)!={"starts"}:return False
    r=p["returns_bp"]
    starts=result["starts"]
    if not isinstance(starts,list) or not 1<=len(starts)<=5:return False
    if not all(type(i) is int and 0<=i<=len(r)-19 and all(abs(i-j)>=13 for j in starts[:n])
               for n,i in enumerate(starts)):return False
    # A short match list must have exhausted all disjoint candidates.
    if len(starts)<5 and any(all(abs(i-j)>=13 for j in starts) for i in range(len(r)-18)):
        return False
    scores=[(sum((r[i+k]-r[-6+k])**2 for k in range(6)),i) for i in starts]
    if scores!=sorted(scores):return False
    # Recompute a deterministic sample. All remaining receipts are provisional.
    return not audited(p) or starts==nearest(r)

def audited(p):
    return sha256(bytes(json.dumps(p["returns_bp"]),"ascii")).digest()[0]<16

def latest(directory):
    from backend.cooperative_compute import POOL
    with closing(queue.connect(directory)) as db:
        row=db.execute("""SELECT payload,result,finished FROM jobs WHERE owner=? AND kind=?
          AND state='completed' ORDER BY finished DESC LIMIT 1""",(POOL,KIND)).fetchone()
    if not row:return None
    p,result,finished=json.loads(row[0]),json.loads(row[1]),row[2]
    if not valid(p,result):return None
    # Historical analogs only. Leave one bar for entry lag and compound
    # the subsequent returns. No synthetic P&L or strategy authority.
    r=p["returns_bp"]
    return dict(kind=KIND,instrument=p["instrument"],end=p["end"],finished=finished,
        research_only=True,full_check="moments" in result or audited(p),gross_before_costs=True,
        historical_bp={str(n*5):[round((math.prod(1+x/10000 for x in r[i+7:i+7+n])-1)*10000,2)
                                for i in result["starts"]] for n in (1,3,6)})
