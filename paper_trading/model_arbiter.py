"""Independent, paired comparison of predeclared out-of-sample forecast methods.

All return/cost observations use fractions of the same beginning-of-period
capital. Stress doubles execution frictions. Decisions never use labels after
the supplied clock, and each scheduled window contributes one paired sign.
"""
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from learning import production_routes, external_challenger
from paper_trading import forward_protocol
import statistics

METHODS = {"ridge": "classical_prediction", "hybrid": "combined_return_prediction"}
COSTS = ("commission", "spread", "slippage", "funding", "compute_cost")
ALPHA = .05
MIN_BLOCKS = 12


@lru_cache(maxsize=1)
def revision():
    return forward_protocol.identity(forward_protocol.components())


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("Nonfinite or missing measurement")
    return float(value)


def sign_p(differences):
    """One-sided exact paired sign test. Zero differences do not count as wins."""
    n = len(differences)
    wins = sum(d > 0 for d in differences)
    return sum(math.comb(n, k) for k in range(wins, n + 1)) / (2 ** n)


def metrics(samples):
    net = []
    stressed = []
    costs = {key: 0. for key in COSTS}
    hits = 0
    latency = []
    fill = []
    for row in samples:
        gross = number(row["gross_return"])
        friction = {}
        for key in COSTS:
            friction[key] = number(row[key])
            if friction[key] < 0:
                raise ValueError("Negative cost")
            costs[key] += friction[key]
        one = gross - sum(friction.values())
        two = one - friction["commission"] - friction["spread"] - friction["slippage"]
        if min(one, two) <= -1:
            raise ValueError("Insolvent path")
        net.append(one)
        stressed.append(two)
        pred = number(row["predicted_return"])
        actual = number(row["market_return"])
        hits += (pred > 0) - (pred < 0) == (actual > 0) - (actual < 0)
        latency.append(number(row["latency_ms"]))
        fill.append(number(row["fill_ratio"]))
        if latency[-1] < 0 or not 0 <= fill[-1] <= 1:
            raise ValueError("Invalid execution diagnostics")
    mean = statistics.mean(net)
    std = statistics.stdev(net) if len(net) > 1 else 0
    downside = math.sqrt(statistics.mean(min(0, r) ** 2 for r in net))
    gains = sum(max(0, r) for r in net)
    loss = -sum(min(0, r) for r in net)
    capital = peak = 1.
    dd = 0.
    for r in net:
        capital *= 1 + r
        peak = max(peak, capital)
        dd = max(dd, 1 - capital / peak)
    return {"net_return": capital - 1, "stressed_return": math.prod(1 + r for r in stressed) - 1,
            "accuracy": hits / len(net), "risk_per_period": std, "drawdown": dd,
            "sharpe_per_period": mean / std if std else None,
            "sortino_per_period": mean / downside if downside else None,
            "profit_factor": gains / loss if loss else None, "gain_sum": gains, "loss_sum": loss,
            "latency_p95_ms": sorted(latency)[math.ceil(.95 * len(latency)) - 1],
            "mean_fill_ratio": statistics.mean(fill), "cost_fractions_sum": costs}


def compare(protocol, records, *, symbol, as_of, model_revision):
    """Return a versioned audit. One record per method per scheduled observation."""
    audit = {"status": "abstain", "winner": None, "scope": symbol,
             "protocol_sha256": digest(protocol), "records_sha256": digest(records),
             "revision": model_revision}
    try:
        if protocol["instrument"] != symbol or protocol["model_revision"] != model_revision:
            raise ValueError("Protocolo de otro instrumento o modelo")
        if protocol["mode"] != "paired_forward_paper" or sorted(protocol["methods"]) != sorted(METHODS):
            raise ValueError("Validación prospectiva emparejada requerida")
        blocks = protocol["blocks"]
        if not MIN_BLOCKS <= len(blocks) <= 512:
            raise ValueError("Se requieren al menos 12 ventanas prospectivas independientes")
        last_end = number(protocol["registered_at"])
        plan = []
        for start, end in blocks:
            start, end = number(start), number(end)
            if start <= last_end or end <= start:
                raise ValueError("Protocolo solapado o posterior al inicio")
            plan.append((start, end))
            last_end = end
        if not last_end <= number(as_of) < number(protocol["expires_at"]):
            raise ValueError("Periodo incompleto o dictamen caducado")
        if len(records) != len(plan):
            raise ValueError("Faltan ventanas emparejadas")
        grouped = {m: [] for m in METHODS}
        windows = {m: [] for m in METHODS}
        interval = number(protocol["period_seconds"])
        if interval <= 0:
            raise ValueError("Duración inválida")
        for (start, end), block in zip(plan, records):
            if [start, end] != block["window"] or not block["observations"]:
                raise ValueError("Ventana ausente o desalineada")
            segment = {m: [] for m in METHODS}
            previous = start
            for obs in block["observations"]:
                decision = number(obs["decision_at"])
                maturity = number(obs["label_at"])
                received = number(obs["received_at"])
                if (decision != previous or maturity - decision != interval or not maturity <= received <= as_of
                        or not decision <= number(obs["frozen_at"]) < maturity
                        or number(obs["trained_through"]) > decision or set(obs["candidates"]) != set(METHODS)):
                    raise ValueError("Serie no causal, incompleta o no emparejada")
                previous = maturity
                for m, item in obs["candidates"].items():
                    sample = dict(item, market_return=obs["market_return"])
                    segment[m].append(sample)
            if previous != end:
                raise ValueError("Cobertura incompleta")
            for m in METHODS:
                grouped[m].extend(segment[m])
                windows[m].append(metrics(segment[m])["net_return"])
        summary = {m: metrics(grouped[m]) for m in METHODS}
        audit.update(metrics=summary, blocks=len(plan), period_seconds=interval, expires_at=protocol["expires_at"], independent_unit="planned_window",
                     corrected_alpha=ALPHA / (len(METHODS) ** 2), comparisons={})
        for m, s in summary.items():
            other = next(k for k in METHODS if k != m)
            diff = [x-y for x, y in zip(windows[m], windows[other])]
            p_model, p_cash = sign_p(diff), sign_p(windows[m])
            half = len(diff) // 2
            s["positive_block_share"] = sum(x > 0 for x in windows[m]) / len(diff)
            s["paired_delta_first_half"] = statistics.mean(diff[:half])
            s["paired_delta_second_half"] = statistics.mean(diff[half:])
            # Financial dominance alone cannot promote a materially worse
            # risk/execution profile. Ties and undefined ratios do not vote.
            directions = {"drawdown": -1, "risk_per_period": -1, "accuracy": 1,
                          "sharpe_per_period": 1, "sortino_per_period": 1, "profit_factor": 1,
                          "mean_fill_ratio": 1, "latency_p95_ms": -1}
            votes = {}
            for name, direction in directions.items():
                left, right = s[name], summary[other][name]
                if left is not None and right is not None:
                    votes[name] = direction * ((left > right) - (left < right))
            compute_difference = (summary[other]["cost_fractions_sum"]["compute_cost"]
                                  - s["cost_fractions_sum"]["compute_cost"])
            votes["compute_cost"] = (compute_difference > 0) - (compute_difference < 0)
            accepted = (max(p_model, p_cash) <= audit["corrected_alpha"] and s["net_return"] > 0
                        and s["net_return"] > summary[other]["net_return"] and s["stressed_return"] > 0
                        and sum(votes.values()) >= 0 and s["gain_sum"] > s["loss_sum"] and s["mean_fill_ratio"] > 0
                        and s["latency_p95_ms"] < interval * 1000 and min(s["paired_delta_first_half"],
                        s["paired_delta_second_half"]) > 0)
            audit["comparisons"][m] = dict(p_against_alternative=p_model, p_against_cash=p_cash,
                                           accepted=accepted, quality_votes=votes)
            if accepted:
                audit.update(status="selected", winner=m)
        audit["reason"] = "Validación prospectiva superada" if audit["winner"] else "Ventaja neta insuficiente frente a efectivo y alternativa"
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        audit["reason"] = str(error)
    audit["reason_code"]=("validated_winner" if audit["winner"] else "model_rejected"
                          if "comparisons" in audit else "insufficient_sample")
    return audit

# A local analysis ledger is separate from the wallet. Its timestamps come from
# the writer clock; the registration and predictions are inserted before labels.
class ForwardLedger:
    def __init__(self, path, clock=None):
        import time

        self.path = Path(path)
        self.clock = clock or time.time

    def _open(self):
        import sqlite3

        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=1)
        from learning.schema_migrations import migrate
        migrate(db, "forward-study", ("""
            CREATE TABLE IF NOT EXISTS trials (
              id TEXT PRIMARY KEY, symbol TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS trial_symbol ON trials(symbol);
            CREATE TABLE IF NOT EXISTS predictions (
              trial TEXT NOT NULL, slot REAL NOT NULL, frozen REAL NOT NULL,
              payload TEXT NOT NULL, PRIMARY KEY(trial,slot)
            );
            CREATE TABLE IF NOT EXISTS outcomes (
              trial TEXT NOT NULL, slot REAL NOT NULL, received REAL NOT NULL,
              payload TEXT NOT NULL, PRIMARY KEY(trial,slot)
            );
        """,))
        migrate(db, "routes", (production_routes.SCHEMA,))
        migrate(db, "external-model", external_challenger.MIGRATIONS)
        return db

    def register(self, *, symbol, blocks, period_seconds, expires_at, native=False):
        from contextlib import closing

        now = self.clock()
        if number(period_seconds) <= 0 or not symbol:
            raise ValueError("Invalid instrument or interval")
        protocol = dict(instrument=symbol, methods=sorted(METHODS), model_revision=revision(),
                        mode="paired_forward_paper", registered_at=now, blocks=blocks,
                        period_seconds=period_seconds, expires_at=expires_at)
        last = now
        for start, end in blocks:
            if not last < number(start) < number(end) or (end-start) % number(period_seconds):
                raise ValueError("Invalid prospective schedule")
            last = end
        if not MIN_BLOCKS <= len(blocks) <= 512 or period_seconds <= 0 or expires_at <= last:
            raise ValueError("Invalid prospective trial")
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            predecessor = None
            for prior, raw in db.execute("SELECT id,payload FROM trials WHERE symbol=? ORDER BY rowid", (symbol,)):
                previous = json.loads(raw)
                predecessor = prior
                if previous["blocks"][-1][1] > now and previous["model_revision"] == revision():
                    raise ValueError("An existing trial already covers this instrument")
            if native:
                protocol["dependencies"] = forward_protocol.components()
                protocol["family"] = forward_protocol.register_family(db,symbol,period_seconds,predecessor)
            protocol["learning_candidates"] = external_challenger.snapshot(db,symbol,period_seconds,as_of=now)
            champion = external_challenger.decision(db,symbol,revision(),now)
            if champion.get("winner"):
                protocol["learning_incumbent"] = {k:champion[k] for k in ("trial","winner","model","expires_at")}
            protocol["calibration"] = production_routes.calibration(db,symbol,revision(),period_seconds,now)
            identifier = digest(protocol)
            db.execute("INSERT INTO trials VALUES(?,?,?)",
                       (identifier, symbol, json.dumps(protocol, allow_nan=False)))
        return identifier

    @staticmethod
    def _protocol(db, trial):
        row = db.execute("SELECT payload FROM trials WHERE id=?", (trial,)).fetchone()
        if row is None:
            raise ValueError("Unknown prospective trial")
        return json.loads(row[0])

    def freeze(self, trial, slot, trained_through, candidates, *, evidence=None):
        from contextlib import closing

        now = self.clock()
        with closing(self._open()) as db, db:
            p = self._protocol(db, trial)
            period = p["period_seconds"]
            if "family" in p and (p["model_revision"] != revision() or
                                    now-slot > min(60,period/4) or digest(p) != trial):
                raise ValueError("Late or incompatible native forecast")
            if (not any(a <= slot < b and (slot-a) % period == 0 for a,b in p["blocks"])
                    or not number(trained_through) <= slot <= now < slot+period
                    or sorted(candidates) != sorted(METHODS)):
                raise ValueError("Late or unpaired forecast")
            for row in candidates.values():
                if set(row) != {"predicted_return", "latency_ms"}:
                    raise ValueError("Unexpected frozen fields")
                number(row["predicted_return"])
                if number(row["latency_ms"]) < 0:
                    raise ValueError("Negative latency")
            payload = dict(trained_through=trained_through, candidates=candidates, evidence=evidence)
            db.execute("INSERT INTO predictions VALUES(?,?,?,?)", (trial, slot, now, json.dumps(payload, allow_nan=False)))

    def settle(self, trial, slot, market_return, candidates, *, evidence=None):
        from contextlib import closing

        now = self.clock()
        with closing(self._open()) as db, db:
            p = self._protocol(db, trial)
            if "family" in p and (p["model_revision"] != revision() or
                                   now-slot-p["period_seconds"] > min(60,p["period_seconds"]/4)
                                   or digest(p) != trial):
                raise ValueError("Late or incompatible native outcome")
            record = db.execute("SELECT frozen,payload FROM predictions WHERE trial=? AND slot=?", (trial, slot)).fetchone()
            if record is None or now < slot + p["period_seconds"] or sorted(candidates) != sorted(METHODS):
                raise ValueError("No matured, frozen pair")
            number(market_return)
            forecasts = json.loads(record[1])["candidates"]
            measures = {}
            for method, row in candidates.items():
                measures[method] = {k: number(row[k]) for k in ("gross_return","fill_ratio",*COSTS)}
                metrics([dict(measures[method], **forecasts[method], market_return=market_return)])
            db.execute("INSERT INTO outcomes VALUES(?,?,?,?)",
                       (trial, slot, now, json.dumps(dict(market_return=market_return, candidates=measures, evidence=evidence), allow_nan=False)))
            entry = json.loads(record[1]).get("evidence") or {}
            if entry.get("learning"):
                external_challenger.learn_own(db,p,slot,entry["learning"],market_return,now)
            production_routes.learn(db,p,slot,forecasts,market_return)
            production_routes.monitor(db,trial,p,slot,now,measures,COSTS)
            if p["blocks"][-1][1] <= now < p["expires_at"]:
                report = self._trial_report(db,trial,p,now)
                production_routes.promote(db,trial,p,now,report)
                external_challenger.evaluate(db,trial,p,now)

    def decision(self, symbol, as_of):
        from contextlib import closing
        import sqlite3

        unavailable = dict(status="abstain", winner=None, scope=symbol,
                           reason_code="insufficient_sample",
                           reason="Sin validación prospectiva emparejada para este mercado.")
        if not self.path.is_file():
            return unavailable
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='trials'").fetchone():
                return unavailable
            for identifier, raw in db.execute("SELECT id,payload FROM trials WHERE symbol=? ORDER BY rowid DESC", (symbol,)):
                p = json.loads(raw)
                if p["registered_at"] > as_of:
                    continue
                if p["instrument"]!=symbol or digest(p)!=identifier:
                    return dict(unavailable,reason_code="instrument_changed")
                if p["model_revision"] != revision():
                    return dict(unavailable,reason_code="revision_changed")
                if p["expires_at"] <= as_of:
                    return dict(unavailable,reason_code="expired")
                if p["blocks"][-1][1] > as_of:
                    return production_routes.overlay(db,symbol,revision(),as_of,dict(unavailable, protocol_sha256=identifier, reason="Ventanas prospectivas pendientes."))
                report = self._trial_report(db, identifier, p, as_of)
                return production_routes.overlay(db,symbol,revision(),as_of,report)
            return production_routes.overlay(db,symbol,revision(),as_of,unavailable)

    @staticmethod
    def _trial_report(db, identifier, p, as_of):
        records = []
        for start, end in p["blocks"]:
            obs = []
            for slot, frozen, pred, received, raw_out in db.execute("""
                SELECT p.slot,p.frozen,p.payload,o.received,o.payload FROM predictions p
                JOIN outcomes o ON (o.trial=p.trial AND o.slot=p.slot)
                WHERE p.trial=? AND p.slot>=? AND p.slot<? AND o.received<=? ORDER BY p.slot
            """,(identifier, start,end,as_of)):
                forecasts, outcome = json.loads(pred), json.loads(raw_out)
                joined = {m: {**v, **forecasts["candidates"][m]} for m,v in outcome["candidates"].items()}
                obs.append(dict(decision_at=slot, frozen_at=frozen, label_at=slot+p["period_seconds"],
                                received_at=received, trained_through=forecasts["trained_through"],
                                market_return=outcome["market_return"], candidates=joined,
                                entry_evidence=forecasts.get("evidence"), exit_evidence=outcome.get("evidence")))
            records.append(dict(window=[start,end],observations=obs))
        return compare(p, records, symbol=p["instrument"], as_of=as_of, model_revision=revision())
