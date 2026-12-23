
"""Advisory cooperative learning from measured Qunbit evidence."""

import hashlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from contextlib import closing

from learning import autonomous_optimizer
from engines.inference.ai_team import ask

LOG = logging.getLogger(__name__)
PERIOD = 1800


def _summary(evidence):
    """Give the local model complete, bounded measurements from all three ledgers."""
    financial = evidence["financial"] or {}
    experiments = evidence["experiments"] or {}
    if financial.get("reference")=="USD":
        roles=[{"role":r.get("role"),"cycle":r.get("cycle"),
                "measurement":str((r.get("measurement") or {}).get("summary",""))[:180],
                "source":str((r.get("measurement") or {}).get("source",""))[:70],
                "hypothesis":str((r.get("shadow_hypothesis") or {}).get("summary",""))[:120],
                "model":(r.get("shadow_hypothesis") or {}).get("model")}
               for r in evidence.get("role_observations",[])[:8]]
        shadow=experiments.get("hybrid_shadow") or {}
        usdt=shadow.get("usdt_research") or {}
        return {"roles_with_grounded_evidence":roles,
            "paper":{k:financial.get(k) for k in ("reference","operations","buys","sells","equity_usd","net_pnl_usd",
                       "open_positions","fees_by_currency","drawdown_pct_recent","screen_outcomes_recent")},
            "comparison":{**{k:experiments.get(k) for k in ("trials","predictions","outcomes","external_learning_samples")},
                          "usd":shadow.get("episodes"),"usdt":usdt.get("episodes"),"securities_research":experiments.get("securities_research")},
            "scope":"Native paper campaign, observed receipts only; no physical provider data."}
    replay = experiments.get("episode_study") or {}
    quantum = evidence["quantum"] or {}
    physical = quantum.get("physical_learning") or {}
    return {
        "role_observations_and_shadow_hypotheses": evidence.get("role_observations", []),
        "paper": {k: financial.get(k) for k in (
            "status", "as_of", "operations", "closed_episodes", "daily_returns_count",
            "net_pnl_chf", "realized_pnl_chf", "unrealized_pnl_chf", "fees_chf", "drawdown_pct",
        )},
        "comparison": {k: experiments.get(k) for k in (
            "model_revision", "trials", "predictions", "outcomes",
        )},
        "historical_replay": {k: replay.get(k) for k in (
            "episodes", "skipped", "observed_net_chf", "hypothetical_net_chf",
        )},
        "physical_quantum": {k: physical.get(k) for k in (
            "status", "receipts", "trained_samples", "independent_utc_days", "promoted",
        )},
    }


def native_study(messages):
    """A bounded advisory response. Never retry a genuinely occupied slot."""
    opts=dict(concise=True,timeout=180,slot_timeout=90,allow_fallback=False,max_tokens=192)
    try:return ask(messages,task="general",**opts)
    except RuntimeError as exc:
        # ai_team.ask preserves ComputeBusy as its own exception, and wraps
        # model-specific transport failures in RuntimeError.
        from engines.inference.resource_manager import ComputeBusy
        if isinstance(exc,ComputeBusy):raise
        if not any(k in str(exc) for k in ("HTTPError","TimeoutError","no answer","RuntimeError")):raise
        return ask(messages,task="automation",**opts)

def cycle(directory):
    directory = Path(directory)

    from learning.native_feedback94 import collect
    report=collect(directory)
    native=report is not None
    if not native:
        status = autonomous_optimizer.status(directory)
        report = status.get("report")

    if not report or (report.get("financial") or {}).get("status") != "measured":
        return "no_evidence"

    evidence = {
        "financial": report.get("financial"),
        "experiments": report.get("experiments"),
        "quantum": report.get("quantum")
    }

    from agents.role_advisory import request_learning
    if not native:request_learning(directory,evidence)
    from agents.role_learning import inputs as measured_roles
    role_inputs=measured_roles(directory,time.time())
    if role_inputs:
        evidence["role_observations"]=role_inputs
    encoded = json.dumps(
        evidence,
        ensure_ascii=False,
        sort_keys=True,
        default=str
    )

    fingerprint = hashlib.sha256(
        encoded.encode("utf-8")
    ).hexdigest()

    path = directory / "ai-learning.sqlite3"

    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS studies(
                fingerprint TEXT PRIMARY KEY,
                created REAL NOT NULL,
                model TEXT NOT NULL,
                evidence TEXT NOT NULL,
                analysis TEXT NOT NULL,
                state TEXT NOT NULL
            )
        """)
        db.commit()

        if db.execute(
            "SELECT 1 FROM studies WHERE fingerprint=?",
            (fingerprint,)
        ).fetchone():
            return "already_analyzed"

        latest = db.execute(
            "SELECT max(created) FROM studies"
        ).fetchone()[0]

        # First integration of mature measured labels is a new study type; later ones retain the normal cadence.
        first_role_study=False
        if any(item["role"]==32 for item in role_inputs):
            with closing(sqlite3.connect((directory/"agent-advisory.sqlite3").resolve().as_uri()+"?mode=ro",
                                         uri=True,timeout=.3)) as source:
                from agents.role_checks import VERSION
                first_role_study=not source.execute("""SELECT 1 FROM study_inputs s JOIN role_receipts r
                    ON (r.cycle,r.role,r.fingerprint)=(s.cycle,s.role,s.fingerprint)
                    WHERE r.role=32 AND r.check_version=? AND r.grounding='supported' LIMIT 1""",(VERSION,)).fetchone()
        if latest and time.time()-latest < PERIOD and not first_role_study:
            return "cooldown"

    messages = [
        {
            "role": "system",
            "content": (
                "Eres un investigador financiero de Qunbit. "
                "Analiza resultados medidos de paper trading. "
                "Distingue simulacion cuantica de QPU fisica. "
                "Las hipótesis de agentes en sombra son comentarios, no etiquetas ni mediciones de resultados. "
                "Identifica sesgos, costes y sobreajuste. "
                "Propone hipotesis verificables fuera de muestra. "
                "No inventes rentabilidad ni ventaja cuantica. "
                "No autorices operaciones ni cambies estrategias. "
                "En un maximo de 90 palabras en espanol, cita una medida del informe, "
                "una limitacion y una hipotesis para verificar."
            )
        },
        {
            "role": "user",
            "content": (
                "Mediciones agregadas. Un valor null significa dato no disponible.\n"
                + json.dumps(_summary(evidence), sort_keys=True, ensure_ascii=False)
            )
        }
    ]

    from agents.role_advisory import refresh_interval
    if native:
        request_learning(directory,evidence)
        # A small local model and FIFO wait prevent starvation by large
        # specialists. No inference waits in the order execution thread.
        result=native_study(messages)
    elif refresh_interval(directory) is not None:
        result=ask(messages,task="analysis",concise=True,timeout=180,slot_timeout=8,allow_fallback=False)
    else:
        result = ask(messages, task="analysis", concise=True)

    from backend.personal_finance import seal

    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        if role_inputs:
            db.execute("ATTACH DATABASE ? AS role_db",(str(directory/"agent-advisory.sqlite3"),))
        db.execute("""
            INSERT OR IGNORE INTO studies
            VALUES(?,?,?,?,?,?)
        """, (
            fingerprint,
            time.time(),
            result["model"],
            seal(encoded),
            seal(result["text"]),
            "shadow"
        ))
        if role_inputs:
            db.executemany("INSERT OR IGNORE INTO role_db.study_inputs VALUES(?,?,?,?)",
                           [(fingerprint,r["cycle"],r["role"],r["fingerprint"]) for r in role_inputs])

    return "completed"


def _record_worker(directory, state, error=None, delay=None):
    """Only the scheduled worker records this small local operational receipt."""
    checked = time.time()
    try:
        with closing(sqlite3.connect(Path(directory) / "ai-learning.sqlite3", timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS cooperative_worker_status(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                pid INTEGER NOT NULL, checked REAL NOT NULL,
                state TEXT NOT NULL, error_type TEXT, next_check REAL)""")
            db.execute("""INSERT INTO cooperative_worker_status
                (singleton,pid,checked,state,error_type,next_check) VALUES(1,?,?,?,?,?)
                ON CONFLICT(singleton) DO UPDATE SET pid=excluded.pid,checked=excluded.checked,
                state=excluded.state,error_type=excluded.error_type,next_check=excluded.next_check""",
                (os.getpid(), checked, state, error, checked + delay if delay is not None else None))
    except (sqlite3.Error, OSError):
        LOG.warning("Could not record cooperative worker state", exc_info=True)


def worker(directory, stop, observe=None):
    failure_delay = 60
    while not stop.is_set():
        _record_worker(directory, "checking")
        if observe:
            observe("checking", None)
        try:
            result = cycle(directory)
            # New verified role observations can arrive while a study is cooling down.
            # Poll the evidence ledger without calling a model until the study is due.
            delay = 60 if result in ("no_evidence","already_analyzed","cooldown") else PERIOD
            failure_delay = 60
            error = None
            LOG.info("AI learning: %s", result)
        except Exception as exc:
            result = "retrying"
            delay = failure_delay
            failure_delay = min(failure_delay * 2, PERIOD)
            error = type(exc).__name__
            LOG.exception("Cooperative learning failed")
        # A prior free-text study cannot satisfy the new measured learning exercise. Poll
        # the tiny ledger while waiting for its first verified role 32, then resume normal cadence.
        ledger=Path(directory)/"agent-advisory.sqlite3"
        if not error and ledger.is_file():
            try:
                from agents.role_checks import VERSION
                with closing(sqlite3.connect(ledger.resolve().as_uri()+"?mode=ro",uri=True,timeout=.3)) as roles:
                    has_study=roles.execute("""SELECT 1 FROM study_inputs s JOIN role_receipts r
                        ON (r.cycle,r.role,r.fingerprint)=(s.cycle,s.role,s.fingerprint)
                        WHERE r.role=32 AND r.check_version=? AND r.grounding='supported' LIMIT 1""",(VERSION,)).fetchone()
                    if not has_study:
                        delay=min(delay,60)
            except sqlite3.OperationalError:
                delay=min(delay,60)
        _record_worker(directory, result, error, delay)
        if observe:
            observe(result, error)
        stop.wait(delay)
