"""Q19. Offline, read-only diagnostics of existing observations and an ideal QAOA circuit.

Use python -B -m scripts.quant19 --directory <readonly_source> --protocol <json>
--output <new_external_file>. No jobs are submitted and no strategy is promoted.
"""
import argparse
from collections import Counter, defaultdict
import cmath
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import random
import statistics as stats
from time import process_time_ns, perf_counter_ns

from scripts.entry_capture_study import read, SQL, validate_entry, validate_outcome
from learning import paired15
from agents.role_impact import independent

SEED = 20261221
CUT = 1797890400
SPLIT = 1797811200
PROTOCOL = "09754c7de505096222783965750ff0ffd88628047d142aa78dbafaf753979e89"
CASES = [(32, 30, 27, 29, 10), (10, 9, 12, 7, 11), (24, 25, 26, 12, 11)]


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat() if t is not None else None


def cents(mask, gross):
    """Five active-set bits; factors shared by (0,1) and (2,3). Lower is better."""
    require(len(gross) == 5 and type(mask) is int and 0 <= mask < 32, "decision bits")
    n = mask.bit_count()
    shared = int(mask & 3 == 3) + int(mask & 12 == 12)
    return 15*n + 3*(mask ^ 1).bit_count() + 5*shared - sum(
        c for i, c in enumerate(gross) if (mask >> i) & 1)


def qubo(z, gross):
    """Two binary slack bits encode 0..3. The squared linear penalty is quadratic."""
    require(type(z) is int and 0 <= z < 128, "invalid bitstring")
    x = z & 31
    return cents(x, gross) + 200*(x.bit_count() + (z >> 5) - 2)**2


def exact(gross):
    return min((cents(m, gross), m) for m in range(32) if m.bit_count() <= 2)


def greedy(gross):
    mask = 0
    while mask.bit_count() < 2:
        value, nxt = min((cents(mask | (1 << i), gross), mask | (1 << i)) for i in range(5))
        if value >= cents(mask, gross):
            break
        mask = nxt
    return cents(mask, gross), mask


def state_probabilities(energies, gamma, beta):
    """Ideal p=1. Uniform input, U_C diagonal in units of penalty, then Rx(2 beta)."""
    require(len(energies) == 128, "dimension")
    state = [cmath.exp(-1j*gamma*e/200)/math.sqrt(128) for e in energies]
    c, s = math.cos(beta), -1j*math.sin(beta)
    for i in range(7):
        for a in range(128):
            b = a ^ (1 << i)
            if b > a:
                state[a], state[b] = c*state[a]+s*state[b], s*state[a]+c*state[b]
    prob = [abs(v)**2 for v in state]
    require(math.isclose(sum(prob), 1., abs_tol=1e-10), "normalization")
    return prob


def simulated(gross, seed):
    energies = [qubo(i, gross) for i in range(128)]
    def fit(g, b):
        p = state_probabilities(energies, g, b)
        return sum(v*e for v, e in zip(p, energies)), g, b, p
    mean, gamma, beta, probabilities = min(
        fit(g, b*math.pi/8) for g in (.25, .5, 1., 2.) for b in (-2, -1, 1, 2))
    hist = Counter(random.Random(seed).choices(range(128), weights=probabilities, k=512))
    valid = {z:n for z,n in hist.items() if (z & 31).bit_count()+(z >> 5) == 2}
    solution = min(((energies[z], z & 31) for z in valid), default=(None, None))
    return solution, dict(mode="ideal_statevector", provider=None, noise=False, queue_ms=0,
                          qubits=7, depth_parameter=1, optimizer_evaluations=16, shots=512,
                          expected_penalized_cents=mean, gamma=gamma, beta=beta,
                          feasible_shots=sum(valid.values()), histogram={format(i,"07b"):n for i,n in hist.items()})


def benchmark(gross):
    def times():
        return process_time_ns(), perf_counter_ns()
    begin = times()
    opt = exact(gross)
    mid = times()
    guess = greedy(gross)
    second = times()
    sim, record = simulated(gross, SEED)
    end = times()
    def result(answer, since, until):
        score, mask = answer
        return dict(mask=mask, energy_cents=score, cpu_us=(until[0]-since[0])/1000 or None,
                    wall_us=(until[1]-since[1])/1000,
                    gap_cents=None if score is None else score-opt[0])
    return dict(gross_cents=gross, exact=result(opt, begin, mid), greedy=result(guess, mid, second),
                qaoa=dict(result(sim, second, end), **record),
                hits=sum(n for b,n in record["histogram"].items() if qubo(int(b, 2), gross)==opt[0]))


def resample(rows):
    """Recompute means over whole two-hour UTC clusters, never iid deals."""
    blocks = defaultdict(list)
    for entered, delta in rows:
        blocks[int(entered//7200)].append(delta)
    units = [(len(x), sum(x)) for x in blocks.values()]
    result = dict(blocks=len(units), interval=None)
    if len(units) < 8:
        return result
    rng = random.Random(SEED)
    dist = []
    for _ in range(2000):
        sample = rng.choices(units, k=len(units))
        dist.append(sum(s for _,s in sample)/sum(n for n,_ in sample))
    dist.sort()
    result["interval"] = [dist[4],dist[-5]]
    return result


def paired(directory, start, first):
    with closing(read(directory,paired15.FILE)) as db:
        rows = db.execute(SQL, (start, CUT-900-paired15.MAX_LAG)).fetchall()
    arms = defaultdict(list)
    coverage = Counter()
    eligible = Counter()
    affected = defaultdict(list)
    roles = defaultdict(Counter)
    histories = defaultdict(list)
    for r in rows:
        if r["entered"] < SPLIT and r["due"]+paired15.MAX_LAG > SPLIT:
            coverage["purged"] += 1
            continue
        e,_ = validate_entry(r,first)
        if e["votes"][0] is None:
            coverage["bars_absent"] += 1
            continue
        if r["measured"] is None:
            coverage["unpriced"] += 1
            continue
        o,_ = validate_outcome(r,e,CUT)
        coverage["priced"] += 1
        currency = e["currency"]
        for index, name in enumerate(paired15.NAMES[1:], 1):
            if e["votes"][index] is None:
                continue
            arms[currency,name].append((e["at"], o["pnl"][0], o["pnl"][index],
                                         e["votes"][0] != e["votes"][index]))
        effect = independent(e,o)
        if effect:
            ids, changed, delta = effect
            for row in e["committee"]["source_roles"]:
                histories[currency,row["id"]].append((r["commitment"],row["effect"]))
            for role in ids:
                eligible[currency,role] += 1
                if role in changed:
                    affected[currency,role].append(r["commitment"])
                    roles[currency,role]["delta_micro"] += delta
                    roles[currency,role]["helped"] += int(delta > 0)
                    roles[currency,role]["hurt"] += int(delta < 0)
    result = {}
    for currency in ("USD", "USDT"):
        controls = {}
        for name in paired15.NAMES[1:]:
            values = arms[currency,name]
            if not values:
                controls[name] = dict(n=0)
                continue
            deltas = [(t,(y-x)/1e6) for t,x,y,_ in values]
            controls[name] = dict(n=len(values), changed=sum(r[3] for r in values),
                                  mean_vs_classic=stats.mean(x[1] for x in deltas),
                                  classic=stats.mean(x[1] for x in values)/1e6,
                                  candidate=stats.mean(x[2] for x in values)/1e6,
                                  **resample(deltas))
        overlaps = defaultdict(list)
        contributions = {}
        same_effects = defaultdict(list)
        for role in range(1,41):
            k = currency,role
            observations = tuple(affected[k])
            if observations:
                overlaps[observations].append(role)
            if histories[k]:
                same_effects[tuple(histories[k])].append(role)
            contributions[role] = dict(eligible=eligible[k], changed=len(observations),
                                       nonzero=sum(v>0 for _,v in histories[k]), **roles[k])
        result[currency] = dict(controls=controls, roles=contributions,
                                identical_change_sets=[v for v in overlaps.values() if len(v)>1],
                                identical_effect_sets=[v for v in same_effects.values() if len(v)>1])
    return dict(coverage=dict(coverage), results=result)


def latency(values):
    values = sorted(values)
    return dict(n=len(values), median_ms=stats.median(values) if values else None,
                p95_ms=values[math.ceil(.95*len(values))-1] if values else None)


def predictive(root, start):
    """Only labeled native observations; no synthetic probabilities for point estimates."""
    by_currency = defaultdict(list)
    omitted = Counter()
    with closing(read(root, "forward-model-native-v94.sqlite3")) as db:
        for slot,frozen,known,raw_p,raw_y in db.execute("""
                SELECT p.slot,p.frozen,o.received,p.payload,o.payload
                FROM predictions p JOIN outcomes o USING(trial,slot)
                WHERE p.frozen>=? AND o.received<=?""",(start,CUT)):
            p, y = json.loads(raw_p), json.loads(raw_y)
            valuation = y["evidence"].get("valuation") or {}
            if not p["trained_through"] <= frozen < slot+300 <= known <= slot+360:
                omitted["timing"] += 1
                continue
            ccy = valuation.get("currency")
            if ccy not in ("USD","USDT") or ccy!=p["evidence"].get("reference"):
                omitted["no_native_valuation"] += 1
                continue
            if not all(valuation["methods"][m]["net_profit_quote"] is not None
                       and not valuation["methods"][m]["inventory_risk"] for m in ("ridge","hybrid")):
                omitted["incomplete"] += 1
                continue
            by_currency[ccy].append((p["candidates"], y["market_return"],valuation["methods"]))
    result = {}
    for ccy, rows in by_currency.items():
        result[ccy] = dict(n=len(rows), shared_worker=latency([p["ridge"]["latency_ms"] for p,_,_ in rows]))
        for m in ("ridge","hybrid"):
            errors = [p[m]["predicted_return"]-y for p,y,_ in rows]
            result[ccy][m] = dict(long=sum(v[m]["reason"]!="cash" for _,_,v in rows),
                quote_mean=stats.mean(float(v[m]["net_profit_quote"]) for _,_,v in rows),
                mae=stats.mean(abs(x) for x in errors), bias=stats.mean(errors),
                rmse=math.sqrt(stats.mean(x*x for x in errors)), brier=None)
    return dict(results=result, omissions=dict(omitted))


def decisions(root, start):
    with closing(read(root,"qwen-final.sqlite3")) as db:
        history = [json.loads(raw) for raw, in db.execute(
            "SELECT body FROM decisions WHERE at BETWEEN ? AND ? ORDER BY at", (start,CUT))]
    native = [a for a in history if a.get("authority")=="native_paper_routing"]
    routed = [a.get("pretrade_consensus") or {} for a in native]
    reviews = [a["evidence"].get("quantum_review") or {} for a in native]
    with closing(read(root,"agent-advisory.sqlite3")) as db:
        data = list(db.execute("""SELECT actual_model,role,finished-started FROM role_receipts
                 WHERE started>=? AND finished BETWEEN started AND ? AND state='completed'""",(start,CUT)))
    return dict(native=len(native), physical_binding=sum(bool(r.get("binding")) for r in reviews),
                physical_rows=sum(bool(a.get("physical")) for a in native),
                qpu_states=dict(Counter(r.get("status","missing") for r in reviews)),
                specialist_impact=dict(Counter((r.get("routing_evidence") or {}).get("impact","unknown")
                                               for r in routed)),
                pretrade=latency([(r["finished"]-r["started"])*1000 for r in routed
                                  if r.get("finished") and r.get("started")]),
                role_count=len(set(x[1] for x in data)), generated=len(data),
                models={name:latency([1000*ms for m,_,ms in data if m==name])
                        for name in sorted(set(x[0] for x in data))})


def hardware(root, start):
    """Identifiers are pseudonyms for local matching. No network or external credits."""
    archived = []
    with closing(read(root,"qpu-evidence.sqlite3")) as db:
        for r in db.execute("SELECT * FROM jobs WHERE created>=? AND completed<=? ORDER BY created",(start,CUT)):
            counts = json.loads(r["counts"] or "{}")
            archived.append(dict(provider="IBM", backend=r["backend"], status=r["status"],
                job=sha256(str(r["job_id"]).encode()).hexdigest()[:16], circuit=r["input_hash"][:16],
                shots=sum(sum(c.values()) for c in counts.values()), noise_estimate=None,
                on_time=r["created"]<=r["completed"]<r["expires"],
                created=stamp(r["created"]), received=stamp(r["completed"]),
                wall_seconds=r["completed"]-r["created"], charged_time_s=r["used_seconds"], queue_s=None))
    with closing(read(root,"physical-histogram-learning.sqlite3")) as db:
        rows = list(db.execute("""SELECT o.classical_error, o.hybrid_error FROM live_predictions p
            JOIN live_outcomes o USING(id) WHERE p.forecast_at>=? AND p.forecast_at<o.known
            AND o.known<=?""", (start,CUT)))
        sources = dict(db.execute("""SELECT provider, count(*) FROM features
                                     WHERE available BETWEEN ? AND ? GROUP BY provider""", (start,CUT)))
    with closing(read(root,"native-shadow.sqlite3")) as db:
        readouts = [dict(provider=p,reason=r,n=n,accepted=a) for p,r,n,a in db.execute("""
            SELECT provider,reason,count(*),sum(accepted) FROM provider_readouts
            WHERE received BETWEEN ? AND ? GROUP BY provider,reason""",(start,CUT))]
    return dict(archived_ibm=archived, archived_features=sources, readouts=readouts, histogram_cases=len(rows),
                classical_mae=stats.mean(abs(a) for a,_ in rows) if rows else None,
                histogram_mae=stats.mean(abs(b) for _,b in rows) if rows else None)


def replay_worker(receipt, job):
    from backend import compute_orchestrator as orch, compute_lab
    from scripts import risk_kernel as kernel
    require(job and receipt["validation"]=="verified" and job["state"]=="completed" and
            receipt["job"]==job["id"] and job["worker"]==receipt["worker"] and
            job["kind"]==receipt["kind"]==kernel.KIND and job["finished"]==receipt["finished"]
            and job["created"]<=receipt["assigned"]<=job["finished"]<=receipt["at"]
            and job["finished"]<min(job["expires"],job["lease_until"]), "invalid job timing or identity")
    payload, result = json.loads(job["payload"]), json.loads(job["result"])
    require(receipt["result"]==job["result"] and orch.digest(payload)==receipt["input_sha"]
            and receipt["sha"]==receipt["receipt_sha"]==orch.proof(job) and
            payload["task"]==receipt["consumer"] and kernel.valid(kernel.KIND,payload,result),
            "unverified job")
    feature = compute_lab.transform(kernel.KIND,payload,result)
    require(orch.encode(feature)==receipt["feature"],"unlinked consumption")
    local = compute_lab.transform(kernel.KIND,payload,kernel.solve(payload))
    return dict(job=receipt["job"], version=kernel.VERSION, algorithm=kernel.KIND,
                orchestrator=orch.VERSION, consumer=payload["task"], created=stamp(job["created"]),
                assigned=stamp(receipt["assigned"]), node_start=stamp(receipt["started"]),
                node_end=stamp(receipt["ended"]), accepted=stamp(job["finished"]),
                consumed=stamp(receipt["at"]), cpu_us=json.loads(receipt["usage"])["cpu_us"],
                server_latency_ms=(receipt["at"]-receipt["assigned"])*1000,
                node_clock_later_than_receipt=receipt["ended"]>receipt["finished"],
                consumed_hash=orch.digest(feature), identical_local=orch.encode(local)==orch.encode(feature),
                unit_count=feature["n"], forecast_bp=feature.get("forecast_bp"),
                order_authority=False)


def workers(root,start):
    from scripts import specialist_kernel as sk
    samples = {}
    with closing(read(root,"dedicated-compute.sqlite3")) as db, closing(read(root,"compute-queue.sqlite3")) as q:
        counts = list(db.execute("""SELECT u.consumer,count(*),count(distinct r.worker),sum(r.finished>u.at)
                   FROM receipts r JOIN used u ON r.job=u.job AND r.node=u.node AND r.sha=u.receipt_sha
                   WHERE r.validation='verified' AND r.finished>=? AND u.at<=? GROUP BY u.consumer""",(start,CUT)))
        for task in ("regime","paired"):
            receipt = db.execute("""SELECT r.*,u.consumer,u.at,u.receipt_sha,u.feature
                FROM receipts r JOIN used u ON u.job=r.job AND u.node=r.node
                WHERE r.source='fresh' AND u.consumer=? AND r.created>=? AND u.at<=?
                AND r.started IS NOT NULL AND r.ended IS NOT NULL AND r.finished<=u.at
                ORDER BY r.finished DESC LIMIT 1""", (task,start,CUT)).fetchone()
            if receipt:
                job = q.execute("SELECT * FROM jobs WHERE id=?",(receipt["job"],)).fetchone()
                samples[task] = replay_worker(receipt,job)
    with closing(read(root,"specialist-batches.sqlite3")) as db:
        row = db.execute("""SELECT * FROM batches WHERE created>=? AND used<=?
                AND executor='EliteBook' AND verified<expires ORDER BY verified DESC LIMIT 1""",
                (start,CUT)).fetchone()
        if row:
            packet = sk.unpack(row["packet"])
            result = sk.unpack(row["result"])
            usage = json.loads(row["usage"])
            require(row["created"]<=row["assigned"]<=row["verified"]<=row["used"] and
                    packet["cycle"]==row["cycle"] and sk.digest(packet)==row["id"]
                    and sk.digest([row["id"],row["node"],row["executor"],result,usage,
                                   row["verified"]])==row["proof"], "specialist proof")
            samples["specialist"] = dict(cycle=row["cycle"],job=row["id"][:16],version=sk.VERSION,
                executor=row["executor"],reports=len(result),verified=stamp(row["verified"]),
                consumed=stamp(row["used"]),elapsed_ms=usage["ms"],
                identical_local=sk.digest(sk.calculate(packet))==sk.digest(result),order_authority=False)
    return dict(samples=samples,linked={k:dict(usable=n-bad,workers=w,time_anomalies=bad) for k,n,w,bad in counts})


def grid_decision(root, start):
    """Older reconciled jobs lack Linux start times. Replay exact score multiplier only."""
    from backend import compute_orchestrator as orch
    seen = Counter()
    sample = None
    with closing(read(root,"paper_v2.sqlite3")) as p:
        for cycle,finished,body in p.execute("""SELECT id,finished,body FROM native_runtime_cycles
                WHERE finished BETWEEN ? AND ? AND body LIKE '%quant_research%' ORDER BY id""",(start,CUT)):
            for event in json.loads(body).get("results",[]):
                context = event.get("quant_research")
                if not context:
                    continue
                seen[context["status"]] += 1
                if context["exact_market_scope"]:
                    sample = (cycle,finished,context,event["status"])
    if sample is None:
        return dict(counts=dict(seen))
    cycle,finished,context,status = sample
    with closing(read(root,"compute-queue.sqlite3")) as q:
        j = q.execute("SELECT * FROM jobs WHERE id=?", (context["job_id"],)).fetchone()
    with closing(read(root,"dedicated-compute.sqlite3")) as db:
        r = db.execute("SELECT * FROM receipts WHERE job=?", (context["job_id"],)).fetchone()
    require(j and r and j["state"]=="completed" and r["sha"]==orch.proof(j) and
            j["finished"]==context["completed"]<=context["consulted_at"]<=finished and
            sha256(j["result"].encode()).hexdigest()==context["result_sha256"] and
            json.loads(j["payload"])["digest"]==context["dataset_sha256"] and orch.verify(j),
            "unreproducible order context")
    expected = 1.10 if all(context[k] for k in (
        "historical_qualified","selection_verified","latest_long")) else 1.
    require(expected==context["exploration_factor"] and context["order_authority"] is False,"scope")
    return dict(counts=dict(seen),case=dict(cycle=cycle,decision=status,job=j["id"],
                source=r["source"],created=stamp(j["created"]),assigned=stamp(r["assigned"]),
                received=stamp(j["finished"]),consulted=stamp(context["consulted_at"]),
                with_factor=expected,without_factor=1.,order_authority=False))


def report(directory,protocol):
    require(sha256(protocol.read_bytes()).hexdigest()==PROTOCOL,"protocol hash")
    with closing(read(directory,"paper_v2.sqlite3")) as db:
        raw, state = db.execute("SELECT plan_json,state FROM native_epoch WHERE id=1").fetchone()
        plan = json.loads(raw)
        start = plan["at"]
        require(state=="operational_paper" and start < SPLIT < CUT, "campaign")
    return dict(name="laboratorio-q19-v1",scope="historical_descriptive_only",approval=False,
                hardware_calls=0,external_spend=0,protocol=PROTOCOL,cutoff=stamp(CUT),start=stamp(start),
                code=sha256(Path(__file__).read_bytes()).hexdigest(),
                optimization=[benchmark(g) for g in CASES], decision=decisions(directory,start),
                hardware=hardware(directory,start),predictive=predictive(directory,start),
                workers=workers(directory,start),grid=grid_decision(directory,start),
                paired=paired(directory,start,plan["previous_cycle_high_water"]+1))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for flag in ("directory","protocol","output"):
        p.add_argument("--"+flag, type=Path, required=True)
    args = p.parse_args()
    require(not args.output.resolve().is_relative_to(args.directory.resolve()),"no output in data root")
    data = report(args.directory,args.protocol)
    with args.output.open("x",encoding="utf8") as f:
        json.dump(data,f,indent=2,ensure_ascii=False,allow_nan=False)


if __name__=="__main__":
    main()

