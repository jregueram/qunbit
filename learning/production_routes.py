"""Append-only production route lifecycles in the paired prospective ledger."""
import json
import math

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_routes(
    seq INTEGER PRIMARY KEY, symbol TEXT NOT NULL, revision TEXT NOT NULL,
    effective REAL NOT NULL, trial TEXT NOT NULL, action TEXT NOT NULL,
    route TEXT, payload TEXT NOT NULL, UNIQUE(trial,action)
);
CREATE INDEX IF NOT EXISTS model_routes_by_time ON model_routes(symbol,revision,effective);
CREATE TABLE IF NOT EXISTS forecast_learning (
    symbol TEXT NOT NULL, revision TEXT NOT NULL, period REAL NOT NULL, method TEXT NOT NULL,
    samples INTEGER NOT NULL, residual_mean REAL NOT NULL, last_label REAL NOT NULL,
    PRIMARY KEY(symbol,revision,period,method)
);
CREATE TABLE IF NOT EXISTS route_monitor (
    route_version INTEGER NOT NULL, trial TEXT NOT NULL, slot REAL NOT NULL,
    measured REAL NOT NULL, active_net REAL NOT NULL, alternative_net REAL NOT NULL,
    PRIMARY KEY(route_version,trial,slot)
);
"""
BATCH = 8


def calibration(db, symbol, revision, period, cutoff):
    """Freeze a shrinkage estimate based solely on earlier mature prediction errors."""
    learned = {method: {"samples": samples, "offset": mean*samples/(samples+8), "last_label": latest}
            for method,samples,mean,latest in db.execute("""
                SELECT method,samples,residual_mean,last_label FROM forecast_learning
                WHERE symbol=? AND revision=? AND period=? AND last_label<=?
            """,(symbol,revision,period,cutoff))}
    active = _active(db,symbol,revision,cutoff)
    if active and active["route"] and cutoff < active["expires_at"]:
        # Monitoring must measure the exact incumbent frozen for production.
        method = active["route"]
        learned.pop(method, None)
        if method in active.get("calibration",{}):
            learned[method] = active["calibration"][method]
    return learned


def learn(db, protocol, slot, frozen, realized):
    end = slot + protocol["period_seconds"]
    for method, row in frozen.items():
        key = (protocol["instrument"],protocol["model_revision"],protocol["period_seconds"],method)
        previous = db.execute("""SELECT samples,residual_mean,last_label FROM forecast_learning
                                 WHERE symbol=? AND revision=? AND period=? AND method=?""",key).fetchone()
        if previous and previous[2] >= end:
            continue
        count, mean = (previous[0],previous[1]) if previous else (0,0.)
        # Strip the trial-frozen intercept before learning from the base forecast.
        base = row["predicted_return"] - protocol.get("calibration",{}).get(method,{}).get("offset",0.)
        count += 1
        mean += (realized - base - mean) / count
        db.execute("""INSERT OR REPLACE INTO forecast_learning
            (symbol,revision,period,method,samples,residual_mean,last_label) VALUES(?,?,?,?,?,?,?)""",
            (*key,count,mean,end))


def _active(db, symbol, revision, as_of):
    data = db.execute("""
        SELECT seq,effective,trial,action,route,payload FROM model_routes
        WHERE symbol=? AND revision=? AND effective<=? ORDER BY effective DESC,seq DESC LIMIT 1
        """, (symbol,revision,as_of)).fetchone()
    if data:
        version, at, trial, action, route, payload = data
        return dict(version=version, effective=at, trial=trial, action=action, route=route, **json.loads(payload))


def _write(db, symbol, revision, at, trial, action, route, payload):
    db.execute("""INSERT OR IGNORE INTO model_routes(symbol,revision,effective,trial,action,route,payload)
                  VALUES(?,?,?,?,?,?,?)""",(symbol,revision,at,trial,action,route,json.dumps(payload,allow_nan=False)))


def promote(db, trial, protocol, at, report):
    winner = report.get("winner")
    if winner is None:
        return
    symbol, revision = protocol["instrument"], protocol["model_revision"]
    current = _active(db,symbol,revision,at)
    # A study must begin after the last rollback to requalify a revoked route.
    if current and current["action"].startswith("rollback") and protocol["registered_at"] <= current["effective"]:
        return
    info = dict(previous_version=current["version"] if current else None,
                expires_at=protocol["expires_at"], period_seconds=protocol["period_seconds"],
                records_sha256=report["records_sha256"], calibration=protocol.get("calibration",{}))
    _write(db,symbol,revision,at,trial,"promotion",winner,info)


def monitor(db, trial, protocol, slot, received, candidates, costs):
    """Use complete nonoverlapping post-deployment blocks, before any new promotion."""
    symbol, revision = protocol["instrument"], protocol["model_revision"]
    active = _active(db,symbol,revision,received)
    if not active or not active["route"] or active["expires_at"] <= received:
        return
    if (slot <= active["effective"] or protocol["period_seconds"] != active["period_seconds"]
            or slot not in {a for a,b in protocol["blocks"] if b-a == protocol["period_seconds"]}):
        return
    model = active["route"]
    other = next(m for m in candidates if m != model)
    def net(m):
        return candidates[m]["gross_return"] - sum(candidates[m][k] for k in costs)
    db.execute("INSERT INTO route_monitor VALUES(?,?,?,?,?,?)",
               (active["version"],trial,slot,received,net(model),net(other)))
    window_count = db.execute("SELECT COUNT(*) FROM route_monitor WHERE route_version=?",
                              (active["version"],)).fetchone()[0]
    if window_count % BATCH:
        return
    batch = window_count // BATCH
    sample = db.execute("""SELECT active_net,alternative_net FROM route_monitor WHERE route_version=?
                           ORDER BY slot DESC LIMIT ?""",(active["version"],BATCH)).fetchall()
    # Alpha spending across batches. Trigger only on both a loss against zero
    # and deterioration against the simultaneously observed challenger.
    alpha = .05 / (2 * batch * (batch+1))
    def p(wins):
        return sum(math.comb(BATCH,k) for k in range(wins,BATCH+1)) / 2**BATCH
    p_cash = p(sum(v < 0 for v,_ in sample))
    p_peer = p(sum(v < w for v,w in sample))
    if max(p_cash,p_peer) > alpha:
        return
    previous = db.execute("""SELECT seq,route,payload FROM model_routes m
        WHERE symbol=? AND revision=? AND seq<? AND route<>? AND action='promotion'
          AND NOT EXISTS(SELECT 1 FROM model_routes x WHERE x.trial=m.trial
                         AND x.action LIKE 'rollback%')
        ORDER BY seq DESC""",(symbol,revision,active["version"],model)).fetchall()
    recovery = next(((version,route,json.loads(data)) for version,route,data in previous
                     if json.loads(data)["expires_at"]>received), None)
    info = dict(previous_version=active["version"], revoked_route=model,
                restored_from=recovery[0] if recovery else None,
                expires_at=recovery[2]["expires_at"] if recovery else None,
                period_seconds=active["period_seconds"], windows=window_count,
                p_vs_cash=p_cash, p_vs_challenger=p_peer, alpha=alpha,
                calibration=recovery[2].get("calibration",{}) if recovery else {})
    _write(db,symbol,revision,received,active["trial"],
           "rollback_restored" if recovery else "rollback_withheld",recovery[1] if recovery else None,info)


def overlay(db, symbol, revision, as_of, report):
    from learning.external_challenger import decision
    report = dict(report, external_learning=decision(db,symbol,revision,as_of))
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_routes'").fetchone():
        return report
    active = _active(db,symbol,revision,as_of)
    if not active:
        return report
    monitoring = db.execute("SELECT COUNT(*) FROM route_monitor WHERE route_version=? AND measured<=?",
                            (active["version"],as_of)).fetchone()[0]
    info = dict(active, matured_monitoring_windows=monitoring)
    if active["action"].startswith("rollback"):
        if active["route"] and as_of < active["expires_at"]:
            return dict(report, status="selected", winner=active["route"], model_lifecycle=info,
                        reason_code="rollback_restored",
                        period_seconds=active["period_seconds"],expires_at=active["expires_at"],
                        reason="Deterioro confirmado; restaurado el método anterior con validación vigente.")
        return dict(report, status="abstain", winner=None, withhold=True, model_lifecycle=info,
                    reason_code="deterioration",
                    reason="Deterioro confirmado. En espera de un nuevo estudio completo.")
    if active["expires_at"] > as_of:
        return dict(report,status="selected",winner=active["route"],model_lifecycle=info,
                    reason_code="validated_winner",
                    reason="Método elegido en un estudio emparejado vigente.",
                    expires_at=active["expires_at"],period_seconds=active["period_seconds"])
    return dict(report, model_lifecycle=info)
