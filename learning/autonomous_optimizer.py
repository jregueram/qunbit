"""One local, bounded optimization cycle. Windows owns the clock and restarts."""
from contextlib import closing
import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from backend.authority import exclusive
from backend.quantum_observer import summary as provider_summary
from learning import physical_histograms, production_routes
from paper_trading.model_arbiter import ForwardLedger, revision

ROOT = Path(__file__).resolve().parents[1]
PERIOD = 1800
FILE = "autonomous-optimizer.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS cycles(
 slot INTEGER PRIMARY KEY,started REAL NOT NULL,phase TEXT NOT NULL,finished REAL,report TEXT,error TEXT);
CREATE TABLE IF NOT EXISTS hypotheses(
 name TEXT PRIMARY KEY, created REAL NOT NULL, updated REAL NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replay_versions(
 fingerprint TEXT PRIMARY KEY, created REAL NOT NULL, report TEXT NOT NULL);
"""
def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True)


def readable(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def status(directory):
    now = time.time()
    result = dict(phase="INACTIVO", last_cycle=None, next_cycle=None, trigger="new_evidence",
                  history=[], report=None)
    path = Path(directory)/FILE
    if not path.exists():
        return result
    with closing(readable(path)) as db:
        rows = db.execute("SELECT slot,phase,finished,error FROM cycles ORDER BY slot DESC LIMIT 48").fetchall()
        latest = db.execute("SELECT finished,report FROM cycles WHERE report IS NOT NULL ORDER BY slot DESC LIMIT 1").fetchone()
    result["history"] = [dict(slot=s,phase=p,finished=f,error=e) for s,p,f,e in rows]
    if rows:
        result.update(phase=rows[0][1], error=rows[0][3])
    if latest:
        result.update(last_cycle=latest[0],report=json.loads(latest[1]))
    return result


def episode_study(db, now):
    from learning.optimizer_finance import closed_episodes
    episodes = sorted((e for e in closed_episodes(db) if e["closed_at"] <= now),
                      key=lambda e:(e["opened_at"],e["episode_id"]))
    fingerprint = hashlib.sha256(encode(episodes).encode()).hexdigest()
    prior = db.execute("SELECT report FROM replay_versions WHERE fingerprint=?", (fingerprint,)).fetchone()
    if prior:
        return json.loads(prior[0])
    # At entry only earlier, fully closed positions of this instrument are observable.
    # This counterfactual excludes subsequent reinvestment and market impact.
    import heapq
    pending = []
    learned = {}
    observed_net = filtered_net = 0.
    skipped = 0
    for i, episode in enumerate(episodes):
        while pending and pending[0][0] < episode["opened_at"]:
            _, _, market, pnl = heapq.heappop(pending)
            learned[market] = learned.get(market,0.) + pnl
        market = episode["instrument"]
        pnl = float(episode["net_pnl_chf"])
        observed_net += pnl
        if learned.get(market,0.) < 0:
            skipped += 1
        else:
            filtered_net += pnl
        heapq.heappush(pending,(episode["closed_at"],i,market,pnl))
    report = dict(episodes=len(episodes), skipped=skipped, observed_net_chf=round(observed_net,4),
                  hypothetical_net_chf=round(filtered_net,4), fingerprint=fingerprint,
                  scope="Reproducción cronológica de posiciones cerradas. Sin reinversión ni autoridad de órdenes.")
    db.execute("INSERT INTO replay_versions VALUES(?,?,?)",(fingerprint,now,encode(report)))
    return report


def trials_report(directory, now):
    database = directory/"forward-model-comparison.sqlite3"
    result = dict(trials=0,predictions=0,outcomes=0,routes=[],model_revision=revision())
    if not database.exists():
        return result
    ledger = ForwardLedger(database, clock=lambda:now)
    # Reuse the production comparator, unique promotion keys and rollback monitor.
    # Reconcile a completed trial even if its final label was received before a restart.
    with closing(ledger._open()) as db, db:
        for name in ("trials","predictions","outcomes"):
            result[name] = db.execute("SELECT COUNT(*) FROM "+name).fetchone()[0]
        for trial, raw in db.execute("""SELECT id,payload FROM trials WHERE NOT EXISTS
                (SELECT 1 FROM model_routes WHERE trial=trials.id)"""):
            protocol=json.loads(raw)
            if protocol["model_revision"]==revision() and protocol["blocks"][-1][1]<=now<protocol["expires_at"]:
                comparison=ledger._trial_report(db,trial,protocol,now)
                production_routes.promote(db,trial,protocol,now,comparison)
        result["routes"]=[dict(symbol=s,effective=t,action=a,route=r) for s,t,a,r in db.execute(
            "SELECT symbol,effective,action,route FROM model_routes ORDER BY seq DESC LIMIT 30")]
    return result


def hardware(directory, now):
    result=dict(observer=provider_summary(directory),physical_learning=physical_histograms.status(directory),
                pending_jobs={},current_offers=None)
    source=directory/"belenos-live.sqlite3"
    if source.is_file():
        with closing(readable(source)) as db:
            result["current_offers"]=db.execute("SELECT COUNT(*) FROM opportunities WHERE created<=? AND expires>?",(now,now)).fetchone()[0]
            result["pending_jobs"].update(db.execute("SELECT provider,COUNT(*) FROM provider_submissions WHERE state IN ('pending','submitting') GROUP BY provider"))
            result["pending_jobs"]["Quandela Cloud"]=db.execute("SELECT COUNT(*) FROM submissions WHERE state IN ('pending','submitting')").fetchone()[0]
    source=directory/"qpu-evidence.sqlite3"
    if source.is_file():
        with closing(readable(source)) as db:
            result["pending_jobs"]["IBM Quantum"]=db.execute("SELECT COUNT(*) FROM jobs WHERE status='pending'").fetchone()[0]
    return result


def backup_status():
    root=Path(os.environ.get("LOCALAPPDATA","."))/"Qunbit"/"release-backups"
    for manifest in sorted(root.glob("antes-optimizador*/respaldo.json"),reverse=True):
        report=json.loads(manifest.read_bytes())
        return dict(path_name=manifest.parent.name,verified_databases=len(report["sqlite"]),verified_at=manifest.stat().st_mtime)
    return None


def cycle(project, directory, clock=time.time, *, continuous=False):
    from learning.optimizer_finance import audit
    directory.mkdir(parents=True,exist_ok=True)
    now=clock()
    slot=int(now) if continuous else int(now)//PERIOD*PERIOD
    with exclusive(directory/"optimizer-lock"), closing(sqlite3.connect(directory/FILE,timeout=3)) as db:
        db.executescript(SCHEMA)
        if db.execute("SELECT 1 FROM cycles WHERE slot=? AND finished IS NOT NULL AND report IS NOT NULL",(slot,)).fetchone():
            return "already_completed"
        db.execute("UPDATE cycles SET phase='ERROR',error='Proceso anterior interrumpido' WHERE finished IS NULL AND slot<?",(slot,))
        db.execute("INSERT OR REPLACE INTO cycles(slot,started,phase) VALUES(?,?,'RECOPILANDO')",(slot,now))
        db.commit()
        wall,cpu=time.monotonic(),time.process_time()
        def phase(name):
            db.execute("UPDATE cycles SET phase=? WHERE slot=?",(name,slot))
            db.commit()
        try:
            phase("ANALIZANDO")
            financial=audit(db,project,directory)
            phase("ENTRENANDO")
            if financial["status"] in ("missing","unavailable"):
                study = {"scope": "Estudio pendiente de una exportación financiera válida."}
            else:
                study = episode_study(db,now)
            phase("VALIDANDO")
            quantum=hardware(directory,now)
            trials = (trials_report(directory,now) if financial["status"] == "measured"
                      else {"routes": [], "reason": "Auditoría financiera incompleta"})
            hypotheses=[
                ("Abstención tras pérdidas por mercado","en sombra",study["scope"]),
                ("Ridge frente a asignación híbrida","validación prospectiva","Comparación por instrumento y ventanas selladas con costes y estrés."),
                ("Histogramas físicos frente a predicción clásica","en sombra","Prueba prospectiva protegida por días UTC.")
            ]
            for name,state,reason in hypotheses:
                db.execute("""INSERT INTO hypotheses VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
                    updated=excluded.updated,state=excluded.state,reason=excluded.reason""",(name,now,now,state,reason))
            from learning.qwen_cost_experiment import report as cost_experiment
            trials["prior_day_cost_study"]=cost_experiment(directory,now)
            from learning.team_forward import report as committee_forward
            try:
                trials["team_forward"]=committee_forward(directory,now)
            except (OSError,sqlite3.Error,ValueError):
                trials["team_forward"]={"status":"unavailable"}
            trials.update(episode_study=study,hypotheses=[dict(name=n,state=s,reason=r) for n,s,r in hypotheses])
            report=dict(financial=financial,experiments=trials,quantum=quantum,backup=backup_status(),
                        resources=dict(cpu_seconds=time.process_time()-cpu,wall_seconds=time.monotonic()-wall,
                                       external_calls=0,external_tokens=0,external_cost_eur=0,remaining_quota=None))
            db.execute("UPDATE cycles SET phase='INACTIVO',finished=?,report=? WHERE slot=?",(clock(),encode(report),slot))
            db.commit()
        except Exception as exc:
            db.rollback()
            db.execute("UPDATE cycles SET phase='ERROR',finished=?,error=? WHERE slot=?",(clock(),type(exc).__name__,slot))
            db.commit()
            raise
    return "completed"


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project",type=Path,default=ROOT)
    parser.add_argument("--directory",type=Path)
    parser.add_argument("--status",action="store_true")
    args=parser.parse_args()
    directory=(args.directory or args.project/"data"/"qunbit-v02").resolve()
    print(encode(status(directory)) if args.status else cycle(args.project.resolve(),directory))
