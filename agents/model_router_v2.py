"""Local scheduler for evidence-checking experts, outside the trading path."""
from collections import OrderedDict, defaultdict
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
import sqlite3
import statistics
import threading
import time

from agents.role_inference import BY_ROLE, encode, Choices
from agents.role_checks import VERSION as CHECK
from agents import role_impact
from engines.inference.host_capacity import available_mib
from engines.inference.ollama_local import MODELS, request

VERSION = "role-router-v2.1"
# Never change physical, reconciliation and risk reviewers. Bootstrap keeps
# the original eight independent models for continuity of source validation.
PINNED = (7, 12, 13)
ALTERNATIVES = {
    "assistant": ("automation", "analyst"),
    "automation": ("assistant", "analyst"),
    "analyst": ("assistant", "verification"),
    "verification": ("analyst", "mathematics"),
    "mathematics": ("analyst",),
    "coding": ("analyst",),
    "director": ("analyst", "mathematics"),
    "documents": ("analyst",),
}
# These checks involve interpretation, risk or numerical comparisons.
# Do not route them to the low-context classifier.
COMPLEX = {6,7,9,10,11,12,13,16,17,19,20,22,23,24,25,26,27,29,33,34,39,40}
LIGHT = {MODELS["assistant"], MODELS["automation"]}
_GUARD = threading.Lock()
_CACHE = OrderedDict()
_TTL = 300
_CAPACITY = 96


def alternatives(role):
    base = BY_ROLE[role]
    names = [MODELS[base]]
    if role not in PINNED:
        names.extend(MODELS[task] for task in ALTERNATIVES[base]
                     if role not in COMPLEX or MODELS[task] not in LIGHT)
    return names


def inventory():
    # A failed control-plane probe never prevents native inference.
    try:
        installed = request("/api/tags", timeout=.6)["models"]
        resident = request("/api/ps", timeout=.6)["models"]
        return ({r["name"]:dict(mib=math.ceil(r["size"]/1048576), digest=r["digest"])
                for r in installed if r.get("name") in MODELS.values() and r.get("remote_model") is None},
                [r["name"] for r in resident if r.get("name") in MODELS.values()])
    except (OSError, KeyError, TypeError, ValueError):
        return {}, []


def history(db, roles, now):
    """First attempts only, closed before routing. Never learn from a retry or a cache hit."""
    quality = defaultdict(lambda: [0, 0])
    duration = defaultdict(list)
    marks = ",".join("?" for _ in roles)
    rows = db.execute(f"""SELECT c.role,c.actual_model,c.correct,b.finished-b.started,b.durations
        FROM role_choices c JOIN batch_attempts b ON c.cycle=b.cycle AND c.started=b.started
            AND c.actual_model=b.model
        WHERE c.role IN ({marks}) AND c.version=? AND b.state='received'
        AND c.started BETWEEN ? AND ? AND b.finished BETWEEN b.started AND ?
        AND NOT EXISTS(SELECT 1 FROM role_choices e WHERE e.role=c.role
            AND e.cycle=c.cycle AND e.started<c.started)
        ORDER BY c.started DESC LIMIT 384""", (*roles,CHECK,now-7*86400,now,now))
    for role, model, correct, elapsed, perf in rows:
        if (json.loads(perf or "null") or {}).get("cache_hit"):
            continue
        stats = quality[role, model]
        if stats[1] >= 36:
            continue
        stats[0] += correct
        stats[1] += 1
        duration[model].append(elapsed)
    return quality, {k:round(statistics.median(v),3) for k,v in duration.items()}


def choose(roles, baseline, quality, latencies, installed, resident, free_mib, *, retry=False,
           urgent=False, complex_task=False, bootstrap=False):
    """Prefer proven suitability; bounded challengers for failures and poor first choices."""
    allowed = set.intersection(*(set(alternatives(r)) for r in roles))
    if bootstrap or not installed or any(r in PINNED for r in roles):
        return baseline, "pinned" if installed else "probe_unavailable"
    scores = {}
    for model in sorted(allowed.intersection(installed)):
        if complex_task and model in LIGHT and model != baseline:
            continue
        budget = installed[model]["mib"] + 3072
        if free_mib is not None and model not in resident and free_mib < budget:
            continue
        checks = []
        for role in roles:
            hit, n = quality.get((role,model), (0,0))
            # Prior reflects expertise only. An untested candidate cannot
            # displace a healthy specialist solely because it is faster.
            prior = .76 if model == baseline else .57
            checks.append((hit + prior*6)/(n+6))
        latency = latencies.get(model, 15.)
        score = statistics.fmean(checks) - min(.13 if urgent else .06, latency*(.004 if urgent else .0015))
        if model in resident:
            score += .05 if urgent else .02
        if retry and model == baseline:
            score -= .23
        if complex_task and model in LIGHT:
            score -= .07
        if not complex_task and model in LIGHT:
            score += .025
        scores[model] = score
    if not scores:
        return None, "memory_or_model_unavailable"
    chosen = max(scores,key=scores.get)
    return chosen, ("specialist" if chosen == baseline else "retry" if retry else
                    "capacity" if baseline not in scores else "historical_accuracy")


def plan(db, rows, packets, baseline, now, purpose, priority):
    roles = [r["role"] for r in rows]
    installed, resident = inventory()
    quality, latencies = history(db, roles, now)
    retry = any(r["attempts"] for r in rows)
    # Graded inputs are bounded by role_checks; allow room for the system
    # prompt, schema, output and tokenizer expansion in either context size.
    estimated = math.ceil(len(encode(packets).encode())/2.5) + 256
    complex_task = any(r in COMPLEX for r in roles) or estimated > 1400
    free = available_mib()
    model, reason = choose(roles, baseline, quality, latencies, installed, resident, free,
                           retry=retry, urgent=priority, complex_task=complex_task, bootstrap=purpose=="bootstrap")
    if not model or (free is not None and free < 2048):
        from engines.inference.resource_manager import ComputeBusy
        raise ComputeBusy("Reserve capacity for paper")
    budget = 2048 if estimated <= 1350 and model != MODELS["director"] else 4096 if estimated<=3200 else 8192
    attrs = dict(version=VERSION, cycle=rows[0]["cycle"], requested=baseline, selected=model,
                 roles=roles, sources=[r["fingerprint"] for r in rows],
                 eligible={str(r):quality.get((r, model), [0,0]) for r in roles},
                 reason=reason, model_digest=installed.get(model,{}).get("digest"), resident=model in resident,
                 purpose=purpose, priority=priority, complex=complex_task, estimated_tokens=estimated,
                 num_ctx=budget, deadline_s=60 if priority else 120, free_mib=free, retry=retry)
    return dict(attrs, digest=sha256(encode(attrs).encode()).hexdigest())


def verified(route, row, model):
    """The default protocol has no routing metadata. Verify any deviations."""
    if not isinstance(route, dict):
        return False
    data = {k:v for k,v in route.items() if k!="digest"}
    try:
        roles = data["roles"]
        return (data["version"]==VERSION and route["digest"]==sha256(encode(data).encode()).hexdigest()
                and row["cycle"]==data["cycle"] and row["role"] in roles and len(set(roles))==len(roles)
                and data["sources"][roles.index(row["role"])]==row["fingerprint"]
                and row["requested_model"]==data["requested"] and model==data["selected"]
                and model in alternatives(row["role"]) and
                (data["purpose"]!="bootstrap" or model==row["requested_model"]))
    except (IndexError, TypeError, ValueError, KeyError):
        return False


def cache_key(directory, route, packets):
    # Never let a cached answer satisfy an order request or a correction.
    if (not route["model_digest"] or route["retry"] or route["priority"]
            or route["purpose"] not in ("learning","refresh") or any(r in PINNED for r in route["roles"])):
        return None
    return sha256(encode([str(Path(directory).resolve()),VERSION,CHECK,route["model_digest"],
                          route["selected"],route["num_ctx"],packets]).encode()).hexdigest()


def cached(key, now):
    if key is None:
        return
    with _GUARD:
        item = _CACHE.get(key)
        if item and 0 <= now-item[0] < _TTL:
            at, answers, cycle, backend = item
            result = Choices(answers)
            result.performance = dict(cache_hit=True,source_cycle=cycle,source_finished=at,backend=backend)
            _CACHE.move_to_end(key)
            return result
        _CACHE.pop(key, None)


def remember(key, now, answers, cycle):
    perf = getattr(answers,"performance",None) or {}
    if not key or perf.get("cache_hit") or perf.get("selection_mode"):
        return
    with _GUARD:
        _CACHE[key] = (now, dict(answers), cycle, perf.get("backend","ollama"))
        _CACHE.move_to_end(key)
        while len(_CACHE)>_CAPACITY:
            _CACHE.popitem(last=False)


def _timing(latencies, tokens, elapsed_ns):
    return dict(latency_median_s=round(statistics.median(latencies),3) if latencies else None,
                latency_p95_s=round(sorted(latencies)[math.ceil(.95*len(latencies))-1],3) if latencies else None,
                tokens_s=round(tokens*1e9/elapsed_ns,3) if elapsed_ns else None)


def status(directory, now=None, since=None):
    """Bounded, redacted telemetry with no model calls on the dashboard thread."""
    from agents.role_advisory import FILE, read
    now = time.time() if now is None else now
    since = now-86400 if since is None else since
    path = Path(directory)/FILE
    if not path.is_file():
        return {}
    report = dict(version=VERSION,at=now,since=since,attempts=0,cache_hits=0,late=0,unavailable=0,
                  valid_inferences=0,routed=0,alternate=0,models=[],active_roles=0,roles={},loaded=[],hardware={})
    try:
        with closing(read(path)) as db:
            impacts = role_impact.scores(db,now)
            report["roles"] = {i:dict(correct=0,total=0,shadow_15m=impacts.get(i,{})) for i in BY_ROLE}
            models = {}
            tokens,elapsed,latencies = 0,0,[]
            attempts = db.execute("""SELECT cycle,model,started,finished,state,durations,detail
                FROM batch_attempts WHERE finished BETWEEN ? AND ? ORDER BY id DESC LIMIT 4096""",(since,now))
            for cycle,model,t,end,state,perf,detail in attempts:
                report["attempts"] += 1
                if state!="received":
                    report["unavailable"] += 1
                    report["late"] += int(detail in ("TimeoutError","TimeoutExpired"))
                    continue
                p = json.loads(perf or "null") or {}
                if p.get("cache_hit"):
                    report["cache_hits"] += 1
                    continue
                backend = p.get("backend","ollama")
                r = p.get("router_v2")
                if r:
                    report["routed"] += 1
                    report["alternate"] += int(r.get("requested") != model)
                item = models.setdefault((model,backend),dict(model=model,backend=backend,n=0,
                    correct=0,total=0,tokens=0,elapsed=0,latencies=[]))
                item["n"]+=1
                item["latencies"].append(end-t)
                latencies.append(end-t)
                if p.get("eval_duration") and p.get("eval_count"):
                    item["tokens"]+=p["eval_count"]
                    item["elapsed"]+=p["eval_duration"]
                    tokens+=p["eval_count"]
                    elapsed+=p["eval_duration"]
                for role, hit in db.execute("SELECT role,correct FROM role_choices WHERE cycle=? AND started=? AND actual_model=? AND version=?",(cycle,t,model,CHECK)):
                    item["total"]+=1
                    item["correct"]+=hit
                    report["roles"][role]["total"]+=1
                    report["roles"][role]["correct"]+=hit
                    report["valid_inferences"]+=hit
            for item in models.values():
                item.update(_timing(item.pop("latencies"),item.pop("tokens"),item.pop("elapsed")))
                report["models"].append(item)
            report["active_roles"] = sum(r["correct"]>0 for r in report["roles"].values())
            report.update(_timing(latencies,tokens,elapsed))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='router_host'").fetchone():
                row = db.execute("SELECT seen,body FROM router_host WHERE id=1 AND seen BETWEEN ? AND ?",(now-180,now)).fetchone()
                if row:
                    data=json.loads(row[1])
                    report.update(loaded=data["loaded"], hardware=data["hardware"],host_seen=row[0])
        return report
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError):
        return {}


def maintain(directory):
    from agents.role_advisory import connect
    now = time.time()
    try:
        rows = request("/api/ps", timeout=.8)["models"]
        loaded = [dict(model=row["name"], ram_mib=round((row["size"]-row["size_vram"])/1048576,1),
                      vram_mib=round(row["size_vram"]/1048576,1)) for row in rows if row["name"] in MODELS.values()]
    except (OSError, KeyError, TypeError, ValueError):
        loaded = None
    from engines.inference.role_cuda import telemetry
    data = dict(loaded=loaded, hardware=dict(free_mib=available_mib(),gpu=telemetry()))
    with closing(connect(directory)) as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS router_host(id INTEGER PRIMARY KEY, seen REAL, body TEXT)")
            db.execute("INSERT OR REPLACE INTO router_host VALUES(1,?,?)",(now, encode(data)))
        role_impact.update(db,directory,now)
